"""Імпорт плейлиста YouTube за посиланням (musiclists._import + ytm_public.parse_playlist_link/load_playlist).
Без мережі: ytmusicapi підмінено підробкою, бот теж."""
import asyncio
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import requests

import musiclists as ml
import ytm_public as yp
from test_musiclists import A, B, GUILD, Base, names

PID = "PLabcDEF_123-xyz"
GOOD = [
    "https://www.youtube.com/playlist?list=" + PID,
    "https://music.youtube.com/playlist?list=" + PID,
    "https://youtube.com/playlist?list=" + PID,
    "https://youtu.be/aaaaaaaaaaa?list=" + PID,
    "https://www.youtube.com/watch?v=aaaaaaaaaaa&list=" + PID + "&index=3",
    "  https://music.youtube.com/playlist?list=" + PID + "&si=abc  ",
    "https://www.youtube.com/playlist?list=" + PID + "\n",         # зайві пробіли з буфера обміну прибираємо
]
BAD = [
    "http://www.youtube.com/playlist?list=" + PID,            # не https
    "http://localhost/playlist?list=" + PID,
    "https://localhost/playlist?list=" + PID,
    "https://127.0.0.1/playlist?list=" + PID,
    "https://evil.example/playlist?list=" + PID,
    "https://youtube.com.evil.example/playlist?list=" + PID,
    "https://notyoutube.com/playlist?list=" + PID,
    "https://m.youtube.com/playlist?list=" + PID,             # поза переліком хостів
    "javascript:alert(1)//youtube.com/playlist?list=" + PID,
    "https://www.youtube.com/playlist",                       # без list=
    "https://www.youtube.com/playlist?list=",
    "https://www.youtube.com/playlist?list=" + PID + "&list=PLother12345",   # два list=
    "https://www.youtube.com/playlist?list=a b",
    "https://www.youtube.com/playlist?list=" + "x" * 81,
    "https://www.youtube.com/playlist?list=../../etc",
    "https://user:pass@www.youtube.com/playlist?list=" + PID,
    "https://www.youtube.com@evil.example/playlist?list=" + PID,
    "https://www.youtube.com:8443/playlist?list=" + PID,
    "https://www.youtube.com\\@evil.example/playlist?list=" + PID,
    "https://www.youtube.com/playlist?list=" + PID + "&x=" + "a" * 300,   # задовга
    "https://www.youtube.com/play\nlist?list=" + PID,
    "https://www.youtube.com/playlist?list=" + PID + "\x00",
    "https://www.youtu\u0431e.com/playlist?list=" + PID,       # не ASCII
    "", "   ", None, 5, ["https://www.youtube.com/playlist?list=" + PID],
]


def track(n, **kw):
    item = {"videoId": "v%010d" % n, "title": f"Трек {n}", "artists": [{"name": "Гурт"}, {"name": None}],
            "thumbnails": [{"url": "https://i.ytimg.com/vi/x/hq.jpg", "width": 120, "height": 120}], "isAvailable": True}
    item.update(kw)
    return item


class FakeClient:
    def __init__(self, data=None, exc=None, delay=0):
        self.data, self.exc, self.delay, self.calls = data, exc, delay, []

    def get_playlist(self, pid, limit=100, **kw):
        self.calls.append((pid, limit))
        if self.delay:
            time.sleep(self.delay)
        if self.exc:
            raise self.exc
        return self.data


def playlist(n=3, title="Мій мікс", **extra):
    return {"title": title, "thumbnails": [{"url": "https://i.ytimg.com/vi/c.jpg", "width": 300}],
            "trackCount": n, "tracks": [track(i) for i in range(1, n + 1)], **extra}


BARE_GOOD = ["youtube.com/playlist?list=" + PID, "www.youtube.com/playlist?list=" + PID, "music.youtube.com/playlist?list=" + PID,
             "youtu.be/aaaaaaaaaaa?list=" + PID, "YouTube.com/playlist?list=" + PID]
BARE_BAD = ["m.youtube.com/playlist?list=" + PID, "localhost/playlist?list=" + PID, "youtube.com.evil.example/playlist?list=" + PID,
            "youtube.com@evil.example/playlist?list=" + PID, "evil.example/youtube.com/playlist?list=" + PID,
            "youtube.com:8080/playlist?list=" + PID, "youtube.com/playlist", "//youtube.com/playlist?list=" + PID,
            "ftp://youtube.com/playlist?list=" + PID, "youtube.com\\@evil/playlist?list=" + PID]


