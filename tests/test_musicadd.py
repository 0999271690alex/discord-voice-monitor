"""Вставлене посилання (/music/add) і «Зараз грає»: перевірка адрес, ліміти, відповіді бота. Мережі немає."""
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

import httpx

import musiccontrol as m

GOOD = [
    "https://youtu.be/dQw4w9WgXcQ",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123",
    "https://youtube.com/playlist?list=PL123",
    "https://m.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
    "https://soundcloud.com/artist/track",
    "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC",
    "  https://YouTu.be/dQw4w9WgXcQ \n",
    "HTTPS://www.youtube.com/watch?v=dQw4w9WgXcQ",
]
BAD = [
    "http://youtu.be/dQw4w9WgXcQ", "file:///etc/passwd", "javascript:alert(1)", "ftp://youtube.com/x",
    "//youtube.com/watch?v=1", "youtube.com/watch?v=dQw4w9WgXcQ", "https://evil.example/watch?v=dQw4w9WgXcQ",
    "https://youtube.com@evil.example/x", "https://user:pass@youtube.com/watch?v=1",
    "https://youtube.com:8443/watch?v=1", "https://youtube.com:443/watch?v=1",
    "https://evil.example/?u=youtube.com", "https://evil.example/#https://youtu.be/x",
    "https://youtube.com.evil.example/watch?v=1", "https://notyoutube.com/watch?v=1",
    "https://www.youtube.com\\@evil.example/", "https://youtube.com/", "https://youtu.be",
    "https://youtu.be/ab cd", "https://youtu.be/a\nb", "https://youtu.be/\u0430\u0431", "https://youtu.be/" + "a" * 500,
    "https://[::1]/", "https://127.0.0.1/", "https://spotify.link/abc", "", " ", None, 5, ["https://youtu.be/x"],
]


class FakeRequest:
    def __init__(self, data, csrf="tok", origin=None):
        self.headers = {"content-type": "application/json", "host": "site.test", **({"origin": origin} if origin else {})}
        self.session = {"kcsrf": "tok"}
        self._data = data

    async def json(self):
        return self._data


def bot_reply(**fields):
    return httpx.Response(200, json={"ok": True, "state": "queued", "pos": 3, "channel": "Музика", "count": 1,
                                     "title": "Пісня", **fields})


class UrlTests(unittest.TestCase):
    def test_good(self):
        for url in GOOD:
            result = m.clean_url(url)
            self.assertTrue(result and result == url.strip(), url)

    def test_bad(self):
        for url in BAD:
            self.assertIsNone(m.clean_url(url), url)

    def test_limit(self):
        base = "https://youtu.be/"
        self.assertTrue(m.clean_url(base + "a" * (500 - len(base))))
        self.assertIsNone(m.clean_url(base + "a" * (501 - len(base))))

    def test_words(self):
        self.assertEqual([m._tracks_word(n) for n in (1, 2, 5, 11, 12, 21, 22, 100, 101)],
                         ["трек", "треки", "треків", "треків", "треків", "трек", "треки", "треків", "трек"])


class AddTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fake = types.SimpleNamespace(same_origin=lambda r: r.headers.get("origin", "http://site.test").endswith("site.test"))
        self.enterContext(patch.dict(sys.modules, {"kinoweb": fake}))
        for name in ("_last", "_recent", "_now_cache"):
            self.enterContext(patch.dict(getattr(m, name), clear=True))
        self.post = self.enterContext(patch.object(m.httpx.AsyncClient, "post", new=AsyncMock(return_value=bot_reply())))

    async def add(self, url="https://youtu.be/dQw4w9WgXcQ", uid=7, **kw):
        m._last.clear()
        return await m.add(FakeRequest({"url": url, "csrf": kw.get("csrf", "tok")}, origin=kw.get("origin")), uid, 5000)

    @staticmethod
    def body(response):
        import json
        return json.loads(response.body)

    async def test_ok_texts(self):
        result = await self.add()
        self.assertEqual(result["text"], "Додано в чергу: Пісня · 3-й у черзі")
        self.assertEqual(self.post.call_args.kwargs["json"],
                         {"guild": 5000, "user": 7, "url": "https://youtu.be/dQw4w9WgXcQ"})   # посилання на трек: лише трек
        m._recent.clear()
        self.post.return_value = bot_reply(state="started")
        self.assertEqual((await self.add())["text"], "Увімкнено в #Музика: Пісня")
        m._recent.clear()
        self.post.return_value = bot_reply(count=12)
        self.assertEqual((await self.add())["text"], "Додано в чергу: 12 треків")

    async def test_playlist_vs_track(self):
        yes = ["https://www.youtube.com/playlist?list=PL1", "https://music.youtube.com/playlist?list=OLAK5uy_x",
               "https://www.youtube.com/watch?list=PL1", "https://soundcloud.com/a/sets/b",
               "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", "https://open.spotify.com/intl-uk/album/4uLU6hMCjMI75M1A2tKUQC"]
        no = ["https://www.youtube.com/watch?v=abc&list=RDabc", "https://youtu.be/abc?list=PL1", "https://www.youtube.com/watch?v=abc",
              "https://soundcloud.com/a/b", "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC"]
        self.assertEqual([m.is_playlist(u) for u in yes], [True] * len(yes))
        self.assertEqual([m.is_playlist(u) for u in no], [False] * len(no))
        await self.add("https://www.youtube.com/playlist?list=PL1")
        self.assertTrue(self.post.call_args.kwargs["json"]["all"])
        await self.add("https://www.youtube.com/watch?v=abc&list=RDabc")
        self.assertNotIn("all", self.post.call_args.kwargs["json"])

    async def test_single_track_loses_playlist_params(self):
        """Посилання на трек зсередини плейлиста: боту йде чиста адреса, інакше він розгорне весь плейлист."""
        await self.add("https://www.youtube.com/watch?v=abc&list=PLxxx&index=4&start_radio=1")
        self.assertEqual(self.post.call_args.kwargs["json"]["url"], "https://www.youtube.com/watch?v=abc")
        await self.add("https://youtu.be/abc?list=PLxxx&t=30")
        self.assertEqual(self.post.call_args.kwargs["json"]["url"], "https://youtu.be/abc?t=30")
        await self.add("https://www.youtube.com/playlist?list=PL1")
        self.assertEqual(self.post.call_args.kwargs["json"]["url"], "https://www.youtube.com/playlist?list=PL1")

    def test_channels_profiles_search_rejected(self):
        for url in ("https://www.youtube.com/@someone", "https://www.youtube.com/channel/UCabc",
                    "https://www.youtube.com/results?search_query=x", "https://soundcloud.com/artist",
                    "https://www.youtube.com/feed/subscriptions"):
            self.assertIsNone(m.clean_url(url), url)
        self.assertTrue(m.clean_url("https://soundcloud.com/artist/track"))

    async def test_bad_url_does_not_block_next(self):
        m._last.clear()
        bad = await m.add(FakeRequest({"url": "http://youtu.be/x", "csrf": "tok"}), 7, 5000)
        self.assertEqual(bad.status_code, 400)
        good = await m.add(FakeRequest({"url": "https://youtu.be/dQw4w9WgXcQ", "csrf": "tok"}), 7, 5000)
        self.assertTrue(good["ok"])

    async def test_busy_without_channel(self):
        self.post.return_value = httpx.Response(409, json={"ok": False, "error": "busy"})
        self.assertEqual(self.body(await self.add())["text"], "Бот вже грає в іншому каналі.")

    async def test_bad_urls_never_reach_bot(self):
        for url in BAD:
            response = await self.add(url)
            self.assertEqual(response.status_code, 400, url)
            self.assertEqual(self.body(response)["text"], "Це не схоже на посилання на музику. Підійде YouTube, SoundCloud або Spotify.")
        self.post.assert_not_called()

    async def test_auth_and_csrf(self):
        self.assertEqual((await self.add(uid=0)).status_code, 403)
        self.assertEqual((await self.add(csrf="wrong")).status_code, 403)
        self.assertEqual((await self.add(csrf="")).status_code, 403)
        self.assertEqual((await self.add(origin="https://evil.example")).status_code, 403)
        req = FakeRequest({"url": "https://youtu.be/dQw4w9WgXcQ"})          # без csrf у тілі
        self.assertEqual((await m.add(req, 7, 5000)).status_code, 403)
        req = FakeRequest("not a dict")
        self.assertEqual((await m.add(req, 7, 5000)).status_code, 403)
        req = FakeRequest({"url": "https://youtu.be/dQw4w9WgXcQ", "csrf": "tok"})
        req.headers["content-type"] = "text/plain"
        self.assertEqual((await m.add(req, 7, 5000)).status_code, 400)
        self.post.assert_not_called()

    async def test_limits(self):
        self.assertTrue((await self.add())["ok"])
        again = await m.add(FakeRequest({"url": "https://youtu.be/other", "csrf": "tok"}), 7, 5000)
        self.assertEqual(again.status_code, 429)                              # частіше ніж раз на 3 с
        self.assertEqual((await self.add()).status_code, 429)                 # той самий трек за 10 с
        self.assertTrue((await self.add("https://youtu.be/other1"))["ok"])    # інший трек після паузи
        self.assertTrue((await self.add(uid=8))["ok"])                        # інша людина
        self.assertEqual(self.post.await_count, 3)

    async def test_bot_errors(self):
        cases = [(409, {"ok": False, "error": "not in voice"}, "Спершу зайди в голосовий канал у Діскорді 🎧"),
                 (404, {"ok": False, "error": "not found"}, "Бот не знайшов цей трек. Перевір, що посилання відкривається без входу."),
                 (409, {"ok": False, "error": "queue full"}, "Черга повна (до 100 треків). Спробуй, коли щось доіграє."),
                 (409, {"ok": False, "error": "busy", "channel": "Інший"}, "Бот вже грає в #Інший. Зайди туди або дочекайся, поки він звільниться."),
                 (502, {"ok": False, "error": "weird"}, "Музичний бот зараз не відповідає. Спробуй за кілька хвилин.")]
        for status, payload, text in cases:
            self.post.return_value = httpx.Response(status, json=payload)
            response = await self.add()
            self.assertEqual((response.status_code, self.body(response)["text"]), (status, text))
            m._recent.clear()
        self.post.side_effect = httpx.ConnectError("down")
        self.assertEqual((await self.add()).status_code, 502)
        self.post.side_effect = httpx.ReadTimeout("slow")
        self.assertEqual((await self.add("https://youtu.be/t1")).status_code, 504)
        self.post.side_effect = None
        self.post.return_value = httpx.Response(200, content=b"<html>")
        self.assertEqual((await self.add("https://youtu.be/t2")).status_code, 502)


class NowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(m._now_cache, clear=True))
        self.get = self.enterContext(patch.object(m.httpx.AsyncClient, "get", new=AsyncMock()))

    async def test_playing(self):
        self.get.return_value = httpx.Response(200, json={
            "playing": True, "paused": False, "title": " Пісня  <b>x</b> ", "artist": "Гурт",
            "thumb": "https://i.ytimg.com/vi/a/mq.jpg", "requester_id": 2**60, "elapsed": 61, "duration": 200,
            "channel": "Музика", "listeners": 2, "queue": [{"title": "Далі", "url": "x"}] * 9, "queue_total": 9,
            "surprise": "ignored"})
        data = await m.now(5000)
        self.assertEqual(data["title"], "Пісня <b>x</b>")                # текст, не розмітка: JS ставить textContent
        self.assertEqual((data["requester_id"], data["elapsed"], data["duration"], data["queue_total"]), (2**60, 61, 200, 9))
        self.assertEqual(len(data["queue"]), 5)
        self.assertNotIn("surprise", data)
        self.assertEqual(self.get.call_args.kwargs["params"], {"guild": 5000})

    async def test_cache_three_seconds(self):
        self.get.return_value = httpx.Response(200, json={"playing": False})
        await m.now(5000)
        await m.now(5000)
        self.get.assert_awaited_once()
        m._now_cache[5000] = (0, m._now_cache[5000][1])
        await m.now(5000)
        self.assertEqual(self.get.await_count, 2)

    async def test_silent_and_down(self):
        self.get.return_value = httpx.Response(200, json={"playing": False})
        self.assertEqual(await m.now(5000), {"playing": False})
        for failure in (httpx.ConnectError("down"), httpx.ReadTimeout("slow")):
            m._now_cache.clear()
            self.get.side_effect = failure
            self.assertEqual(await m.now(5000), {"playing": False, "down": True})
        m._now_cache.clear()
        self.get.side_effect = None
        for reply in (httpx.Response(500, json={}), httpx.Response(200, content=b"<html>")):
            m._now_cache.clear()
            self.get.return_value = reply
            self.assertEqual(await m.now(5000), {"playing": False, "down": True})

    async def test_garbage_from_bot(self):
        for raw in ([], "x", {"playing": "yes"}, {"playing": True, "title": 5, "elapsed": -4, "duration": "1",
                                                  "thumb": "https://evil.example/a.jpg", "requester_id": "7",
                                                  "queue": "x", "listeners": None}):
            self.get.return_value = httpx.Response(200, json=raw)
            m._now_cache.clear()
            data = await m.now(5000)
            if data["playing"]:
                self.assertEqual((data["title"], data["elapsed"], data["duration"], data["thumb"], data["requester_id"],
                                  data["queue"]), ("Без назви", 0, 0, "", 0, []))


if __name__ == "__main__":
    unittest.main()
