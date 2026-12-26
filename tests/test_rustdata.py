"""Облік серверів Rust на окремій SQLite у пам’яті."""
import asyncio
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rustdata
import steam


A, B = "8.8.8.8:28015", "1.1.1.1:28015"


class RustSessions(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.c.close)
        self.c.row_factory = sqlite3.Row
        steam.migrate(self.c)
        steam.migrate(self.c)
        self.c.execute("CREATE TABLE steam_ach(steam_id TEXT,appid INT,forever INT)")
        self.c.execute("INSERT INTO steam_links(guild_id,user_id,steam_id,ts) VALUES(1,2,'abc',10)")

    def tick(self, ts, server, app=252490):
        info = {"abc": dict(game="Rust", appid=app, persona="A", avatar="", public=True, gameserverip=server)}
        steam.sync_games(self.c, [(1,2,"abc",0,10)], info, ts, 0, 1800)

    def test_summary(self):
        players = [dict(steamid="abc", gameid="252490", gameserverip=A)]
        with patch.object(steam, "_get", AsyncMock(return_value={"response":{"players": players}})):
            self.assertEqual(asyncio.run(steam.summaries(["abc"], None))["abc"]["gameserverip"], A)

    def test_public_only(self):
        for raw in ("", None, 1, "192.168.1.20:80", "127.0.0.1:28015", "localhost:80",
                    "[::1]:80", "8.8.8.8:0", "8.8.8.8:65536", "224.1.1.1:1"):
            self.assertEqual(rustdata.endpoint(raw), "")
        self.tick(100, "10.0.0.1:22")
        self.assertEqual(self.c.execute("SELECT count(*) FROM rust_servers").fetchone()[0], 0)

    def test_switch_missing_and_close(self):
        self.tick(100, A)
        self.tick(190, A)
        self.tick(280, None)
        self.assertTrue(rustdata.rows(self.c, 1, 0, 280)[-1]["live"])
        self.tick(370, B)
        self.tick(460, A)
        self.assertFalse(rustdata.assign(self.c, 1, 2, 1, "new"))
        self.tick(550, B, 730)
        rows = rustdata.rows(self.c, 1, 140, 600)
        self.assertEqual([(r["server"],r["start"],r["end"]) for r in rows],
                         [(A,140,280),("",280,370),(B,370,460),(A,460,550)])
        self.assertFalse(any(r["live"] or r["assignable"] for r in rows))
        self.assertFalse(rustdata.assign(self.c, 1, 2, 1, "new"))
        self.assertEqual(rustdata.rows(self.c, 2, 140, 600), [])

    def test_gap_and_unlink(self):
        self.tick(100, A)
        self.assertTrue(rustdata.rows(self.c, 1, 0, 100)[0]["live"])
        self.assertFalse(rustdata.rows(self.c, 1, 0, 300)[0]["live"])
        self.tick(500, A)
        steam.unlink(self.c, (1,2,"abc"), 550)
        self.assertEqual([(r["server"],r["start"],r["end"]) for r in rustdata.rows(self.c,1,0,600)],
                         [(A,100,280),("",280,500),(A,500,550)])
        self.assertFalse(self.c.execute("SELECT 1 FROM rust_servers WHERE end IS NULL").fetchone())

    def test_manual(self):
        self.tick(100, None)
        self.assertFalse(rustdata.assign(self.c,1,2,1,"Name"))
        self.tick(190,None,730)
        self.tick(280,None,252490)
        for gid,uid,game in [(1,2,2),(1,3,1),(2,2,1),(1,2,3),(1,2,2**64)]:
            self.assertFalse(rustdata.assign(self.c,gid,uid,game,"Name"))
        for name in ("<bad>", "x"*81, "a\nb"):
            self.assertFalse(rustdata.assign(self.c,1,2,1,name))
        self.assertTrue(rustdata.assign(self.c,1,2,1,"  Name  "))
        row, = rustdata.rows(self.c,1,120,220)
        self.assertEqual((row["server"],row["game_start"],row["game_end"]), ("Name",100,190))
        self.assertTrue(row["assignable"] and row["manual"])
        self.assertTrue(rustdata.assign(self.c,1,2,1,""))
        self.assertEqual(rustdata.rows(self.c,1,120,220)[0]["server"], "")
