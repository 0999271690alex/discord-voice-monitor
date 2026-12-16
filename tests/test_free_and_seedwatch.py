"""free_send (bot.py): пачки по 10 і позначка лише після успішної відправки; watching_recently (srvmon.py): роздачі."""
import ast
import asyncio
import json
import pathlib
import sqlite3
import sys
import time
import unittest
from unittest.mock import MagicMock

import discord

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import srvmon


def load_bot_funcs(names, extra):
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))
    body = [n for n in tree.body if getattr(n, "name", None) in names
            or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") in names for t in n.targets))]
    ns = {"discord": discord, "log": MagicMock(), **extra}
    exec(compile(ast.Module(body=body, type_ignores=[]), "bot.py", "exec"), ns)
    return ns


class Chan:
    def __init__(self, fail_on=()):
        self.sent, self.fail_on, self.n = [], set(fail_on), 0

    async def send(self, embed=None, **kw):
        self.n += 1
        if self.n in self.fail_on:
            raise discord.HTTPException(MagicMock(status=500, reason="x"), "boom")
        self.sent.append(embed)


def games(n):
    return [{"id": f"g{i}", "now": True, "end": 0, "start": 0, "store": "S", "title": f"T{i}", "url": "u"} for i in range(n)]


class FreeSend(unittest.TestCase):
    def setUp(self):
        self.ns = load_bot_funcs({"FREE_PER_MSG", "FREE_MSGS_MAX", "free_embed", "free_send"}, {})

    def run_send(self, ch, n):
        posted = {}
        done = asyncio.run(self.ns["free_send"](ch, games(n), posted, 100))
        return done, posted

    def test_over_ten_split(self):
        ch = Chan()
        done, posted = self.run_send(ch, 23)
        self.assertEqual((done, len(posted), len(ch.sent)), (23, 23, 3))
        self.assertEqual([len(e.fields) for e in ch.sent], [10, 10, 3])

    def test_failed_send_not_marked(self):
        ch = Chan(fail_on={1})
        done, posted = self.run_send(ch, 5)
        self.assertEqual((done, posted), (0, {}))

    def test_partial_failure_keeps_sent_only(self):
        ch = Chan(fail_on={2})
        done, posted = self.run_send(ch, 15)
        self.assertEqual(sorted(posted), sorted(f"g{i}" for i in range(10)))


class FakeDB:
    def __init__(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.execute("CREATE TABLE kino_watch(ts INTEGER)")
        self.c.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")

    def q(self, sql, p=()):
        return self.c.execute(sql, p).fetchall()


class Watching(unittest.TestCase):
    def test_cases(self):
        db, now = FakeDB(), int(time.time())
        self.assertFalse(srvmon.watching_recently(db))
        db.c.execute("INSERT INTO meta VALUES('seedwatch:a', ?)", (json.dumps({"1": {"ts": now - 3000}}),))
        db.c.execute("INSERT INTO meta VALUES('seedwatch:bad', 'not json')")
        self.assertFalse(srvmon.watching_recently(db))
        db.c.execute("INSERT INTO meta VALUES('seedwatch:b', ?)", (json.dumps({"2": {"ts": now - 30}}),))
        self.assertTrue(srvmon.watching_recently(db))
        db2 = FakeDB()
        db2.c.execute("INSERT INTO kino_watch VALUES(?)", (now - 10,))
        self.assertTrue(srvmon.watching_recently(db2))

    def test_db_error_means_watching(self):
        db = FakeDB()
        db.c.execute("DROP TABLE kino_watch")
        self.assertTrue(srvmon.watching_recently(db))


if __name__ == "__main__":
    unittest.main()
