"""Публічні добірки YouTube Music: фейковий клієнт ytmusicapi, мережі немає."""
import asyncio
import time
import unittest
from unittest.mock import Mock, patch

import ytm_public as m

IMG = "https://i.ytimg.com/vi/aaaaaaaaaaa/hqdefault.jpg"
COVER = "https://yt3.googleusercontent.com/abc=s576"


def track(vid, title="Трек", artist="Гурт", **extra):
    return {"videoId": vid, "title": title, "artists": [{"name": artist}], "thumbnails":
            [{"url": IMG, "width": 400}, {"url": "https://evil.example/x.jpg", "width": 900}], **extra}


def trending_sub(section):
    return section["subtitle"]


def fake_client():
    client = Mock()
    client.get_charts.return_value = {"videos": [
        {"title": "Daily Top Music Videos - Ukraine", "playlistId": "PLdaily"},
        {"title": "Trending 20 Ukraine", "playlistId": "OLAK5uy_trending", "thumbnails": [{"url": COVER, "width": 576}]}]}
    client.search.return_value = [{"title": "Хіти", "author": "YouTube Music", "browseId": "VLRDCLAK5uy_x"}]
    lists = {"OLAK5uy_trending": [track("aaaaaaaaaaa"), track("aaaaaaaaaaa"), track("bad id"),
                                  track("ccccccccccc", isAvailable=False), track("ddddddddddd", title="")],
             "RDCLAK5uy_x": [track("eeeeeeeeeee")]}
    client.get_playlist.side_effect = lambda pid, limit=100: {"tracks": lists[pid], "thumbnails": []}
    return client


class PublicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in (("_sections", {}), ("_known", set()), ("_known_prev", set()),
                            ("_expires", 0.0), ("_refresh", None)):
            self.enterContext(patch.object(m, name, value))

    async def test_charts_and_moods(self):
        with patch.object(m, "_client", fake_client):
            result = await m.picks()
        sections = result["sections"]
        titles = ["Тренди України"] + [title for _, title, _ in m.SEARCHES]
        self.assertEqual([s["title"] for s in sections], titles)
        self.assertGreaterEqual(len(titles), 8)                                       # тренди + настрої й жанри
        self.assertEqual(trending_sub(sections[0]), "Гурт")
        trending = sections[0]
        self.assertEqual([t["id"] for t in trending["tracks"]], ["aaaaaaaaaaa"])      # дубль, поганий id, недоступні, без назви
        self.assertEqual(trending["cover"], COVER)
        self.assertEqual(trending["tracks"][0]["cover"], IMG)                         # чужий хост відкинуто
        self.assertEqual(sections[1]["tracks"][0]["id"], "eeeeeeeeeee")
        self.assertEqual(m.resolve("aaaaaaaaaaa"), "https://www.youtube.com/watch?v=aaaaaaaaaaa")

    async def test_resolve_only_from_cache(self):
        with patch.object(m, "_client", fake_client):
            await m.picks()
        for token in ("zzzzzzzzzzz", "https://evil.example/", "aaaaaaaaaaa&list=x", "", None, 5, "a" * 129):
            self.assertIsNone(m.resolve(token))
        self.assertTrue(m.resolve("eeeeeeeeeee"))

    async def test_cache_and_single_refresh(self):
        calls = Mock(side_effect=fake_client)
        with patch.object(m, "_client", calls):
            a, b = await asyncio.gather(m.picks(), m.picks())
            self.assertEqual(a, b)
            await m.picks()
        calls.assert_called_once()

    async def test_failure_keeps_previous_cache(self):
        with patch.object(m, "_client", fake_client):
            first = await m.picks()
        old_known = set(m._known)
        m._expires = 0
        with patch.object(m, "_client", side_effect=RuntimeError("секрет")):
            second = await m.picks()
            await m._refresh
        self.assertEqual(first["sections"], second["sections"])
        self.assertEqual(m._known, old_known)
        self.assertGreater(m._expires, time.monotonic())           # не довбемо YouTube щосекунди
        self.assertNotIn("секрет", str(second))

    async def test_one_playlist_fails(self):
        client = fake_client()
        original = client.get_playlist.side_effect
        client.get_playlist.side_effect = lambda pid, limit=100: (_ for _ in ()).throw(ValueError()) \
            if pid == "RDCLAK5uy_x" else original(pid, limit)
        with patch.object(m, "_client", lambda: client):
            result = await m.picks()
        self.assertEqual([s["title"] for s in result["sections"]], ["Тренди України"])

    async def test_empty_and_error(self):
        empty = Mock()
        empty.get_charts.return_value = {}
        empty.search.return_value = []
        with patch.object(m, "_client", lambda: empty):
            self.assertEqual((await m.picks())["sections"], [])
        self.assertIn("text", await m.picks())
        m._expires = 0
        broken = Mock()
        broken.get_charts.side_effect = broken.search.side_effect = RuntimeError
        with patch.object(m, "_client", lambda: broken):
            result = await m.picks()
        self.assertEqual(result["sections"], [])
        self.assertTrue(result["text"])

    async def test_slow_upstream_does_not_block_page(self):
        def slow():
            time.sleep(0.5)
            return fake_client()
        with patch.object(m, "WAIT_LIMIT", 0.05), patch.object(m, "_client", slow):
            start = time.monotonic()
            result = await m.picks()
            self.assertLess(time.monotonic() - start, 0.4)
            self.assertEqual(result["sections"], [])
            await m._refresh                                   # фонове оновлення доробляється
            self.assertEqual(len((await m.picks())["sections"]), 1 + len(m.SEARCHES))

    async def test_stale_served_without_waiting(self):
        with patch.object(m, "_client", fake_client):
            await m.picks()
        m._expires = 0
        with patch.object(m, "_client", lambda: time.sleep(0.3) or fake_client()):
            start = time.monotonic()
            result = await m.picks()
            self.assertLess(time.monotonic() - start, 0.2)
            self.assertEqual(len(result["sections"]), 1 + len(m.SEARCHES))
            await m._refresh

    async def test_previous_generation_still_resolves(self):
        with patch.object(m, "_client", fake_client):
            await m.picks()
        newer = fake_client()
        newer.get_charts.return_value = {"videos": [
            {"title": "Trending 20 Ukraine", "playlistId": "OLAK5uy_trending"}]}
        newer.get_playlist.side_effect = lambda pid, limit=100: {"tracks": [track("fffffffffff")]}
        newer.search.return_value = []
        m._expires = 0
        with patch.object(m, "_client", lambda: newer):
            await m.picks()
            await m._refresh
        self.assertTrue(m.resolve("fffffffffff"))
        self.assertTrue(m.resolve("aaaaaaaaaaa"))                 # відкрита вкладка зі старою добіркою ще працює


class PartialFlagTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, value in (("_sections", {}), ("_known", set()), ("_known_prev", set()),
                            ("_expires", 0.0), ("_refresh", None)):
            self.enterContext(patch.object(m, name, value))

    async def test_full_result_has_long_ttl_and_no_flag(self):
        with patch.object(m, "_client", fake_client):
            result = await m.picks()
            await m._refresh
            result = await m.picks()
        self.assertNotIn("partial", result)
        self.assertGreater(m._expires - time.monotonic(), m.PARTIAL_TTL + 60)

    async def test_incomplete_result_is_flagged_and_refreshed_soon(self):
        client = fake_client()
        client.search.side_effect = lambda q, **kw: [] if q == "Rock hits" else [
            {"title": "Хіти", "author": "YouTube Music", "browseId": "VLRDCLAK5uy_x"}]
        with patch.object(m, "_client", lambda: client):
            await m.picks()
            await m._refresh
            result = await m.picks()
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["sections"]), len(m.SEARCHES))
        self.assertLessEqual(m._expires - time.monotonic(), m.PARTIAL_TTL)

    async def test_stable_gap_does_not_hammer_youtube(self):
        client = fake_client()
        client.search.side_effect = lambda q, **kw: [] if q == "Rock hits" else [
            {"title": "Хіти", "author": "YouTube Music", "browseId": "VLRDCLAK5uy_x"}]
        with patch.object(m, "_client", lambda: client):
            await m.picks()
            await m._refresh
            self.assertLessEqual(m._expires - time.monotonic(), m.PARTIAL_TTL)      # перший прохід: кількість зросла
            m._expires = 0
            result = await m.picks()
            await m._refresh
        self.assertEqual(result["total"], m.TOTAL)
        self.assertGreater(m._expires - time.monotonic(), m.PARTIAL_TTL + 60)       # другий: не зросла, звичайний TTL
        self.assertTrue((await m.picks())["partial"])                               # клієнт усе одно знає про неповноту

    async def test_unavailable_is_partial_with_text(self):
        empty = Mock()
        empty.get_charts.return_value = {}
        empty.search.return_value = []
        with patch.object(m, "_client", lambda: empty):
            result = await m.picks()
        self.assertTrue(result["partial"] and result["text"])

    async def test_flag_while_refresh_running(self):
        with patch.object(m, "_client", fake_client):
            await m.picks()
            await m._refresh
        m._expires = 0
        with patch.object(m, "_client", lambda: time.sleep(0.2) or fake_client()):
            result = await m.picks()
            self.assertTrue(result["partial"])
            await m._refresh


class SubtitleTests(unittest.TestCase):
    def test_artists_deduplicated_and_trimmed(self):
        tracks = [{"artist": "A, B"}, {"artist": "B"}, {"artist": "C"}, {"artist": ""}, {"artist": "D"}, {"artist": "E"}]
        self.assertEqual(m._subtitle(tracks), "A, B, C, D та ін.")
        self.assertEqual(m._subtitle([{"artist": "Гурт"}]), "Гурт")
        self.assertEqual(m._subtitle([]), "")


class PartialTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_result_visible_before_all_done(self):
        for name, value in (("_sections", {}), ("_known", set()), ("_known_prev", set()),
                            ("_expires", 0.0), ("_refresh", None)):
            self.enterContext(patch.object(m, name, value))
        client = fake_client()
        original = client.search.side_effect

        def slow_search(query, **kw):
            if query == "Rock hits":
                time.sleep(0.4)
            return [{"title": "Хіти", "author": "YouTube Music", "browseId": "VLRDCLAK5uy_x",
                     "thumbnails": [{"url": COVER, "width": 300}]}]
        client.search.side_effect = slow_search
        with patch.object(m, "WAIT_LIMIT", 0.2), patch.object(m, "_client", lambda: client):
            result = await m.picks()
            self.assertTrue(result["sections"])                      # перші добірки вже є, не чекаємо на рок
            self.assertLess(len(result["sections"]), 1 + len(m.SEARCHES))
            self.assertTrue(m.resolve("eeeeeeeeeee"))                # їхні треки вже можна запускати
            await m._refresh
        self.assertEqual(len((await m.picks())["sections"]), 1 + len(m.SEARCHES))


class ImageTests(unittest.TestCase):
    def test_hosts(self):
        for url in (IMG, COVER, "https://lh3.googleusercontent.com/a=w60", "https://i1.sndcdn.com/x.jpg"):
            self.assertEqual(m.safe_img(url), url)
        for url in ("http://i.ytimg.com/a.jpg", "https://evil.example/a.jpg", "https://i.ytimg.com@evil.example/a",
                    "https://i.ytimg.com:444/a.jpg", "https://googleusercontent.com.evil.example/a",
                    "javascript:alert(1)", "https://i.ytimg.com/a b", "https://i.ytimg.com/" + "a" * 400, None, 7):
            self.assertEqual(m.safe_img(url), "")


if __name__ == "__main__":
    unittest.main()
