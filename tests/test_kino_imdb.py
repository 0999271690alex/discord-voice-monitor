"""Оцінки IMDb (kino_imdb): набір, коди з TMDB, фолбек. Усе на вигаданих даних, без мережі."""
import asyncio
import gzip
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Database:
    def __init__(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row

    def q(self, sql, params=()):
        return self.c.execute(sql, params).fetchall()

    def x(self, sql, params=()):
        self.c.execute(sql, params)
        self.c.commit()


DATA = "tconst\taverageRating\tnumVotes\ntt0000001\t5.7\t2100\ntt0111161\t9.3\t2900000\nсміття\n"


class Reply:
    def __init__(self, status, payload=None):
        self.status_code, self.payload = status, payload

    def json(self):
        return self.payload


class Client:
    def __init__(self, reply):
        self.reply, self.urls = reply, []

    async def get(self, url, **kw):
        self.urls.append(url)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class ImdbTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Database()
        self.addCleanup(self.db.c.close)
        log = types.SimpleNamespace(info=lambda *a: None, warning=lambda *a: None)
        core = types.SimpleNamespace(db=self.db, DB_PATH=os.path.join(self.tmp.name, "voice.db"), log=log)
        web = types.ModuleType("web")
        web.core = core
        kino = types.ModuleType("kino")
        kino.TMDB_TOKEN = "test"
        patch = mock.patch.dict(sys.modules, {"web": web, "kino": kino})
        patch.start()
        self.addCleanup(patch.stop)
        sys.modules.pop("kino_imdb", None)
        import kino_imdb
        self.m = kino_imdb
        self.m.MIN_ROWS = 2

    def archive(self, text=DATA, cut=0):
        path = os.path.join(self.tmp.name, "a.tsv.gz")
        blob = gzip.compress(text.encode())
        Path(path).write_bytes(blob[:len(blob) - cut] if cut else blob)
        return path

    def test_build_and_lookup(self):
        self.assertEqual(self.m.by_imdb(["tt0111161"]), {})          # бази ще нема
        self.assertEqual(self.m.build(self.archive(), self.m.db_path()), 2)
        self.assertEqual(self.m.by_imdb(["tt0111161", "tt0000001", "tt9999999", "../x", None]),
                         {"tt0111161": (9.3, 2900000), "tt0000001": (5.7, 2100)})

    def test_bad_download_keeps_last_good(self):
        self.m.build(self.archive(), self.m.db_path())
        for bad in (self.archive(cut=8), self.archive("<html>"), self.archive(DATA.split("tt0111161")[0])):
            with self.subTest(), self.assertRaises((EOFError, ValueError)):
                self.m.build(bad, self.m.db_path())
            self.assertIn("tt0111161", self.m.by_imdb(["tt0111161"]))
            self.assertFalse(os.path.exists(self.m.db_path() + ".new"))

    async def test_refresh_failure_and_schedule(self):
        async def boom(c, dest):
            Path(dest).write_bytes(b"half")
            raise self.m.httpx.ConnectError("нема мережі")

        now = time.time()
        self.assertTrue(self.m.due(now))
        with mock.patch.object(self.m, "_download", boom), self.assertRaises(self.m.httpx.ConnectError):
            await self.m.refresh()
        self.assertFalse(os.path.exists(self.m.db_path() + ".gz.part"))
        self.assertFalse(self.m.due(time.time()))                     # після невдачі — не одразу
        self.assertTrue(self.m.due(time.time() + self.m.RETRY + 1))

        async def good(c, dest):
            Path(dest).write_bytes(gzip.compress(DATA.encode()))

        with mock.patch.object(self.m, "_download", good):
            self.assertEqual(await self.m.refresh(), 2)
        self.assertFalse(self.m.due(time.time() + self.m.RETRY + 1))  # раз на добу
        self.assertTrue(self.m.due(time.time() + self.m.REFRESH + 1))

    async def test_lookup_queues_and_resolves(self):
        self.m.build(self.archive(), self.m.db_path())
        items = [{"kind": "movie", "id": 278, "rating": 8.7, "votes": 100}]
        self.assertEqual(self.m.apply(items), items)                  # коду ще нема — оцінка TMDB
        self.assertEqual(list(self.m._want), [("movie", 278)])
        client = Client(Reply(200, {"imdb_id": "tt0111161"}))
        await self.m._resolve_next(client)
        self.assertTrue(client.urls[0].endswith("/movie/278/external_ids"))
        self.assertEqual(self.m._want, {})
        self.assertEqual(self.m.apply(items)[0], {"kind": "movie", "id": 278, "rating": 9.3, "votes": 2900000, "imdb": True})
        self.assertEqual(items[0]["rating"], 8.7)                     # вхід не міняємо
        self.assertEqual(self.m.lookup([("series", 278)]), {})        # той самий номер у серіалів — інше

    async def test_no_code_and_errors_do_not_loop(self):
        self.m.lookup([("series", 5)])
        client = Client(Reply(200, {"imdb_id": None}))
        await self.m._resolve_next(client)
        self.m.lookup([("series", 5)])
        self.assertEqual(self.m._want, {})                            # «коду нема» памʼятаємо
        for n, reply in enumerate((Reply(429), self.m.httpx.ConnectError("x")), 10):
            self.m.lookup([("movie", n)])
            await self.m._resolve_next(Client(reply))
            self.m.lookup([("movie", n)])
            self.assertEqual(self.m._want, {})
            self.assertFalse(self.db.q("SELECT 1 FROM kino_imdb_ids WHERE tmdb_id=?", (n,)))

    async def test_film_page_prefers_imdb(self):
        self.m.build(self.archive(), self.m.db_path())
        sys.modules["web"].esc = str
        sys.modules["kinorecs"] = types.ModuleType("kinorecs")
        sys.modules.pop("kinotmdb", None)
        import kinotmdb
        info = {"kind": "movie", "id": 278, "imdb": "tt0111161", "rating": 8.7, "votes": 100}
        with mock.patch.dict(os.environ, {"OMDB_API_KEY": ""}):
            got = await kinotmdb.with_imdb_rating(info)
            other = await kinotmdb.with_imdb_rating({**info, "id": 1, "imdb": "tt7777777"})
        html = kinotmdb.facts(got)
        self.assertIn(">IMDb 9,3</span>", html)
        self.assertNotIn("8,7", html)
        self.assertIn("TMDB 8,7", kinotmdb.facts(other))                 # нема в наборі — стара оцінка
        self.assertEqual(self.m.lookup([("movie", 278)])[("movie", 278)][0], 9.3)   # код запамʼятали для карток

    async def test_background_tasks_start_once_and_can_be_disabled(self):
        with mock.patch.dict(os.environ, {"KINO_IMDB": "0"}):
            await self.m._startup()
        self.assertEqual(self.m._tasks, [])
        with mock.patch.dict(os.environ, {"KINO_IMDB": "1"}):
            await self.m._startup()
            first = list(self.m._tasks)
            await self.m._startup()
        self.assertEqual(self.m._tasks, first)
        await self.m._shutdown()
        self.assertTrue(all(t.done() for t in first))


if __name__ == "__main__":
    unittest.main()
