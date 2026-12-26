import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rustview


def row(uid, start, end, server="", manual=False, live=False, game=1):
    return dict(user_id=uid, start=start, end=end, server=server, manual=manual,
                live=live, game_id=game, assignable=not live and (not server or manual),
                game_start=start, game_end=end)


class RustViewTests(unittest.TestCase):
    def test_union_and_shared(self):
        servers, unknown = rustview._groups([
            row(1, 0, 60, "a"), row(1, 30, 90, "a"), row(2, 50, 100, "a"),
            row(3, 60, 85, "a"), row(4, 0, 55, "b"), row(5, 0, 40), row(6, 10, 40)])
        self.assertEqual([s["name"] for s in servers], ["a", "b"])
        self.assertEqual((servers[0]["total"], servers[0]["shared"]), (165, 40))
        self.assertEqual(servers[1]["shared"], 0)
        self.assertEqual((unknown["total"], unknown["shared"]), (70, None))

    def test_live_and_manual_groups(self):
        groups, _ = rustview._groups([row(1, 0, 20, "A", True), row(2, 0, 10, "a", True),
                                     row(1, 0, 30, "a"), row(3, 30, 30, "b", live=True)])
        self.assertEqual(len(groups), 3)
        self.assertEqual(groups[0]["live"], {3})
        self.assertEqual(sum(s["shared"] for s in groups), 10)

    def test_my_games_only_and_escaping(self):
        rows = [row(1, 0, 20, 'a"b', True), row(2, 0, 20), row(1, 0, 40, "srv"),
                row(1, 0, 40, live=True), dict(row(1, 0, 20), assignable=False)]
        web = SimpleNamespace(core=SimpleNamespace(db=SimpleNamespace(c=None), fmt_dur=str),
                              kinoweb=SimpleNamespace(csrf_token=lambda request: "x"),
                              when=lambda *a: "01.01", who=str, dirs=SimpleNamespace(name=str))
        names = SimpleNamespace(display=lambda *a: "<server>", status=lambda *a: "<status>")
        req = SimpleNamespace(session={"rust_msg": "<ok>"})
        with patch.dict(sys.modules, web=web, rustdata=SimpleNamespace(rows=lambda *a: rows), rustnames=names):
            html = rustview.render(1, 1, 7, 0, 40, req)
        self.assertEqual(html.count('name="game_id"'), 1)
        for item in ('a&quot;b', '&lt;server&gt;', '&lt;status&gt;', '&lt;ok&gt;', 'name="csrf"',
                     'Наших гравців', 'Ручні позначки рахуємо окремо від даних Steam.'):
            self.assertIn(item, html)
