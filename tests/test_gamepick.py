import asyncio
import sqlite3
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import gamepick
import steam


@pytest.fixture
def library(monkeypatch):
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.executescript(steam.SCHEMA + "CREATE TABLE steam_cats(appid INTEGER,cats TEXT);")
    for u in (1, 2):
        c.execute("INSERT INTO steam_links(guild_id,user_id,steam_id,library_ts) VALUES(1,?,?,?)", (u,u,int(time.time())))
        for app in range(1, 5-u):
            c.execute("INSERT INTO steam_library VALUES(1,?,?,?,?,?,0)", (u,u,app,str(app),10 if u==1 else 0))
    c.executemany("INSERT INTO steam_cats VALUES(?,'38')", [(1,), (2,), (3,)])
    db = SimpleNamespace(c=c,settings=lambda gid: {"summary_channel":1})
    web = SimpleNamespace(core=SimpleNamespace(db=db,TOKEN=None),dirs=SimpleNamespace(full_access=lambda g,u:u==1),API="https://example.invalid")
    monkeypatch.setitem(sys.modules,"web",web)
    monkeypatch.setattr(gamepick,"people",lambda gid:[1,2])
    yield c
    c.close()


def test_pair(library):
    _, games = gamepick.choices(library,1,{1,2},time.time())
    assert games[-1]["tags"] == {"one"} and games[-1]["missing"] == {2}
    assert games[0]["tags"] == {"all","coop"}
    library.execute("UPDATE steam_links SET library_ts=0 WHERE user_id=2")
    assert not gamepick.choices(library,1,{1,2},time.time())[1]


def test_vote(library,monkeypatch):
    post = AsyncMock(side_effect=[httpx.ConnectError("offline"),httpx.Response(429),httpx.Response(200)])
    monkeypatch.setattr(httpx.AsyncClient,"post",post)
    def send(uid=1,apps=("1","2")):
        return asyncio.run(gamepick.vote(1,uid,{1,2},apps))
    send(2)
    send(apps=("1","99"))
    assert not post.called
    send()
    send()
    send()
    send()
    assert post.await_count == 3
    assert library.execute("SELECT COUNT(*) FROM game_votes").fetchone()[0] == 1
