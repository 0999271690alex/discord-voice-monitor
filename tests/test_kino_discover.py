"""Перевірка добірок без мережі та живої бази."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


class DiscoverTests(unittest.TestCase):
    def test_collections_status_kind_and_failure(self):
        kino = types.ModuleType("kino")
        kino.TMDB_TOKEN = "test"
        tmdb = types.ModuleType("kinotmdb")
        tmdb.IMG = "https://image.tmdb.org/t/p/"
        tmdb._year = lambda date: int(date[:4]) if date and date[:4].isdigit() else None
        async def cached(key, ttl, fetch):
            if key.endswith(":top"):
                return None
            return {"results": [
                {"id": 7, "title": "Фільм", "name": "Серіал", "release_date": "2024-01-01",
                 "first_air_date": "2023-02-01", "poster_path": "/poster.jpg", "vote_average": 7.25, "vote_count": 100},
                {"id": 7, "title": "Дублікат", "poster_path": "/poster.jpg"},
                {"id": 8, "title": "Без постера"},
                {"id": 9, "title": "Мало голосів", "poster_path": "/poster.jpg", "vote_average": 9, "vote_count": 2},
                {"id": 11, "title": "Низький рейтинг", "poster_path": "/poster.jpg", "vote_average": 2, "vote_count": 200},
            ]}
        tmdb._cached = cached
        web = types.ModuleType("web")
        class DB:
            def q(self, sql, args):
                self.args = args
                return [{"id": 10, "kind": "movie", "tmdb_id": 7, "state": "ready"}]
        db = DB()
        web.core = types.SimpleNamespace(db=db)
        with patch.dict(sys.modules, {"kino": kino, "kinotmdb": tmdb, "web": web}):
            spec = importlib.util.spec_from_file_location("kino_discover_tested", Path(__file__).resolve().parents[1] / "kino_discover.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sections = asyncio.run(module.collections(123))
        self.assertEqual(db.args, (123,))
        by = {s["key"]: s for s in sections}
        self.assertEqual(len(sections), 12)
        self.assertEqual([s["key"] for s in sections][9:11], ["series", "anime"])
        self.assertIsNone(by["top"]["items"])
        movie = by["new"]["items"]
        self.assertEqual(len(movie), 1)
        self.assertEqual((movie[0]["iid"], movie[0]["state"], movie[0]["year"]), (10, "ready", 2024))
        series = by["series"]["items"][0]
        self.assertEqual((series["kind"], series["iid"], series["year"]), ("series", None, 2023))

    def test_selection_uses_ukrainian_release_and_vote_thresholds(self):
        kino = types.ModuleType("kino")
        kino.TMDB_TOKEN = "test"
        tmdb = types.ModuleType("kinotmdb")
        web = types.ModuleType("web")
        web.core = types.SimpleNamespace()
        with patch.dict(sys.modules, {"kino": kino, "kinotmdb": tmdb, "web": web}):
            spec = importlib.util.spec_from_file_location("kino_discover_config_tested", Path(__file__).resolve().parents[1] / "kino_discover.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        config = {key: (path, params) for key, _, path, params in module.COLLECTIONS}
        self.assertEqual(config["new"][1]["region"], "UA")
        for key in ("popular", "action", "comedy", "drama"):
            self.assertEqual(config[key][1]["region"], "UA")
            self.assertGreaterEqual(config[key][1]["vote_count.gte"], 100)
            self.assertGreaterEqual(config[key][1]["vote_average.gte"], 6)
        self.assertGreaterEqual(config["top"][1]["vote_count.gte"], 1000)
        self.assertEqual(set(config["series"][1]["without_genres"].split(",")), {"10763", "10764", "10767"})
        self.assertNotIn("region", config["animation"][1])


if __name__ == "__main__":
    unittest.main()
