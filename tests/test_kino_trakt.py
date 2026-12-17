"""Trakt-рядки добірок на заглушках: у справжній Trakt і TMDB тест не ходить."""
import asyncio
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]


def load(name, **mods):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def trakt_list(kind, tmdb_ids):
    return [{kind: {"ids": {"tmdb": t, "trakt": 1}}} for t in tmdb_ids]


class Resp:
    def __init__(self, status, data):
        self.status_code, self._d = status, data

    def json(self):
        return self._d


class FakeClient:
    """Підміна httpx.AsyncClient для Trakt: response або виняток по шляху."""
    def __init__(self, behaviour, calls):
        self.behaviour, self.calls = behaviour, calls

    async def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        b = self.behaviour(url) if callable(self.behaviour) else self.behaviour
        if isinstance(b, Exception):
            raise b
        return b


class Base(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"TRAKT_CLIENT_ID": "secret-key-123", "TRAKT_ROWS": "1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.kino = types.ModuleType("kino")
        self.kino.TMDB_TOKEN = "t"
        self.tmdb = types.ModuleType("kinotmdb")
        self.tmdb.IMG = "https://image.tmdb.org/t/p/"
        self.tmdb._year = lambda d: int(d[:4]) if d and d[:4].isdigit() else None
        self.store, self.tmdb_calls, self.trakt_calls = {}, [], []
        self.trakt_behaviour = Resp(200, [])
        self.tmdb._get = self.fake_get
        self.tmdb._cached = self.fake_cached
        self.tmdb._cached_with = self.fake_cached_with
        web = types.ModuleType("web")
        web.core = types.SimpleNamespace(db=types.SimpleNamespace(q=lambda s, a: []))
        p = patch.dict(sys.modules, {"kino": self.kino, "kinotmdb": self.tmdb, "web": web})
        p.start()
        self.addCleanup(p.stop)
        self.trakt = load("kino_trakt")
        sys.modules["kino_trakt"] = self.trakt
        self.addCleanup(sys.modules.pop, "kino_trakt", None)
        self.disc = load("kino_discover")

    async def fake_get(self, c, path, **params):
        self.tmdb_calls.append(path)
        parts = path.strip("/").split("/")
        if parts[0] in ("movie", "tv") and len(parts) == 2 and parts[1].isdigit():
            i = int(parts[1])
            if i == 404:
                return None
            return {"id": i, "title": f"Фільм {i}", "name": f"Серіал {i}", "poster_path": f"/p{i}.jpg",
                    "release_date": "2024-05-01", "first_air_date": "2023-01-01", "vote_average": 7.5, "vote_count": 500, "genres": [{"id": 10767 if i % 100 == 13 else 18}], "extra": "x" * 50}
        # списки TMDB (fallback)
        return {"results": [{"id": 900 + len(self.tmdb_calls), "title": "TMDB " + path, "poster_path": "/q.jpg",
                             "vote_average": 7, "vote_count": 500, "release_date": "2024-01-01", "name": "TMDB tv"}]}

    async def fake_cached_with(self, c, key, ttl, fetch):
        return await self.fake_cached(key, ttl, fetch)

    async def fake_cached(self, key, ttl, fetch):
        if key in self.store:
            return self.store[key]
        with patch.object(httpx, "AsyncClient", lambda *a, **k: FakeClient(self.trakt_behaviour, self.trakt_calls)):
            data = await fetch(FakeClient(self.trakt_behaviour, self.trakt_calls))
        if data is not None:
            self.store[key] = data
        return data

    def run_rows(self):
        return {s["key"]: s for s in asyncio.run(self.disc.collections(1))}


class TraktTests(Base):
    def test_trakt_rows_order_and_headers(self):
        self.trakt_behaviour = Resp(200, trakt_list("movie", [5, 3, 5, 7] + list(range(20, 30))) + [{"movie": {"ids": {"tmdb": None}}}, {"movie": {}}, {}])
        rows = self.run_rows()
        self.assertEqual([i["id"] for i in rows["trending"]["items"]], [5, 3, 7] + list(range(20, 30)))
        self.assertTrue(rows["trending"]["trakt"])
        self.assertEqual(rows["trending"]["items"][0]["title"], "Фільм 5")
        url, headers = self.trakt_calls[0]
        self.assertTrue(url.startswith("https://api.trakt.tv/"))
        self.assertEqual(headers["trakt-api-version"], "2")
        self.assertEqual(headers["trakt-api-key"], "secret-key-123")

    def test_dedupe_between_trakt_rows(self):
        self.trakt_behaviour = Resp(200, trakt_list("movie", list(range(1, 13))))
        rows = self.run_rows()
        self.assertEqual([i["id"] for i in rows["trending"]["items"]], list(range(1, 13)))
        self.assertEqual(rows["anticipated"]["items"], [])
        self.assertEqual(rows["weekly"]["items"], [])

    def test_series_kind_from_shows(self):
        self.trakt_behaviour = lambda u: Resp(200, trakt_list("show", [13] + list(range(40, 52))) if "/shows/" in u else trakt_list("movie", list(range(1, 13))))
        rows = self.run_rows()
        self.assertIn("/tv/13", self.tmdb_calls)
        ids = [i["id"] for i in rows["series"]["items"]]
        self.assertNotIn(13, ids)                      # жанр 10767 відсіяно
        self.assertEqual(ids[0], 40)
        self.assertEqual(rows["series"]["items"][0]["kind"], "series")

    def test_no_tmdb_id_only_falls_back(self):
        self.trakt_behaviour = Resp(200, [{"movie": {"ids": {}}}])
        rows = self.run_rows()
        self.assertFalse(rows["trending"]["trakt"])
        self.assertTrue(rows["trending"]["items"])

    def test_missing_cards_skipped(self):
        self.trakt_behaviour = Resp(200, trakt_list("movie", [404, 6] + list(range(20, 30))))
        rows = self.run_rows()
        self.assertEqual([i["id"] for i in rows["trending"]["items"]][:2], [6, 20])

    def test_short_list_falls_back(self):
        self.trakt_behaviour = Resp(200, trakt_list("movie", [1, 2, 3]))
        rows = self.run_rows()
        self.assertFalse(rows["trending"]["trakt"])
        self.assertTrue(rows["trending"]["items"])

    def test_fallback_rows_not_deduped_and_empty_row_not_global_failure(self):
        def beh(u):
            return Resp(200, []) if "anticipated" in u else Resp(200, trakt_list("movie", list(range(1, 13))))
        self.trakt_behaviour = beh
        rows = self.run_rows()
        self.assertTrue(rows["trending"]["trakt"])
        self.assertFalse(rows["anticipated"]["trakt"])
        self.assertTrue(rows["anticipated"]["items"])      # fallback TMDB лишився
        self.assertTrue(rows["series"]["trakt"] or rows["series"]["items"])

    def test_no_key_fallback_without_trakt_calls(self):
        os.environ.pop("TRAKT_CLIENT_ID")
        rows = self.run_rows()
        self.assertEqual(self.trakt_calls, [])
        self.assertFalse(rows["trending"]["trakt"])
        self.assertIn("/trending/movie/day", self.tmdb_calls)
        self.assertTrue(rows["trending"]["items"])

    def test_switch_off(self):
        os.environ["TRAKT_ROWS"] = "0"
        self.run_rows()
        self.assertEqual(self.trakt_calls, [])

    def test_429_fallback_single_warning_and_backoff(self):
        self.trakt_behaviour = Resp(429, None)
        with self.assertLogs("kino_trakt", "WARNING") as cm:
            rows = self.run_rows()
            self.run_rows()
        self.assertEqual(len(cm.records), 1)
        self.assertNotIn("secret-key-123", cm.output[0])
        self.assertEqual(len(self.trakt_calls), 1)       # решта рядків і повтор пішли на паузу
        self.assertFalse(rows["trending"]["trakt"])
        self.assertTrue(rows["trending"]["items"])

    def test_timeout_fallback(self):
        self.trakt_behaviour = httpx.ReadTimeout("slow")
        with self.assertLogs("kino_trakt", "WARNING"):
            rows = self.run_rows()
        self.assertTrue(rows["series"]["items"])
        self.assertFalse(rows["series"]["trakt"])

    def test_cache_no_second_request(self):
        self.trakt_behaviour = Resp(200, trakt_list("movie", list(range(1, 13))))
        self.run_rows()
        n, m = len(self.trakt_calls), len(self.tmdb_calls)
        self.run_rows()
        self.assertEqual(len(self.trakt_calls), n)
        self.assertTrue(len(self.tmdb_calls) <= m + 20)  # лише не закешовані TMDB-рядки


if __name__ == "__main__":
    unittest.main()
