"""Перевірка статистики Rust на тимчасовій БД без запитів до Steam."""
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ruststats
import steam


def report(n, **overrides):
    fields = dict.fromkeys((*ruststats.SOURCE.values(), *ruststats.ANIMALS), n)
    fields.update(overrides)
    return {"playerstats": {"stats": [{"name": k, "value": v} for k, v in fields.items()]}}


class RustStats(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.c.close)
        self.c.row_factory = sqlite3.Row
        steam.migrate(self.c)
        self.c.executescript(ruststats.SCHEMA * 2)
        self.link("a")

    def link(self, sid, uid=2, gid=1, ts=1, owns=True):
        self.c.execute("INSERT INTO steam_links(guild_id,user_id,steam_id,ts) VALUES(?,?,?,?)", (gid,uid,sid,ts))
        if owns:
            self.c.execute("INSERT INTO steam_library(guild_id,user_id,steam_id,appid) VALUES(?,?,?,252490)",
                           (gid,uid,sid))

    async def poll(self, now, *responses):
        with patch("steam._get", side_effect=responses) as get:
            await ruststats.sync(self.c, None, now)
            return [call.kwargs["steamid"] for call in get.await_args_list]

    def row(self, since=0, now=4000):
        return ruststats.rows(self.c, 1, since, now)[0]

    async def test_accounts_and_history(self):
        self.link("a", gid=2)
        self.link("b", uid=3, owns=False)
        self.link("c", uid=4, owns=False)
        self.c.execute("INSERT INTO games(guild_id,user_id,appid,start,end) VALUES(1,3,252490,5,9)")
        self.assertEqual(await self.poll(100, report(5), report(3)), ["a", "b"])
        self.assertEqual(len(ruststats.rows(self.c, 1, 0, 100)), 2)
        self.assertEqual(len(ruststats.rows(self.c, 2, 0, 100)), 1)
        self.assertFalse(ruststats.rows(self.c, 3, 0, 100))

    async def test_career_and_late_baseline(self):
        await self.poll(2000, report(7, headshots=0, headshot=9, harvested_wood=150, **{"harvest.wood": 4}))
        career = self.row()["values"]
        self.assertEqual((career["headshots"], career["wood"], career["animals"]), (9, 150, 28))
        self.assertIsNone(self.row(1)["values"]["kills"])
        await self.poll(3800, report(10, harvested_wood=200))
        period = self.row(1)
        self.assertEqual((period["start"], period["updated"]), (2000, 3800))
        self.assertTrue(period["partial"])
        self.assertEqual(period["values"]["kills"], 3)
        self.assertEqual(period["values"]["wood"], 50)
        self.assertEqual(period["values"]["animals"], 12)
        self.assertIsNone(self.row(2100)["values"]["wood"])

    async def test_reset_and_missing(self):
        await self.poll(100, report(11))
        await self.poll(200, report(5))
        self.assertIsNone(self.row(1)["values"]["kills"])
        await self.poll(300, report(17, kill_boar=None, bullet_fired=-1))
        values = self.row(1)["values"]
        self.assertEqual(values["kills"], 12)
        self.assertIsNone(values["animals"])
        self.assertIsNone(values["shots"])

    async def test_failure_and_recovery(self):
        await self.poll(100, report(10))
        await self.poll(200, httpx.ConnectTimeout("offline"))
        await self.poll(300, {"playerstats": {"stats": []}})
        self.assertTrue(self.row()["stale"])
        self.assertEqual(self.row()["values"]["kills"], 10)
        await self.poll(400, report(10))
        self.assertFalse(self.row()["stale"])
        self.assertEqual(self.row(1)["values"]["kills"], 0)
        self.assertTrue(self.row(now=6000)["stale"])
        await self.poll(33*86400, report(100))
        self.assertEqual(self.c.execute("SELECT count(*) FROM rust_snap").fetchone()[0], 1)

    async def test_multiple_accounts_and_relink(self):
        self.link("b")
        await self.poll(100, report(4), report(1))
        await self.poll(120, report(7), report(5))
        self.assertEqual(self.row()["values"]["kills"], 12)
        self.assertEqual(self.row(1)["values"]["kills"], 7)
        steam.unlink(self.c, (1,2,"b"), 200)
        self.assertEqual(self.row()["values"]["kills"], 7)
        steam.unlink(self.c, (1,2,"a"), 201)
        self.assertFalse(ruststats.rows(self.c, 1, 0, 500))
        self.link("a", ts=300)
        self.assertIsNone(self.row()["updated"])
        await self.poll(350, report(30))
        self.assertIsNone(self.row(1)["values"]["kills"])

    async def test_inflight_unlink(self):
        async def unlink(*args, **kwargs):
            steam.unlink(self.c, (1,2,"a"), 105)
            return report(11)
        with patch("steam._get", side_effect=unlink):
            await ruststats.sync(self.c, None, 100)
        self.assertFalse(self.c.execute("SELECT * FROM rust_snap").fetchall())
