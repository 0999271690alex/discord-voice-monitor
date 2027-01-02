"""Історія перевірки прив'язана до конкретного запису й джерела."""
import sqlite3
import time
import unittest
import ast
from pathlib import Path

import kino_auto_state


class DB:
    def __init__(self):
        self.c = sqlite3.connect(":memory:", isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")

    def meta(self, key):
        rows = self.q("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key, value):
        self.x("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, str(value)))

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

    def test_refusal_is_cleared_by_success_and_toggle(self):
        db = DB()
        self.addCleanup(db.c.close)
        src = "https://toloka.to/t1"
        status = lambda: (kino_auto_state.read(db, 1, src) or {}).get("status")
        self.assertTrue(kino_auto_state.is_refusal("Толока: Толока не віддала .torrent (ліміт завантажень чи рейтинг?)"))
        self.assertTrue(kino_auto_state.is_refusal("HTTP Error 429: Too Many Requests"))
        self.assertFalse(kino_auto_state.is_refusal("<urlopen error [Errno -3] Temporary failure in name resolution>"))
        kino_auto_state.fail(db, 1, src, "refused")
        self.assertEqual(status(), "refused")
        kino_auto_state.write(db, 1, src, "Назва", "unchanged")
        self.assertEqual(status(), "unchanged")
        kino_auto_state.clear_refused(db, [1])
        self.assertEqual(status(), "unchanged")                          # успішний результат перемикання не стирає
        kino_auto_state.fail(db, 1, src, "refused")
        kino_auto_state.clear_refused(db, [1])
        self.assertIsNone(status())

    def test_title_covered(self):
        cov = kino_auto_state.title_covered
        s1 = {(1, 1), (1, 2)}
        self.assertTrue(cov("Гаррі Поттер (Сезон 1; Серії 1-2) / Harry Potter (Season 1; Episodes 1-2) (2026) 2160p H.265", s1))
        self.assertFalse(cov("Гаррі Поттер (Сезон 1; Серії 1-3) / Harry Potter (Season 1; Episodes 1-3)", s1))
        self.assertTrue(cov("Назва (Сезон 1, Серія 2)", s1))
        s3 = {(3, e) for e in range(1, 12)}
        self.assertTrue(cov("Монолог травниці (Сезон 3, серії 11 з 12) / Kusuriya (Season 3)", s3))
        self.assertFalse(cov("Монолог травниці (Сезон 3, серії 12 з 12)", s3))
        self.assertFalse(cov("Назва (Сезон 2, Серії 1-2)", s1))                 # інший сезон
        self.assertFalse(cov("Назва (Сезони 1-2, Серії 1-2)", s1))              # кілька сезонів
        self.assertFalse(cov("Назва (Season 1-2, Episodes 1-2)", s1))
        self.assertFalse(cov("Назва (Сезон 1, Серії 1-2, 5)", s1))              # незрозумілий перелік
        for bad in ("Серії 1—8", "Серії 1..8", "Серії 1 та 3", "Серії 1-2; 3-4", "Серії 1-2 / 3-4"):
            self.assertFalse(cov(f"Назва (Сезон 1, {bad})", s1), bad)
        self.assertFalse(cov("Назва (Сезон 1—2, Серії 1-2)", s1))
        self.assertFalse(cov("Назва (Серії 1-2)", s1))                          # сезон не вказаний
        self.assertFalse(cov("Назва (Сезон 1)", s1))                            # серії не вказані
        self.assertFalse(cov("Назва (Сезон 1, Серії 1-4)", {(1, 13), (1, 14), (1, 15), (1, 16)}))  # наскрізна нумерація

    def test_request_and_try_marks(self):
        db = DB()
        self.assertFalse(kino_auto_state.request_pending(db, "g"))
        db.set_meta(kino_auto_state.REQUEST_PREFIX + "g", int(time.time()))
        self.assertTrue(kino_auto_state.request_pending(db, "g"))
        db.set_meta(kino_auto_state.REQUEST_PREFIX + "g", int(time.time()) - kino_auto_state.REQUEST_STALE_S - 1)
        self.assertFalse(kino_auto_state.request_pending(db, "g"))      # старий запит — загублений
        self.assertIsNone(kino_auto_state.last_try(db, "g"))
        kino_auto_state.mark_try(db, "g", "error")
        self.assertEqual(kino_auto_state.last_try(db, "g")["outcome"], "error")
        db.set_meta(kino_auto_state.TRY_PREFIX + "g", "не json")
        self.assertIsNone(kino_auto_state.last_try(db, "g"))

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
