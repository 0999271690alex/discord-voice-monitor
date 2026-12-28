"""Роздачі в «Продовжити»: лише недодивлені свої, з приміткою, без дублів із залом.   python tests/test_seed_continue.py"""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ.setdefault("SESSION_SECRET", "x" * 32)

import kinonew  # noqa: E402

H = "a1b2c3" + "0" * 34


class SeedContinue(unittest.TestCase):
    def cards(self, watch, hidden=None, iid=None, hall_watched=False):
        it = {"title": "Фільм <1>", "year": 2026, "poster": None, "id": 1}
        with mock.patch.dict(kinonew.K._seed_cache, {"list": [{"hash": H, "iid": iid}]}), \
                mock.patch.object(kinonew.K, "seed_watch", lambda h: watch), \
                mock.patch.object(kinonew.K, "seed_item", lambda x: (it, "")), \
                mock.patch.object(kinonew.K, "poster_html", lambda *a: ""), \
                mock.patch.object(kinonew, "_hide_form", lambda i, t: f"[hide {i}]"), \
                mock.patch.object(kinonew.core.db, "q", lambda *a: [1] if hall_watched else []):
            return kinonew._seed_continue(7, hidden or {})

    w = {7: {"n": 0, "pos": 600, "dur": 6000, "ts": 100}}

    def test_card(self):
        (ts, html), = self.cards(self.w)
        self.assertEqual(ts, 100)
        for part in ("🌱 Роздача", "продовжити з", f'data-h="{H}"', "Фільм &lt;1&gt;",
                     f"[hide {kinonew._seed_hide_id(H)}]"):
            self.assertIn(part, html)

    def test_skipped(self):
        self.assertEqual(self.cards({}), [])                                    # чужий чи не дивився
        self.assertEqual(self.cards({7: dict(self.w[7], pos=30)}), [])          # ледь почав
        self.assertEqual(self.cards({7: dict(self.w[7], pos=5900)}), [])        # додивився
        self.assertEqual(self.cards(self.w, {kinonew._seed_hide_id(H): 100}), [])
        self.assertEqual(self.cards(self.w, iid=5, hall_watched=True), [])

    def test_new_watch_returns_hidden(self):
        self.assertEqual(len(self.cards(self.w, {kinonew._seed_hide_id(H): 99})), 1)


if __name__ == "__main__":
    unittest.main()
