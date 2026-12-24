"""Регресії двох процесів Steam. База лише в пам’яті."""
import sqlite3
import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import steam


class SteamTracking(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.c.close)
        steam.migrate(self.c)
        self.c.execute("CREATE TABLE steam_ach(steam_id TEXT,appid INT,forever INT)")
        self.info = {}
        self.lib = [dict(appid=730, name="CS", forever=100, two_weeks=20)]
        for sid in ("a", "b"):
            self.c.execute("INSERT INTO steam_links(guild_id,user_id,steam_id,ts) VALUES(1,2,?,10)", (sid,))
            self.info[sid] = dict(persona=sid, avatar="", public=True, appid=730, game="CS")
            steam.save_library(self.c, (1,2,sid), 10, 90, self.lib)
        self.links = self.all("SELECT guild_id,user_id,steam_id,library_ts,ts FROM steam_links")
        self.tick(100, self.info)

    def all(self, query):
        return self.c.execute(query).fetchall()

    def tick(self, now, info):
        steam.sync_games(self.c, self.links, info, now, 90, 1800)

    def test_unlink_with_inflight_results(self):
        steam.unlink(self.c, (1,2,"a"), 150)
        steam.save_library(self.c, (1,2,"a"), 10, 160, self.lib)
        self.tick(190, self.info)
        self.assertEqual(self.all("SELECT steam_id FROM steam_library"), [("b",)])
        self.assertEqual(self.all("SELECT steam_id FROM steam_live"), [("b",)])
        self.assertEqual(self.all("SELECT end FROM games ORDER BY id"), [(150,), (None,)])
        steam.unlink(self.c, (1,2,"b"), 200)
        self.assertEqual(self.all("SELECT * FROM games WHERE end IS NULL"), [])

    def test_hidden_library(self):
        steam.save_library(self.c, (1,2,"a"), 10, 120, None)
        self.assertEqual(self.all("SELECT steam_id FROM steam_library"), [("b",)])

    def test_missing_profile_and_timeout(self):
        self.tick(190, {"b":self.info["b"]})
        self.tick(280, {})
        self.tick(370, {})
        self.assertEqual(self.all("SELECT end FROM games ORDER BY id"), [(100,), (None,)])
        self.tick(460, self.info)
        self.assertEqual(self.all("SELECT count(*) FROM games WHERE end IS NULL"), [(2,)])

    def test_switch_and_restart(self):
        self.tick(190, {"a":dict(self.info["a"], appid=252490)})
        self.tick(280, {"a":dict(self.info["a"], appid=252490)})
        self.tick(3000, self.info)
        self.assertEqual(self.all("SELECT appid,end FROM games ORDER BY id"),
                         [(730,190),(730,100),(252490,280),(730,None),(730,None)])
