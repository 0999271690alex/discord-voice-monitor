"""Ліміт розміру для свого .torrent / magnet (/кіно додати): розмір відомий лише зі списку файлів.
Тимчасова база; qBittorrent, воркер і Discord підмінені."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
with patch.dict(os.environ, {"DB_PATH": os.path.join(_TMP.name, "t.db")}):
    import bot
    import kino
    import kino_engine

GB = 2**30


class FakeQbit:
    def __init__(self, files):
        self.list = [{"index": i, "name": n, "size": int(s * GB)} for i, (n, s) in enumerate(files)]
        self.resumed, self.deleted = [], []

    async def add(self, **kw):
        pass

    async def by_tag(self, tag):
        return {"hash": "h1", "save_path": f"/downloads/{tag}", "added_on": 0}

    async def metadata_ready(self, h):
        return True

    async def files(self, h):
        return self.list

    async def set_prio(self, h, ids, prio):
        pass

    async def resume(self, h):
        self.resumed.append(h)

    async def delete(self, h, files=False):
        self.deleted.append((h, files))

    async def all(self):
        return []


class LimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for table in ("kino_items", "meta"):
            bot.db.x(f"DELETE FROM {table}")

    def use(self, files):
        q = FakeQbit(files)

        async def worker(method, path, client, **kw):
            return {"downloads": 0, "library": 0} if path == "/disk" else {}

        for target, name, value in ((bot, "kino_qbit", q), (kino_engine, "qbit", lambda: q), (kino, "worker", worker),
                                    (kino, "LIMIT_GB", 400.0), (bot, "KINO_MAX_GB", 250.0),
                                    (bot, "kino_post", AsyncMock()), (kino_engine, "find_tmdb", AsyncMock(return_value=None))):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        return q

    def inter(self):
        return SimpleNamespace(guild=SimpleNamespace(id=5), user=SimpleNamespace(id=7), data={},
                               followup=SimpleNamespace(send=AsyncMock()),
                               response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()))

    async def add_own(self, inter, size=0):
        await bot.kino_start(inter, title="Фільм", year=2020, kind="movie", tmdb=None, release="Film.2020.1080p",
                             size=size, magnet="magnet:?xt=urn:btih:" + "a" * 40)
        return bot.db.q("SELECT * FROM kino_items")[0]

    def said(self, inter):
        return " ".join(str(c.args[0]) for c in inter.followup.send.await_args_list)

    async def test_own_torrent_over_limit_is_refused_and_removed(self):
        q = self.use([("Film.2020.1080p.mkv", 300)])
        inter = self.inter()
        it = await self.add_own(inter)
        self.assertEqual(q.resumed, [])                          # нічого не почало качатись
        self.assertEqual(q.deleted, [("h1", True)])
        self.assertEqual(it["state"], "error")
        self.assertIn("300,0 ГБ — забагато (максимум 250 ГБ)", self.said(inter))
        self.assertIn("забагато", it["error"])

    async def test_own_torrent_without_room_is_refused(self):
        q = self.use([("Film.2020.mkv", 200)])
        bot.db.x("INSERT INTO kino_items(guild_id, title, state, size, ts) VALUES(5, 'x', 'downloading', ?, 0)", (300 * GB,))
        inter = self.inter()
        await bot.kino_start(inter, title="Фільм", year=None, kind="movie", tmdb=None, release="Film",
                             size=0, torrent=b"d4:infod4:name4:Filmee")
        self.assertEqual(q.resumed, [])
        self.assertEqual(bot.db.q("SELECT state FROM kino_items WHERE title='Фільм'")[0]["state"], "error")
        self.assertIn("не вистачає місця", self.said(inter))

    async def test_own_torrent_within_limit_downloads(self):
        q = self.use([("Film.2020.cd1.mkv", 4), ("Film.2020.cd2.mkv", 3), ("sample.txt", 1)])
        it = await self.add_own(self.inter())
        self.assertEqual(q.resumed, ["h1"])
        self.assertEqual((it["state"], it["size"], q.deleted), ("downloading", 7 * GB, []))

    async def test_own_series_selection_is_limited(self):
        q = self.use([(f"Show.S01E0{i}.mkv", 100) for i in range(1, 4)])
        inter = self.inter()
        it = await self.add_own(inter)
        self.assertEqual(it["state"], "choosing")                # увесь пак 300 ГБ — ще не помилка
        season = inter.followup.send.await_args.kwargs["view"]
        season.picked = {1: None}
        press = self.inter()
        await bot.EpisodePick(season).on_go(press)
        press.response.edit_message.assert_not_awaited()           # вибір лишається на екрані
        self.assertIn("Вибрано 300,0 ГБ — максимум 250 ГБ", press.response.send_message.await_args.args[0])
        self.assertEqual(q.resumed, [])
        season.picked = {1: [1, 2]}
        press = self.inter()
        await bot.EpisodePick(season).on_go(press)
        self.assertEqual(q.resumed, ["h1"])
        self.assertEqual(bot.db.q("SELECT state FROM kino_items")[0]["state"], "downloading")


if __name__ == "__main__":
    unittest.main()
