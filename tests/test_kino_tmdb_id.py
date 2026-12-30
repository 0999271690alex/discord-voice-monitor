"""Номер TMDB не губиться, коли назва на Толоці не така, як у TMDB (без нього серіалу нема в «Аніме»)."""
import asyncio
import json
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

import kino
import kino_engine
import kino_posters

POSTER = "https://image.tmdb.org/t/p/w342/x.jpg"
GRAND = {"id": 79166, "kind": "series", "title": "Неосяжний океан", "original": "ぐらんぶる", "year": 2018,
         "poster": POSTER, "overview": "Опис"}
RELEASE = "Неосяжна блакить (Сезон 2) / Grand Blue (Season 2) (2025) WEBDLRip 1080p H.265 Ukr/Jap | sub Ukr"
SRC = "https://toloka.to/t688700"


class DB:
    def __init__(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.executescript(
            "CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);"
            "CREATE TABLE kino_items(id INTEGER PRIMARY KEY, guild_id INTEGER, title TEXT, year INTEGER, kind TEXT,"
            " tmdb_id INTEGER, poster TEXT, overview TEXT, release TEXT, size INTEGER, added_by INTEGER, ts INTEGER,"
            " state TEXT, hash TEXT, src TEXT, voices TEXT, grp TEXT, seeding INTEGER DEFAULT 0, error TEXT)")

    def q(self, sql, a=()):
        return self.c.execute(sql, a).fetchall()

    def x(self, sql, a=()):
        return self.c.execute(sql, a).lastrowid

    def meta(self, k):
        r = self.q("SELECT value FROM meta WHERE key=?", (k,))
        return r[0][0] if r else None

    def set_meta(self, k, v):
        self.x("INSERT OR REPLACE INTO meta VALUES(?,?)", (k, v))


class TmdbIdTests(unittest.TestCase):
    def setUp(self):
        self.db = DB()
        self.worker = AsyncMock(return_value={"voices": [], "card": {"imdb": "tt8086718"}})
        self.by_imdb = AsyncMock(return_value=GRAND)
        for p in (patch.object(kino, "TMDB_TOKEN", "t"),
                  patch.object(kino, "tmdb_search", AsyncMock(return_value=[])),       # за назвою Толоки TMDB не знаходить
                  patch.object(kino, "tmdb_by_imdb", self.by_imdb),
                  patch.object(kino, "worker", self.worker),
                  patch.object(kino_engine, "make_room", AsyncMock()),
                  patch.object(kino_engine, "_retag_existing", AsyncMock(return_value=False)),
                  patch.object(kino_engine, "qbit", lambda: AsyncMock())):
            p.start()
            self.addCleanup(p.stop)

    def add(self, release=RELEASE, src=SRC):
        self.n = getattr(self, "n", 0) + 1
        magnet = f"magnet:?xt=urn:btih:{self.n:040x}"
        iid = asyncio.run(kino_engine._add(self.db, 1, 2, {"torrent": None, "magnet": magnet, "release": release, "src": src}))
        return self.db.q("SELECT * FROM kino_items WHERE id=?", (iid,))[0]

    def test_add_takes_id_from_toloka_page(self):
        it = self.add()
        self.assertEqual((it["tmdb_id"], it["kind"], it["poster"]), (79166, "series", POSTER))
        self.assertEqual((it["title"], it["year"]), ("Неосяжна блакить", 2025))      # та сама картка, що й інші сезони

    def test_add_survives_broken_lookup(self):
        with patch.object(kino_engine, "seed_meta", AsyncMock(side_effect=RuntimeError("x"))):
            it = self.add()
        self.assertIsNone(it["tmdb_id"])
        self.assertEqual(it["state"], "meta")

    def test_add_without_page_or_with_other_kind(self):
        self.assertIsNone(self.add(src=None)["tmdb_id"])
        self.worker.assert_not_awaited()
        self.by_imdb.return_value = {**GRAND, "kind": "movie"}
        self.assertIsNone(self.add()["tmdb_id"])

    def backfill(self, kind="series", tmdb_id=None):
        self.db.set_meta("autoseed_tmdb3:688700", json.dumps({"tmdb": GRAND, "toloka": {}}))
        iid = self.db.x("INSERT INTO kino_items(title, kind, src, state, tmdb_id) VALUES('Неосяжна блакить',?,?,'ready',?)",
                        (kind, SRC, tmdb_id))
        self.assertEqual(asyncio.run(kino_posters.backfill(self.db)), 1)
        return tuple(self.db.q("SELECT tmdb_id, poster FROM kino_items WHERE id=?", (iid,))[0])

    def test_backfill_keeps_id_with_poster(self):
        self.assertEqual(self.backfill(), (79166, POSTER))

    def test_backfill_does_not_replace_or_mix_kinds(self):
        self.assertEqual(self.backfill(tmdb_id=5), (5, POSTER))
        self.assertEqual(self.backfill(kind="movie"), (None, POSTER))


if __name__ == "__main__":
    unittest.main()
