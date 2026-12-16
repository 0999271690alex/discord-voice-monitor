import ast
import asyncio
import html
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]


def function(filename, name, env):
    tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), filename, "exec"), env)
    return env[name]


class SeedCollectionTests(unittest.TestCase):
    def test_available_statuses_and_guild_scope(self):
        calls = []
        class DB:
            def q(self, sql, params):
                calls.append((sql, params))
                return [{"id": 11, "tmdb_id": 1, "state": "ready"},
                        {"id": 12, "tmdb_id": 2, "state": "processing"}]
        def card(href, it, tag="", sub=""):
            return f'<a href="{href}">{html.escape(it["title"])} {sub}</a>'
        seed = {"hash": "a" * 40, "progress": 1, "tm": 3}
        env = {"core": SimpleNamespace(db=DB()), "W": SimpleNamespace(guild_id=lambda: 47),
               "K": SimpleNamespace(seed_item=lambda seed: ({"kind": "movie", "tmdb_id": seed["tm"]}, "")),
               "card": card}
        render = function("kinonew.py", "seed_collection", env)
        parts = [{"id": i, "title": f"Film {i}", "year": 1990 + i} for i in range(1, 5)]
        result = render(parts, [seed])
        self.assertEqual(calls[0][1], (47,))
        self.assertIn("guild_id=?", calls[0][0])
        self.assertIn('/kino/11', result)
        self.assertIn("У кінозалі", result)
        self.assertIn('/kino/manage/12', result)
        self.assertIn("Готується", result)
        self.assertIn('/kino/seed/' + 'a' * 40, result)
        self.assertIn("Роздаємо", result)
        self.assertIn('/kino/t/movie/4', result)
        self.assertIn("Шукати роздачу", result)
        self.assertEqual(render([], []), "")

    def test_collection_order_and_current_film_excluded(self):
        async def run():
            async def get(_, path, **kw):
                if path == "/movie/2":
                    return {"belongs_to_collection": {"id": 10}}
                return {"parts": [{"id": 3, "title": "Three", "release_date": "1995-01-01"},
                                  {"id": 2, "title": "Two", "release_date": "1992-01-01"},
                                  {"id": 1, "title": "One", "release_date": "1990-01-01"}]}
            async def cached(key, ttl, loader):
                return await loader(None)
            env = {"asyncio": asyncio, "kino": SimpleNamespace(TMDB_TOKEN="set"), "_get": get,
                   "_cached": cached, "TTL_SEASON": 1, "TTL_COLLECTION": 1, "_collection_tasks": {},
                   "_year": lambda x: int(x[:4]) if x else None, "IMG": "https://image.tmdb.org/t/p/",
                   "httpx": SimpleNamespace(HTTPError=RuntimeError)}
            load = function("kinotmdb.py", "collection", env)
            parts, pending = await load(2)
            self.assertFalse(pending)
            return parts
        self.assertEqual([p["id"] for p in asyncio.run(run())], [1, 3])

    def test_slow_collection_keeps_task_running(self):
        async def run():
            calls = []
            async def get(_, path, **kw):
                calls.append(path)
                if path == "/movie/2":
                    await asyncio.sleep(2.05)
                    return {"belongs_to_collection": {"id": 10}}
                return {"parts": [{"id": 1, "title": "One", "release_date": "1990-01-01"}]}
            cache = {}
            async def cached(key, ttl, loader):
                if key not in cache:
                    cache[key] = await loader(None)
                return cache[key]
            env = {"asyncio": asyncio, "kino": SimpleNamespace(TMDB_TOKEN="set"), "_get": get,
                   "_cached": cached, "TTL_SEASON": 1, "TTL_COLLECTION": 1, "_collection_tasks": {},
                   "_year": lambda x: int(x[:4]) if x else None, "IMG": "https://image.tmdb.org/t/p/",
                   "httpx": SimpleNamespace(HTTPError=RuntimeError)}
            load = function("kinotmdb.py", "collection", env)
            parts, pending = await load(2)
            self.assertEqual(parts, [])
            self.assertTrue(pending)
            self.assertIn(2, env["_collection_tasks"])
            await asyncio.sleep(.12)
            # Задача вже завершена й прибрана з реєстру. Явний pending з timeout
            # все одно змусив сторінку надіслати повторний запит.
            self.assertNotIn(2, env["_collection_tasks"])
            parts, pending = await load(2)
            self.assertFalse(pending)
            self.assertEqual([x["id"] for x in parts], [1])
            self.assertEqual(calls, ["/movie/2", "/collection/10"])
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
