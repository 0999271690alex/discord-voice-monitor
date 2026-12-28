import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ruststatsview as view


def row(uid, kills, deaths, **extra):
    return dict(user_id=uid, values=dict(kills=kills, deaths=deaths), start=10, updated=20,
                partial=False, stale=False) | extra


def render(rows, metric, lifetime=()):
    web = SimpleNamespace(core=SimpleNamespace(db=SimpleNamespace(c=None)), PERIOD_LABEL={0: "Весь час", 7: "Тиждень"},
                          when=str, who=lambda uid, link: f"player{uid}")
    stats = SimpleNamespace(rows=lambda c, gid, since, now: rows if since else lifetime)
    with patch.dict(sys.modules, web=web, ruststats=stats):
        return view.render(1, 7, 10, 20, SimpleNamespace(query_params=dict(metric=metric)))


class StatsTests(unittest.TestCase):
    def test_rates(self):
        v = view._values(dict(kills=5, deaths=2, shots=80, hits=2))
        self.assertEqual(view._fmt("accuracy", v["accuracy"]), "2,5%")
        self.assertEqual(view._fmt("kd", v["kd"]), "2,50")
        self.assertIsNone(view._values(dict(deaths=0, kills=10))["kd"])
        self.assertIsNone(view._values(dict(shots=2, hits=3))["accuracy"])

    def test_sort_unavailable_and_warnings(self):
        html = render([row(1, 9, 0), row(2, 4, 1, partial=True), row(3, 0, 1, stale=True)], "kd")
        self.assertLess(html.index("player2"), html.index("player3"))
        self.assertLess(html.index("player3"), html.index("player1"))
        self.assertIn("Неповні дані", html)
        self.assertIn("Дані застаріли", html)

    def test_first_snapshot(self):
        html = render([row(1, None, None, start=20)], "<malicious>", [row(1, 50, 25, start=None)])
        self.assertIn("Весь час", html)
        self.assertIn("два заміри", html)
        self.assertIn('name="p" value="7"', html)
        self.assertNotIn("<malicious>", html)
        self.assertIn("Мої акаунти", render([], "kills"))
