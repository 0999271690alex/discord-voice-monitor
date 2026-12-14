"""Історія перевірки прив'язана до конкретного запису й джерела."""
import sqlite3
import unittest
import ast
from pathlib import Path

import kino_auto_state


class DB:
    def __init__(self):
        self.c = sqlite3.connect(":memory:", isolation_level=None)
        self.c.row_factory = sqlite3.Row

    def x(self, sql, args=()):
        return self.c.execute(sql, args)

    def q(self, sql, args=()):
        return self.c.execute(sql, args).fetchall()


class CheckStateTests(unittest.TestCase):
    def test_latest_check_and_changed_source(self):
        db = DB()
        self.assertIsNone(kino_auto_state.read(db, 1, "https://toloka.to/t1"))
        kino_auto_state.write(db, 1, "https://toloka.to/t1", "Назва", "found", ["S01E03", "S01E02"])
        state = kino_auto_state.read(db, 1, "https://toloka.to/t1")
        self.assertEqual(state["episodes"], ["S01E02", "S01E03"])
        self.assertEqual(state["status"], "found")
        self.assertGreater(state["checked_at"], 0)
        self.assertIsNone(kino_auto_state.read(db, 1, "https://toloka.to/t2"))
        kino_auto_state.write(db, 1, "https://toloka.to/t2", "Інший реліз", "unchanged")
        self.assertIsNone(kino_auto_state.read(db, 1, "https://toloka.to/t2")["episodes"])
        self.assertIsNone(kino_auto_state.read(db, 1, "https://toloka.to/t1"))
        old = kino_auto_state.read(db, 1, "https://toloka.to/t2")
        kino_auto_state.fail(db, 1, "https://toloka.to/t2")
        state = kino_auto_state.read(db, 1, "https://toloka.to/t2")
        self.assertEqual((state["status"], state["checked_at"], state["release_title"]),
                         ("error", old["checked_at"], old["release_title"]))
        kino_auto_state.fail(db, 2, "https://toloka.to/t3")
        self.assertEqual(kino_auto_state.read(db, 2, "https://toloka.to/t3")["checked_at"], 0)

    def test_abandoned_download_retains_torrent(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8"))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "kino_abandon")
        calls = []
        ns = {"kino_item": lambda iid: {"hash": "abc"},
              "kino_set": lambda iid, **kw: calls.append((iid, kw))}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "bot.py", "exec"), ns)
        ns["kino_abandon"](7, "помилка")
        self.assertEqual(calls, [(7, {"state": "error", "error": "помилка", "auto_new": 0, "seeding": 1})])


if __name__ == "__main__":
    unittest.main()
