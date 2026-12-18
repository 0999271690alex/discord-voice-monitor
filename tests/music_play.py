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
    import ytm_public as yp
    w.dirs.ts = time.time()
    w._access[11] = w._access[12] = (True, time.time())
    yp._known = {"key12345678"}
    yp._sections = {"trending": {"key": "trending", "title": "Тренди України", "cover": "", "tracks": [
        {"id": "key12345678", "title": "Пісня", "artist": "Гурт", "cover": ""}]}}
    yp._expires = time.monotonic() + 90
    signer = itsdangerous.TimestampSigner(w._secret_key())

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url="https://testserver") as c:
        assert (await c.post("/music/play",json={})).status_code == 403
        def login(uid):
            c.cookies.clear()
            c.cookies.set("vm_session",signer.sign(base64.b64encode(json.dumps({"uid":uid}).encode())).decode())
        login(11)
        page = await c.get("/music")
        assert page.status_code == 200 and 'id="m-auto"' in page.text and 'id="m-now"' in page.text
        assert 'data-id="1"' in page.text and 'data-id="3"' not in page.text
        assert 'class="stats-mono"' not in page.text and 'music.css' in page.text
        assert 'class="stats-head"' in page.text and 'stats-nav-icon' in page.text   # лише моно-шапка, тіло зі старим виглядом
        assert 'class="m-auto-head"' in page.text
        assert (await c.get("/music/picks")).json()["sections"][0]["title"] == "Тренди України"
        assert (await c.get("/music/recommendations")).status_code == 404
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
            assert (await play("key12345678")).status_code == 429
            mc._last.clear()
            assert (await play(1)).status_code == 429
            mc._last.clear()
            fake.return_value = httpx.Response(200,json={"ok":True,"state":"queued","pos":2})
            assert (await play("key12345678")).json()["pos"] == 2
            # Вставлене посилання: сесія, CSRF, білий список
            async def add(url, token=csrf):
                mc._last.clear()
                return await c.post("/music/add",json={"url":url,"csrf":token})
            before = fake.await_count
            fake.return_value = httpx.Response(200,json={"ok":True,"state":"queued","pos":4,"channel":"test","count":1,"title":"Нова"})
            for bad in ["http://youtu.be/dQw4w9WgXcQ","https://youtube.com@evil.example/x","https://evil.example/?u=youtube.com",
                        "javascript:alert(1)","https://youtu.be/"+"a"*600,12,None]:
                assert (await add(bad)).status_code == 400
            assert (await add("https://youtu.be/dQw4w9WgXcQ","wrong")).status_code == 403
            assert fake.await_count == before
            ok = await add("https://youtu.be/dQw4w9WgXcQ")
            assert ok.json()["text"] == "Додано в чергу: Нова · 4-й у черзі", ok.text
            assert fake.call_args.kwargs["json"] == {"user":11,"guild":5000,"url":"https://youtu.be/dQw4w9WgXcQ"}
            # «Зараз грає»: грає / тихо / бот лежить — ніколи не 500
            now_get = AsyncMock(return_value=httpx.Response(200,json={"playing":True,"title":"Пісня","artist":"Гурт",
                "requester_id":11,"elapsed":5,"duration":100,"channel":"test","queue":[{"title":"Далі","url":"x"}]}))
            with patch.object(mc.httpx.AsyncClient,"get",new=now_get):
                mc._now_cache.clear()
                data = (await c.request("GET","/music/now")).json()
                assert data["playing"] and data["title"] == "Пісня" and "requester_id" not in data
                assert data["requester"]["id"] == "11" and data["requester"]["name"] and data["queue"] == [{"title":"Далі"}]
                now_get.return_value = httpx.Response(200,json={"playing":False})
                mc._now_cache.clear()
                assert (await c.request("GET","/music/now")).json() == {"playing":False}
                now_get.side_effect = httpx.ConnectError("down")
                mc._now_cache.clear()
                down = await c.request("GET","/music/now")
                assert down.status_code == 200 and down.json() == {"playing":False,"down":True}
            fake.return_value = httpx.Response(200,json={"ok":True,"state":"queued","pos":2})
            anon = httpx.AsyncClient(transport=httpx.ASGITransport(app=w.app), base_url="https://testserver")
            async with anon:
                assert (await anon.get("/music/now")).status_code in (302,303,307,403)
                assert (await anon.request("POST","/music/add",json={"url":"https://youtu.be/x","csrf":"x"})).status_code == 403
                assert (await anon.get("/music/picks")).status_code in (302,303,307,403)
            login(12)
            page = await c.get("/music")
            assert 'id="m-auto"' in page.text
            assert (await c.get("/music/picks")).json()["sections"]
            mc._last.clear()
            # публічні добірки доступні кожному, хто має доступ до сайту; ліміти рахуються на людину
            assert (await play("key12345678",re.search('data-csrf="([^"]+)"',page.text)[1])).json()["state"] == "queued"
            assert fake.await_count == 4
            assert fake.call_args.kwargs["json"] == {"user":12,"guild":5000,"url":"https://www.youtube.com/watch?v=key12345678"}
    core.db.c.close()


if __name__ == "__main__":
    import subprocess
    if len(sys.argv) == 2:
        asyncio.run(run(Path(sys.argv[1])))
        sys.exit(0)
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run([sys.executable, __file__, temp], check=True)
    print("Music OK")
