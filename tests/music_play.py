"""Offline /music integration test with temporary databases and no Discord connection."""
import asyncio
import base64
import json
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch
import sys

import httpx
import itsdangerous

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def run(tmp):
    os.environ.update(DB_PATH=str(tmp / "voice.db"), GUILD_ID="5000")
    import bot as core
    core.MUSIC_DB = str(tmp / "plays.db")
    with sqlite3.connect(core.MUSIC_DB) as db:
        db.execute("CREATE TABLE plays (id INTEGER PRIMARY KEY,guild_id,user_id,title,url,uploader,started,played,skipped)")
        db.executemany("INSERT INTO plays VALUES(?,?,11,?,?,'Гурт',?,180,0)",
                       [(n, gid, title, "https://example.org/" + str(n), time.time())
                        for n, gid, title in [(1,5000,"Пісня"),(2,5001,"Інший сервер"),(3,5000,"📻 Ефір")]])
    db.close()
    core.db.c.close()
    import web as w
    import musiccontrol as mc
    import musicpersonal as mp
    w.dirs.ts = time.time()
    w._access[11] = w._access[12] = (True, time.time())
    mp.personal_enabled = lambda uid: uid == 11
    mp._cache = (11, time.monotonic()+90, [{"title":"Мікс","tracks":[]}], {"key":"https://example.org/song"})
    signer = itsdangerous.TimestampSigner(w._secret_key())

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url="https://testserver") as c:
        assert (await c.post("/music/play",json={})).status_code == 403
        def login(uid):
            c.cookies.clear()
            c.cookies.set("vm_session",signer.sign(base64.b64encode(json.dumps({"uid":uid}).encode())).decode())
        login(11)
        page = await c.get("/music")
        assert page.status_code == 200 and 'id="m-personal"' in page.text
        assert 'data-id="1"' in page.text and 'data-id="3"' not in page.text
        assert (await c.get("/music/recommendations")).json()["sections"]
        csrf = re.search('data-csrf="([^"]+)"',page.text)[1]
        async def play(track, token=csrf):
            return await c.post("/music/play",json={"id":track,"csrf":token,"user":12,"url":"ignored"})
        fake = AsyncMock(return_value=httpx.Response(200,json={"ok":True,"state":"started","channel":"test"}))
        with patch.object(mc.httpx.AsyncClient,"post",new=fake):
            # Use request() directly on the test client, mocking only the bot's post().
            c.post = lambda url, **kw: c.request("POST",url,**kw)
            assert (await play(1,"wrong")).status_code == 403
            for bad in [2,3,"https://example.org/",True]:
                mc._last.clear()
                assert (await play(bad)).status_code in (400,404)
            fake.assert_not_called()
            mc._last.clear()
            assert (await play(1)).json()["state"] == "started"
            assert fake.call_args.kwargs["json"] == {"user":11,"guild":5000,"url":"https://example.org/1"}
            assert (await play("key")).status_code == 429
            mc._last.clear()
            assert (await play(1)).status_code == 429
            mc._last.clear()
            fake.return_value = httpx.Response(200,json={"ok":True,"state":"queued","pos":2})
            assert (await play("key")).json()["pos"] == 2
            login(12)
            page = await c.get("/music")
            assert 'id="m-personal"' not in page.text
            assert (await c.get("/music/recommendations")).status_code == 403
            assert (await play("key",re.search('data-csrf="([^"]+)"',page.text)[1])).status_code == 404
            assert fake.await_count == 2
    core.db.c.close()


if __name__ == "__main__":
    import subprocess
    if len(sys.argv) == 2:
        asyncio.run(run(Path(sys.argv[1])))
        sys.exit(0)
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run([sys.executable, __file__, temp], check=True)
    print("Music OK")
