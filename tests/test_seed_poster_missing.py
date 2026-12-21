import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kino
import kino_engine

try:
    import kinoweb
except Exception:  # noqa: BLE001 — сайт може не імпортуватись без залежностей/оточення
    kinoweb = None

TMDB = "https://image.tmdb.org/t/p/w500/a.jpg"


class DB:
    def __init__(self):
        self.data = {}

    def meta(self, key):
        return self.data.get(key)

    def set_meta(self, key, value):
        self.data[key] = value


class PosterFiles(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        p = patch.object(kino_engine, "SEED_POSTERS", self.dir)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._tmp.cleanup)

    def put(self, tid, img=True, typ=True):
        if img:
            Path(self.dir, f"{tid}.img").write_bytes(b"x")
        if typ:
            Path(self.dir, f"{tid}.type").write_text("image/jpeg")


class PosterSrcTests(PosterFiles):
    def test_tmdb_as_is(self):
        self.assertEqual(kino_engine.poster_src(TMDB), TMDB)

    def test_local_requires_both_files(self):
        url = "/kino/seed/poster/702462"
        self.assertEqual(kino_engine.poster_src(url), "")
        self.put("702462", img=True, typ=False)
        self.assertEqual(kino_engine.poster_src(url), "")
        self.put("702462")
        self.assertEqual(kino_engine.poster_src(url), url)

    def test_garbage(self):
        self.put("1")
        for bad in (None, "", 5, "http://image.tmdb.org/x", "/kino/seed/poster/", "/kino/seed/poster/1234567890",
                    "/kino/seed/poster/../1", "/kino/seed/poster/1/x", "https://evil/kino/seed/poster/1"):
            self.assertEqual(kino_engine.poster_src(bad), "", bad)


@unittest.skipIf(kinoweb is None, "kinoweb не імпортується тут")
class WebTests(PosterFiles):
    def item(self, poster):
        return {"hash": "abcdef0123", "name": "Film (2025) WEB-DL.mkv", "size": 1, "progress": 1, "tid": "5",
                "meta": {"tmdb": None, "toloka": {"title": "Фільм", "poster": poster}}}

    def test_seed_item_placeholder_without_file(self):
        it, _ = kinoweb.seed_item(self.item("/kino/seed/poster/5"))
        self.assertIsNone(it["poster"])
        self.assertNotIn("<img", kinoweb.poster_html(it))

    def test_seed_item_with_file(self):
        self.put("5")
        it, _ = kinoweb.seed_item(self.item("/kino/seed/poster/5"))
        self.assertEqual(it["poster"], "/kino/seed/poster/5")
        self.assertIn('src="/kino/seed/poster/5"', kinoweb.poster_html(it))

    def test_poster_html_missing_file(self):
        html = kinoweb.poster_html({"id": 1, "title": "T", "poster": "/kino/seed/poster/5"})
        self.assertNotIn("<img", html)
        self.assertIn("T", html)


class SeedMetaTests(PosterFiles):
    def run_meta(self, db, worker, find=None, save=None):
        async def fake_worker(*a, **k):
            return worker() if callable(worker) else worker

        async def fake_find(*a, **k):
            return find

        async def fake_save(c, url, tid):
            return save

        async def fake_imdb(*a, **k):
            return None

        with patch.object(kino, "worker", fake_worker), patch.object(kino_engine, "find_tmdb", fake_find), \
                patch.object(kino, "tmdb_by_imdb", fake_imdb), patch.object(kino_engine, "_save_poster", fake_save):
            return asyncio.run(kino_engine.seed_meta(db, "702462", "Potyah"))

    def test_rereads_cache_when_poster_file_gone(self):
        db = DB()
        db.data["autoseed_tmdb3:702462"] = json.dumps(
            {"tmdb": None, "voices": ["v"], "toloka": {"title": "Т", "poster": "/kino/seed/poster/702462"}})
        calls = []

        def worker():
            calls.append(1)
            return {"voices": ["new"], "card": {"title": "Т", "plot": "О", "poster": "https://toloka.to/p.jpg"}}

        d = self.run_meta(db, worker, save="/kino/seed/poster/702462")
        self.assertEqual(calls, [1])
        self.assertEqual(d["voices"], ["new"])
        self.assertNotIn("retry_at", d)

    def test_fresh_cache_not_reread(self):
        db = DB()
        self.put("702462")
        cached = {"tmdb": None, "voices": [], "toloka": {"title": "Т", "poster": "/kino/seed/poster/702462"}}
        db.data["autoseed_tmdb3:702462"] = json.dumps(cached)

        def worker():
            raise AssertionError("не мав викликатись")

        self.assertEqual(self.run_meta(db, worker), cached)

    def test_poster_not_saved_sets_retry(self):
        db = DB()
        d = self.run_meta(db, {"voices": [], "card": {"title": "Т", "poster": "https://toloka.to/p.jpg"}}, save=None)
        self.assertGreater(d["retry_at"], time.time() + kino_engine.SEED_META_RETRY - 60)
        self.assertEqual(json.loads(db.data["autoseed_tmdb3:702462"])["retry_at"], d["retry_at"])

    def test_retry_due_rereads(self):
        db = DB()
        db.data["autoseed_tmdb3:702462"] = json.dumps(
            {"tmdb": None, "voices": [], "toloka": {"poster": None}, "retry_at": time.time() - 1})
        d = self.run_meta(db, {"voices": ["x"], "card": {"title": "Т"}})
        self.assertEqual(d["voices"], ["x"])
        self.assertNotIn("retry_at", d)

    def test_retry_not_due_keeps_cache(self):
        db = DB()
        cached = {"tmdb": None, "voices": [], "toloka": {"poster": None}, "retry_at": time.time() + 3600}
        db.data["autoseed_tmdb3:702462"] = json.dumps(cached)

        def worker():
            raise AssertionError("рано")

        self.assertEqual(self.run_meta(db, worker), cached)

    def test_worker_down_keeps_known(self):
        db = DB()
        old = {"tmdb": {"id": 7, "kind": "movie", "title": "Кіно", "poster": None}, "voices": ["Дубляж"],
               "toloka": {"title": "Т", "overview": "Опис", "trailer": "yt", "poster": "/kino/seed/poster/702462"}}
        db.data["autoseed_tmdb3:702462"] = json.dumps(old)

        def worker():
            raise kino.KinoError("воркер лежить")

        d = self.run_meta(db, worker, find=None)
        self.assertEqual(d["tmdb"], old["tmdb"])
        self.assertEqual(d["voices"], ["Дубляж"])
        self.assertEqual(d["toloka"]["overview"], "Опис")
        self.assertEqual(d["toloka"]["trailer"], "yt")
        self.assertIsNone(d["toloka"]["poster"])
        self.assertGreater(d["retry_at"], time.time())

    def test_worker_down_no_cache(self):
        db = DB()

        def worker():
            raise kino.KinoError("лежить")

        d = self.run_meta(db, worker)
        self.assertIn("retry_at", d)
        self.assertEqual(d["voices"], [])


if __name__ == "__main__":
    unittest.main()
