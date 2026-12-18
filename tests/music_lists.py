"""Offline integration test of /music lists and history: real routes over ASGI, temporary databases, no Discord."""
import asyncio
import base64
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import itsdangerous

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def run(tmp):
    os.environ.update(DB_PATH=str(tmp / "voice.db"), GUILD_ID="5000")
    import bot as core
    core.MUSIC_DB = str(tmp / "plays.db")
    with sqlite3.connect(core.MUSIC_DB) as db:
        db.execute("CREATE TABLE plays (id INTEGER PRIMARY KEY,guild_id,user_id,title,url,uploader,started,played,skipped)")
        now = time.time()
        db.executemany("INSERT INTO plays VALUES(?,?,?,?,?,?,?,100,0)", [
            (1, 5000, 11, "Моя пісня", "https://www.youtube.com/watch?v=aaaaaaaaaaa", "Гурт", now - 50),
            (2, 5000, 12, "Чужа пісня", "https://www.youtube.com/watch?v=bbbbbbbbbbb", "Інший", now - 40),
            (3, 5000, 11, "<b>Хак</b>", "https://youtu.be/ccccccccccc", "<i>x</i>", now - 30)])
    db.close()
    core.db.c.close()
    import web as w
    import musiccontrol as mc
    import musiclists as ml
    w.dirs.ts = time.time()
    w._access[11] = w._access[12] = (True, time.time())
    signer = itsdangerous.TimestampSigner(w._secret_key())

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url="https://testserver") as c:
        def login(uid):
            c.cookies.clear()
            c.cookies.set("vm_session", signer.sign(base64.b64encode(json.dumps({"uid": uid}).encode())).decode())

        async def csrf():
            page = await c.get("/music")
            return page, re.search('data-csrf="([^"]+)"', page.text)[1]

        async def post(action, token, **data):
            return await c.request("POST", "/music/lists/" + action, json={**data, "csrf": token})

        # без входу
        anon = httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url="https://testserver")
        async with anon:
            assert (await anon.get("/music/lists")).status_code in (302, 303, 307, 403)
            assert (await anon.get("/music/lists/1")).status_code in (302, 303, 307, 403)
            assert (await anon.request("POST", "/music/lists/create", json={"name": "x", "csrf": "x"})).status_code in (302, 303, 307, 403)
        assert core.db.q("SELECT COUNT(*) n FROM music_lists")[0]["n"] == 0

        login(11)
        page, token = await csrf()
        assert 'id="m-lists"' in page.text and 'id="m-friends"' in page.text and 'musiclists.js' in page.text
        assert 'id="m-now-save"' in page.text and 'id="m-list-new"' in page.text
        history = page.text.split('id="m-hist-h"')[1].split("</section>")[0]
        assert "Моя пісня" in history and "Чужа пісня" not in history           # лише своя історія
        assert "&lt;b&gt;Хак&lt;/b&gt;" in history and "<b>Хак</b>" not in history
        assert 'data-play="1"' in history and 'data-id="1"' in history
        assert "<b>Хак</b>" not in page.text and "<i>x</i>" not in page.text

        assert (await post("create", "wrong", name="x")).status_code == 403
        evil = "<img src=x onerror=alert(1)>"
        created = await post("create", token, name=evil)
        assert created.status_code == 200 and created.json()["list"]["name"] == evil
        assert created.headers["content-type"].startswith("application/json")
        lid = created.json()["list"]["id"]
        added = await post("add", token, list=lid, play=1)
        assert added.json()["list"]["count"] == 1, added.text
        assert evil not in (await c.get("/music")).text                         # на сторінці назви плейлистів не вбудовані
        assert (await post("add", token, list=lid, play=2)).status_code == 200  # треки з історії бота може додати будь-хто, але url лише з plays
        assert (await c.get(f"/music/lists/{lid}")).json()["list"]["items"][0]["title"] == "Моя пісня"

        # інша людина
        login(12)
        page2, token2 = await csrf()
        hist2 = page2.text.split('id="m-hist-h"')[1].split("</section>")[0]
        assert "Чужа пісня" in hist2 and "Моя пісня" not in hist2
        assert (await c.get(f"/music/lists/{lid}")).status_code == 404
        assert (await c.get("/music/lists/999999")).status_code == 404
        listing = (await c.get("/music/lists")).json()
        assert listing["mine"] == [] and listing["friends"] == []
        item = core.db.q("SELECT id FROM music_list_items WHERE list_id=?", (lid,))[0]["id"]
        for action, extra in (("rename", {"name": "Хак"}), ("delete", {}), ("share", {"shared": True}), ("add", {"play": 2}),
                              ("remove", {"item": item}), ("move", {"item": item, "dir": 1}), ("play", {})):
            assert (await post(action, token2, list=lid, **extra)).status_code == 404, action
        assert core.db.q("SELECT name, shared FROM music_lists")[0]["name"] == evil
        assert (await c.request("POST", "/music/lists/play", json={"list": lid, "csrf": token})).status_code == 403   # токен іншої сесії

        # показали друзям
        login(11)
        _, token = await csrf()
        assert (await post("share", token, list=lid, shared=True)).json()["list"]["shared"] is True
        login(12)
        _, token2 = await csrf()
        friends = (await c.get("/music/lists")).json()["friends"]
        assert [(f["name"], f["author_id"]) for f in friends] == [(evil, "11")]
        assert (await c.get(f"/music/lists/{lid}")).status_code == 200
        assert (await post("delete", token2, list=lid)).status_code == 403
        fake = AsyncMock(return_value=httpx.Response(200, json={"ok": True, "state": "started", "channel": "t", "count": 2, "title": "Т"}))
        with patch.object(mc.httpx.AsyncClient, "post", new=fake):
            mc._last.clear()
            ok = await post("play", token2, list=lid)
            assert ok.status_code == 200 and ok.json()["text"] == "Увімкнено в #t: 2 треки", ok.text
            body = fake.call_args.kwargs["json"]
            assert body["user"] == 12 and [i["title"] for i in body["items"]] == ["Моя пісня", "Чужа пісня"], body
        assert page2.headers.get("cache-control") == "private, no-store"
    core.db.c.close()


if __name__ == "__main__":
    import subprocess
    if len(sys.argv) == 2:
        asyncio.run(run(Path(sys.argv[1])))
        sys.exit(0)
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run([sys.executable, __file__, temp], check=True)
    print("Music lists OK")