class Links(unittest.TestCase):
    def test_bare_host(self):
        for url in BARE_GOOD:
            self.assertEqual(yp.parse_playlist_link(url), PID, url)
        for url in BARE_BAD:
            self.assertIsNone(yp.parse_playlist_link(url), url)

    def test_good(self):
        for url in GOOD:
            self.assertEqual(yp.parse_playlist_link(url), PID, url)

    def test_bad(self):
        for url in BAD:
            self.assertIsNone(yp.parse_playlist_link(url), repr(url))


class Import(Base):
    def setUp(self):
        super().setUp()
        for cache in (ml._import_last, ):
            self.enterContext(patch.dict(cache, clear=True))
        self.enterContext(patch.object(ml, "_importing", set()))
        self.enterContext(patch.object(yp, "_live", 0))
        self.client = FakeClient(playlist(3))
        self.enterContext(patch.object(yp, "_client", lambda: self.client))
        self.clock = [1000.0]
        self.enterContext(patch.object(ml, "_clock", lambda: self.clock[0]))

    async def imp(self, url=GOOD[0], uid=A, status=None):
        self.clock[0] += 11                                   # між викликами минає понад 10 с
        if status:
            return await self.bad(status, "import", url=url, uid=uid)
        return await self.ok("import", url=url, uid=uid)

    async def test_import_saved_as_own_list_with_source(self):
        result = await self.imp()
        lst = result["list"]
        self.assertEqual((lst["name"], lst["count"], lst["source"], lst["mine"], lst["shared"]),
                         ("Мій мікс", 3, "youtube", True, False))
        self.assertEqual(lst["cover"], "https://i.ytimg.com/vi/x/hq.jpg")
        self.assertIn("Імпортовано «Мій мікс»: 3 треки", result["text"])
        row = self.db.q("SELECT * FROM music_lists")[0]
        self.assertEqual((row["source"], row["src_id"], row["user_id"], row["shared"]), ("youtube", PID, A, 0))
        self.assertEqual(self.client.calls, [(PID, 200)])
        # звичайний плейлист: бачить автор, чужому 404; перейменування/показ/додавання працюють як у власного
        data = ml.overview(self.db, GUILD, A, names)
        self.assertEqual(data["mine"][0]["source"], "youtube")
        self.assertEqual(data["limits"]["imports"], 10)
        self.assertIsNone(ml.detail(self.db, GUILD, B, row["id"], names))
        await self.ok("rename", list=row["id"], name="Інакше")
        await self.ok("share", list=row["id"], shared=True)
        await self.ok("add", list=row["id"], play=1)
        friend = ml.overview(self.db, GUILD, B, names)["friends"][0]
        self.assertEqual((friend["name"], friend["source"], friend["mine"], friend["can_delete"]), ("Інакше", "youtube", False, False))
        self.assertEqual(ml.detail(self.db, GUILD, B, row["id"], names)["list"]["count"], 4)

    async def test_play_all_in_playlist_order(self):
        self.client.data = playlist(5)
        lid = (await self.imp())["list"]["id"]
        await self.ok("share", list=lid, shared=True)
        sent = self.bot.call_args.kwargs if self.bot.call_args else None
        self.assertIsNone(sent)                                # імпорт сам нічого не вмикає
        result = await self.ok("play", list=lid, uid=B)
        body = self.bot.call_args.kwargs["json"]
        self.assertEqual([i["title"] for i in body["items"]], [f"Трек {n}" for n in range(1, 6)])
        self.assertEqual(body["items"][0]["url"], "https://www.youtube.com/watch?v=v0000000001")
        self.assertEqual(body["items"][0]["artist"], "Гурт")
        self.assertEqual(body["user"], B)
        self.assertTrue(result["ok"])

    async def test_closed_unavailable_empty(self):
        server = type("YTMusicServerError", (Exception,), {})
        closed = [FakeClient(exc=RuntimeError("Playlist is private")), FakeClient(data={}), FakeClient(data=None),
                  FakeClient(exc=server("Server returned HTTP 404: Not Found.")),
                  FakeClient(exc=server("Server returned HTTP 403: Forbidden.")), FakeClient(exc=KeyError("x"))]
        empty = [FakeClient(data=playlist(0)), FakeClient(data={"title": "x", "tracks": [track(1, isAvailable=False)]}),
                 FakeClient(data={"title": "x", "tracks": [track(1, videoId=None), track(2, videoId="short")]})]
        for client in closed:
            self.client = client
            error = await self.imp(status=404)
            self.assertEqual(error["error"], "yt closed")
            self.assertEqual(error["text"], ml.TEXTS["yt closed"])
            self.assertIn("приватний, порожній або посилання хибне", error["text"])
        for client in empty:
            self.client = client
            error = await self.imp(status=404)
            self.assertEqual(error["error"], "yt empty")
            self.assertIn("нема треків, які можна додати", error["text"])
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM music_lists")[0]["n"], 0)

    async def test_network_down_is_not_closed(self):
        server = type("YTMusicServerError", (Exception,), {})
        for exc in (requests.ConnectionError("x"), requests.Timeout("x"), ImportError("ytmusicapi"),
                    server("Server returned HTTP 503: Service Unavailable."), server("Server returned HTTP 429: Too Many Requests."),
                    server("Server returned HTTP 500: Oops.")):
            self.client = FakeClient(exc=exc)
            self.assertEqual((await self.imp(status=502))["error"], "yt down", repr(exc))
        self.client = FakeClient(playlist(2), delay=0.3)
        with patch.object(yp, "IMPORT_TIMEOUT", 0.05):
            self.assertEqual((await self.imp(status=502))["error"], "yt down")
        self.assertEqual(yp._live, 1)                         # потік ще живий і враховується
        await asyncio.sleep(0.5)                              # потік добіг
        self.assertEqual(yp._live, 0)

    async def test_live_threads_block_new_imports(self):
        self.client = FakeClient(playlist(2), delay=0.5)
        with patch.object(yp, "IMPORT_TIMEOUT", 0.05):
            for n, uid in enumerate((A, B)):
                self.assertEqual((await self.imp(f"https://www.youtube.com/playlist?list=PLthread{n:04d}", uid=uid, status=502))["error"], "yt down")
            self.assertEqual(yp._live, 2)
            third = await self.imp("https://www.youtube.com/playlist?list=PLthread0099", uid=77, status=429)
            self.assertEqual(third["error"], "import busy")
            self.assertEqual(len(self.client.calls), 2)       # третій потік не стартував
        await asyncio.sleep(0.7)
        self.assertEqual(yp._live, 0)
        self.client = FakeClient(playlist(2))
        await self.imp("https://www.youtube.com/playlist?list=PLthread0099", uid=77)

    async def test_radio_looking_title_is_kept_from_youtube(self):
        self.client.data = playlist(2)
        self.client.data["tracks"][0]["title"] = "📻 Радіо-шоу"
        result = await self.imp()
        self.assertEqual(result["list"]["count"], 2)
        self.assertNotIn("пропущено", result["text"])

    async def test_bad_links_rejected_without_fetch(self):
        for url in BAD:
            error = await self.imp(url, status=400)
            self.assertEqual(error["error"], "bad link", url)
        self.assertEqual(self.client.calls, [])
        error = await self.bad(400, "import", uid=A)           # без поля url
        self.assertEqual(error["error"], "bad link")

    async def test_tracks_filtered_deduped_and_cleaned(self):
        data = playlist(0)
        data["tracks"] = [track(1), track(1), track(2, isAvailable=False), track(3, videoId=None),
                          track(4, title="<img src=x onerror=alert(1)> \u202e\n  Довга " + "я" * 300),
                          track(5, thumbnails=[{"url": "https://evil.example/a.jpg", "width": 100}]), "сміття", None,
                          track(6, title="")]
        data["trackCount"] = 9
        self.client.data = data
        result = await self.imp()
        items = ml.detail(self.db, GUILD, A, result["list"]["id"], names)["list"]["items"]
        self.assertEqual(len(items), 3)
        self.assertTrue(items[1]["title"].startswith("<img src=x onerror=alert(1)>"))     # текст як є: сторінка виводить textContent
        self.assertLessEqual(len(items[1]["title"]), 200)
        self.assertEqual(items[2]["cover"], "")                                        # чужий хост обкладинки відкинуто
        self.assertIn("на YouTube вони недоступні", result["text"])

    async def test_xss_and_long_name(self):
        self.client.data = playlist(2, title="<script>alert(1)</script>\u200b" + "Ж" * 80)
        lst = (await self.imp())["list"]
        self.assertEqual(len(lst["name"]), 40)
        self.assertTrue(lst["name"].endswith("…"))
        self.assertTrue(lst["name"].startswith("<script>alert(1)</script>"))
        self.assertNotIn("\u200b", lst["name"])
        self.client.data = playlist(2, title="\u202e\x00  ")
        self.assertEqual((await self.imp("https://www.youtube.com/playlist?list=PLsecond1234"))["list"]["name"],
                         "Плейлист з YouTube")

    async def test_track_limit_200(self):
        self.client.data = playlist(500)
        result = await self.imp()
        self.assertEqual(result["list"]["count"], 200)
        self.assertIn("Взяли перші 200 треків, решта лишилась на YouTube", result["text"])
        self.assertEqual(self.client.calls[0][1], 200)

    async def test_duplicate_import_and_other_user(self):
        await self.imp()
        self.assertEqual((await self.imp(status=409))["error"], "import dup")
        await self.imp(uid=B)                                  # інша людина може імпортувати той самий
        await self.ok("delete", list=1, uid=A)
        await self.imp()                                       # після видалення — знову можна
        with self.assertRaises(Exception):                     # і на рівні бази другого не буде
            self.db.x("INSERT INTO music_lists(guild_id,user_id,name,shared,created_at,source,src_id) VALUES(?,?,?,0,1,'youtube',?)",
                      (GUILD, B, "дубль", PID))

    async def test_import_limit_10_and_total_20(self):
        for n in range(10):
            await self.imp(f"https://www.youtube.com/playlist?list=PLimport{n:04d}")
        error = await self.imp("https://www.youtube.com/playlist?list=PLimport9999", status=409)
        self.assertEqual(error["error"], "imports limit")
        self.assertIn(f"вже {ml.MAX_IMPORTS}", error["text"])
        self.assertNotIn("вибери один", error["text"])
        for n in range(10):                                    # ще 10 власних → разом 20
            await self.new_list(f"L{n}")
        self.assertEqual((await self.bad(409, "create", name="21-й"))["error"], "lists limit")
        await self.ok("delete", list=1)                        # звільнили імпорт → ліміт 20 все одно тримає, а 10 імпортів знову можна
        await self.new_list("двадцятий")
        over = await self.imp("https://www.youtube.com/playlist?list=PLimport8888", status=409)
        self.assertEqual(over["error"], "imp lists limit")
        self.assertEqual(over["text"], "Плейлистів вже 20: це максимум. Видали непотрібний і спробуй ще раз.")
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM music_lists WHERE user_id=?", (A,))[0]["n"], 20)

    async def test_total_limit_blocks_import_before_fetch(self):
        for n in range(20):
            await self.new_list(f"L{n}")
        self.assertEqual((await self.imp(status=409))["error"], "imp lists limit")
        self.assertEqual(self.client.calls, [])

    async def test_rate_limit_one_per_10s(self):
        await self.imp()
        self.clock[0] += 3
        error = await self.bad(429, "import", url="https://www.youtube.com/playlist?list=PLsecond1234")
        self.assertEqual(error["error"], "import wait")
        self.assertEqual(len(self.client.calls), 1)
        self.clock[0] += 8
        await self.ok("import", url="https://www.youtube.com/playlist?list=PLsecond1234")

    async def test_rate_limit_is_per_user_and_typo_does_not_burn_it(self):
        await self.bad(400, "import", url="https://evil.example/x?list=PLabcdef12")
        await self.ok("import", url=GOOD[0])                   # одразу після помилки посилання — можна
        await self.ok("import", url="https://www.youtube.com/playlist?list=PLother1234", uid=B)

    async def test_no_parallel_import(self):
        self.client = FakeClient(playlist(2), delay=0.3)
        first = asyncio.create_task(self.call("import", url=GOOD[0]))
        await asyncio.sleep(0.1)
        second = await self.call("import", url="https://www.youtube.com/playlist?list=PLsecond1234")
        self.assertEqual(second[0], 429)
        self.assertEqual(second[1]["error"], "import busy")
        self.assertIn("ще триває", second[1]["text"])
        self.assertTrue((await first)["ok"])

    async def test_requires_session_csrf_origin(self):
        for kw in ({"csrf": "wrong"}, {"origin": "https://evil.example"}):
            error = await self.bad(403, "import", url=GOOD[0], **kw)
            self.assertEqual(error["error"], "forbidden")
        error = await self.bad(403, "import", url=GOOD[0], uid=0)
        self.assertEqual(self.client.calls, [])

    async def test_delete_rights(self):
        lid = (await self.imp())["list"]["id"]
        own = (await self.imp("https://www.youtube.com/playlist?list=PLsecond1234", uid=B))["list"]["id"]
        # чужий не видаляє; приватний чужий — 404, показаний чужий — 403
        self.assertEqual((await self.bad(404, "delete", list=lid, uid=B))["error"], "missing")
        await self.ok("share", list=lid, shared=True)
        self.assertEqual((await self.bad(403, "delete", list=lid, uid=B))["error"], "not yours")
        # адмін (інша людина): приватний імпорт не бачить і не видаляє
        admin = 99
        r = await self.admin_delete(own, admin)
        self.assertEqual(r[0], 404)
        # показаний імпорт — видаляє; показаний власний (не імпорт) — ні
        self.assertTrue(ml.overview(self.db, GUILD, admin, names, True)["friends"][0]["can_delete"])
        self.assertFalse(ml.overview(self.db, GUILD, admin, names, False)["friends"][0]["can_delete"])
        plain = await self.new_list("Власний", uid=B)
        await self.ok("share", list=plain, shared=True, uid=B)
        self.assertEqual((await self.admin_delete(plain, admin))[0], 403)
        self.assertTrue(all(not f["can_delete"] for f in ml.overview(self.db, GUILD, admin, names, True)["friends"] if f["source"] == ""))
        result = await self.admin_delete(lid, admin)
        self.assertTrue(result["ok"])
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM music_list_items WHERE list_id=?", (lid,))[0]["n"], 0)
        self.assertEqual(self.db.q("SELECT COUNT(*) n FROM music_lists WHERE id=?", (lid,))[0]["n"], 0)
        # звичайна людина без is_admin так само не може
        await self.ok("share", list=own, shared=True, uid=B)
        self.assertEqual((await self.admin_delete(own, admin, is_admin=False))[0], 403)

    async def admin_delete(self, lid, uid, is_admin=True):
        from test_musiclists import FakeRequest
        ml._hits.clear()
        result = await ml.post("delete", FakeRequest({"list": lid, "csrf": "tok"}), uid, GUILD, self.db, self.music_q, names, is_admin)
        return result if isinstance(result, dict) else (result.status_code, json.loads(result.body))

    async def test_migration_adds_columns_to_old_table(self):
        import sqlite3
        old = sqlite3.connect(":memory:", isolation_level=None)
        old.row_factory = sqlite3.Row
        old.execute("CREATE TABLE music_lists(id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,"
                    " name TEXT NOT NULL, shared INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)")
        old.execute("INSERT INTO music_lists(guild_id,user_id,name,shared,created_at) VALUES(1,2,'старий',1,1)")
        fake = type("D", (), {"c": old})()
        ml.init(fake)
        ml.init(fake)
        row = old.execute("SELECT * FROM music_lists").fetchone()
        self.assertEqual((row["source"], row["src_id"], row["name"]), ("", "", "старий"))


class Load(unittest.IsolatedAsyncioTestCase):
    async def test_does_not_block_loop(self):
        client = FakeClient(playlist(2), delay=0.3)
        with patch.object(yp, "_client", lambda: client), patch.object(yp, "_live", 0):
            ticks, stop = [], False

            async def ticker():
                while not stop:
                    ticks.append(1)
                    await asyncio.sleep(0.02)
            task = asyncio.create_task(ticker())
            data = await yp.load_playlist(PID)
            stop = True
            await task
        self.assertGreater(len(ticks), 5)
        self.assertEqual(len(data["tracks"]), 2)


if __name__ == "__main__":
    unittest.main()
