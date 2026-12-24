"""Зведення PUBG без зовнішніх запитів."""
import datetime as dt
import json
import sqlite3
import unittest

import pubg
import pubgview as v


def fixture():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(pubg.SCHEMA)
    for acc, name, guild in (("a", "Гравець <Bob>", 1), ("b", "Товариш", 1), ("c", "Суперник", 1),
                             ("d", "Приватне", 2)):
        db.execute("INSERT INTO pubg_links VALUES (?,?,?,?,0,1)", (guild, ord(acc), acc, name))
        db.execute("INSERT INTO pubg_health VALUES (?,20000,20000,'ok',0)", (acc,))
        for i in range(14):
            db.execute("INSERT INTO pubg_matches VALUES(?,?,?,'squad-fpp','Baltic_Main',?,29,3,?,400,'[]')",
                       (str(i), acc, 3000 + i*800, 1 if acc != "c" else 4, 321+i))
            if i == 0:
                continue
            names = ["Гравець <Bob>", "Товариш", "Напарник <невідомий>"] if acc in "ab" else [name]
            db.execute("INSERT INTO pubg_details VALUES (?,?,?,?,600,?,2,?)",
                       (str(i), acc, "r1" if acc in "ab" else "r2", 1 if acc in "ab" else 4,
                        json.dumps([{"name": n, "kills": 3, "damage": 300} for n in names]),
                        json.dumps({"M416": 52, "AKM": 13})))
    return db


class MatchViewTests(unittest.TestCase):
    def setUp(self):
        self.db = fixture()
        self.addCleanup(self.db.close)
        self.q = lambda sql, args: self.db.execute(sql, args).fetchall()

    def test_unique_match_and_distinct_teams(self):
        games, issues = v._read(self.q, 1, 0, 20000)
        self.assertEqual((len(games), issues, v._wins(games)), (14, 0, 14))
        players, maps, squads, pairs = v._rollup(games)
        self.assertEqual(set(players), set("abc"))
        self.assertEqual(len(maps["Erangel"]), 14)
        self.assertEqual(len(squads), 1)
        self.assertEqual(list(pairs.values()), [[1]*13])
        self.assertEqual(len(v._teams(games[0])), 2)
        self.assertFalse(v._teams(games[-1]))
        self.assertEqual(len(v._evenings(games)), 1)

    def test_page_and_markup(self):
        games, issues = v._read(self.q, 1, 0, 20000)
        html = v._view(games, issues, ord("a"), dt.timezone.utc, 30, 1)
        self.assertNotIn("Приватне", html)
        self.assertNotIn("<Bob>", html)
        self.assertIn("Напарник &lt;невідомий&gt;", html)
        self.assertIn("Наших 2 з 3", html)
        self.assertIn("M416", html)
        self.assertIn("26 (13/14", html)
        self.assertIn("334 шкоди", html)
        self.assertIn("?p=30&amp;mp=2", html)
        self.assertNotIn("Склад не підтверджено", html)
        self.assertIn("Склад не підтверджено", v._view(games, issues, 0, dt.timezone.utc, 30, 9))

    def test_missing_health_and_telemetry(self):
        self.db.execute("DELETE FROM pubg_details")
        self.db.execute("UPDATE pubg_health SET status='partial' WHERE account_id='a'")
        games, issues = v._read(self.q, 1, 10000, 20000)
        self.assertEqual(issues, 1)
        self.assertNotIn("M416", v._view(games, issues, 0, dt.timezone.utc, 30, 1))
        self.assertEqual(v._read(self.q, 1, 30000, 40000), ([], 3))
