"""Перевіряємо огляд лише на штучних даних у пам’яті."""
import sqlite3
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import livefeed


class LiveFeed(unittest.TestCase):
    def setUp(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.addCleanup(self.c.close)
        self.c.executescript("""
            CREATE TABLE sessions(guild_id,user_id,channel_id,start,end);
            CREATE TABLE events(id INTEGER PRIMARY KEY,guild_id,user_id,channel_id,ts,kind);
            CREATE TABLE games(id INTEGER PRIMARY KEY,guild_id,user_id,appid,name,start,end);
            CREATE TABLE steam_live(guild_id,user_id,game_id,seen);
            CREATE TABLE achievements(guild_id,user_id,key,ts,fake);
            CREATE TABLE records(guild_id,user_id,key,ts,value);
        """)
        self.core = SimpleNamespace(
            TZ=timezone(timedelta(hours=2)),
            ACH_BY_KEY={k: SimpleNamespace(name=k, secret=k=="secret", kino=k=="kino")
                        for k in ("first", "secret", "kino")},
            RECORD_INFO={"best": ("Рекорд", str, 10)}
        )

    def read(self, now=500):
        self.c.execute("PRAGMA query_only=ON")
        with patch.dict(sys.modules, bot=self.core):
            return livefeed.snapshot(self.c, 1, now)

    def test_feed(self):
        self.c.executescript("""
            INSERT INTO sessions VALUES (1,2,3,80,NULL),(2,4,5,90,NULL),(1,9,3,100,NULL);
            INSERT INTO events VALUES (1,1,2,3,80,'join'),(2,1,2,3,95,'kick'),(3,2,4,5,90,'join');
            INSERT INTO games VALUES (1,1,2,50,'Rust',110,NULL),(2,1,9,55,'Old',105,NULL),
                                     (3,2,4,53,'Other',130,NULL);
            INSERT INTO steam_live VALUES (1,2,1,490),(1,9,2,230);
            INSERT INTO achievements VALUES (1,2,'first',120,0),(1,3,'first',121,1),(1,4,'secret',122,0),
                (1,5,'kino',123,0),(1,6,'unknown',124,0),(2,7,'first',125,0);
            INSERT INTO records VALUES (1,2,'best',130,12),(2,4,'best',140,15),(1,NULL,'team',160,20);
        """)
        data = self.read()
        self.assertEqual([e["detail"] for e in data["events"]], ["Рекорд · 12", "first", "Rust", "Old", ""])
        self.assertEqual(data["online"], [dict(uid=2,channel_id=3,start=80,game="Rust"),
                                          dict(uid=9,channel_id=3,start=100,game="")])
        self.assertIsNone(data["memory"])

    def test_prior_day_clips_overlap_and_counts_distinct_people(self):
        lo = int(datetime(2024, 12, 31, tzinfo=self.core.TZ).timestamp())
        self.c.executemany("INSERT INTO sessions VALUES (?,?,?,?,?)", [
            (1,1,3,lo-60,lo+100), (1,2,3,lo-55,lo+70), (1,3,3,lo+10,lo+60),
            (1,1,3,lo+5,lo+90), (1,4,3,lo+100,lo+120), (1,6,4,lo,lo+200),
            (2,7,4,lo,lo+200), (1,8,3,lo+86390,lo+86500), (1,9,3,lo+86380,lo+86500)
        ])
        now = int(datetime(2025, 12, 31, 0, 10, tzinfo=self.core.TZ).timestamp())
        self.assertEqual(self.read(now)["memory"], dict(date=date(2024,12,31), channel_id=3,
                                                       users=[1,2,3,8,9], seconds=80, peak=3))

    def test_leap_day_and_limit(self):
        now = int(datetime(2024, 2, 29, tzinfo=self.core.TZ).timestamp())
        self.c.executemany("INSERT INTO events VALUES (?,1,1,2,?,'join')", [(i,i) for i in range(16)])
        data = self.read(now)
        self.assertIsNone(data["memory"])
        self.assertEqual([e["ts"] for e in data["events"]], list(range(15,5,-1)))
