import ast
import re
from pathlib import Path
from types import SimpleNamespace
import unittest


def load_functions(ready_groups):
    tree = ast.parse((Path(__file__).resolve().parents[1] / "kinonew.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef)
             and n.name in ("_catalog_groups", "item_card", "series_key", "season_of", "_title_year", "same_series"))
             or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "_RE_BRACKETS")]
    namespace = {
        "re": re,
        "_ready_groups": ready_groups,
        "kino_engine": SimpleNamespace(group_key=lambda row: row["hash"]),
        "K": SimpleNamespace(meta_of=lambda row: row.get("meta", {}), quality=lambda _: "1080p", pause_kind=lambda row: row.get("pause"),
                       PAUSE_TEXT={"auto": ("чекає, поки диск встигне", "")}),
        "on_tv": lambda: False,
        "card": lambda href, it, tag="", sub="", extra="": (href, tag, sub),
        "plural": lambda n, one, few, many: f"{n} {few}",
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                 "<catalog functions>", "exec"), namespace)
    return namespace["_catalog_groups"], namespace["item_card"]


def row(i, guild=1, kind="movie", tmdb=7, state="ready", group=None, title="", release="", poster=None):
    return {"id": i, "guild_id": guild, "kind": kind, "tmdb_id": tmdb, "state": state,
            "hash": group or str(i), "year": 2024, "pct": .9, "meta": {"files": []},
            "title": title, "release": release, "poster": poster, "stage": None}


class CatalogSeriesTests(unittest.TestCase):
    def test_same_title_seasons_are_one_card_with_season_tag_and_poster_fallback(self):
        s2 = row(23, kind="series", tmdb=None, title="Неосяжна блакить", release="Неосяжна блакить (Сезон 2) / Grand Blue (Season 2)",
                 poster="/kino/seed/poster/1")
        s3 = row(24, kind="series", tmdb=None, title="Неосяжна блакить (Сезон 3)", release="Неосяжна блакить (Сезон 3)")
        groups, render = load_functions(lambda *a: [(s3, [s3]), (s2, [s2])])
        result = groups(1)
        self.assertEqual(len(result), 1)
        selected, items = result[0]
        self.assertEqual(selected["id"], 24)                       # найновіший сезон
        self.assertEqual(selected["poster"], "/kino/seed/poster/1")  # постер із сусіднього запису
        self.assertEqual(len(items), 2)
        href, tag, _ = render(selected, items, {}, True)
        self.assertEqual(href, "/kino/24")
        self.assertIn("сезони", tag)

    def test_tmdb_conflict_through_untagged_record_and_bracketed_years_never_merge(self):
        a = row(1, kind="series", tmdb=5, title="Той самий")
        b = row(2, kind="series", tmdb=None, title="Той самий")
        c = row(3, kind="series", tmdb=6, title="Той самий")
        groups, _ = load_functions(lambda *a_: [(x, [x]) for x in (a, b, c)])
        self.assertEqual(len(groups(1)), 2)
        y1 = row(4, kind="series", tmdb=None, title="Назва (2019)")
        y2 = row(5, kind="series", tmdb=None, title="Назва (2023)")
        groups, _ = load_functions(lambda *a_: [(x, [x]) for x in (y1, y2)])
        self.assertEqual(len(groups(1)), 2)

    def test_different_tmdb_series_with_same_title_stay_apart(self):
        a = row(1, kind="series", tmdb=5, title="Той самий")
        b = row(2, kind="series", tmdb=6, title="Той самий")
        groups, _ = load_functions(lambda *a_: [(a, [a]), (b, [b])])
        self.assertEqual(len(groups(1)), 2)


class CatalogVersionsTests(unittest.TestCase):
    def test_ready_is_selected_over_newer_download_and_seen_are_combined(self):
        active = row(18, state="downloading")
        ready = row(12)
        groups, render = load_functions(lambda *a: [(active, [active]), (ready, [ready])])
        result = groups(1, loading=True)
        self.assertEqual(len(result), 1)
        selected, items = result[0]
        self.assertEqual(selected["id"], 12)
        href, tag, sub = render(selected, items, {12: {1}, 18: {1, 2}}, True)
        self.assertEqual(href, "/kino/12")
        self.assertIn("2 версії", tag)
        self.assertIn("інша версія завантажується", sub)
        self.assertIn("2", sub)

    def test_untitled_series_missing_id_and_different_guild_are_never_merged(self):
        items = [row(1, kind="series"), row(2, kind="series"), row(3, tmdb=None),
                 row(4, tmdb=None), row(5), row(6, guild=2)]
        groups, _ = load_functions(lambda *a: [(x, [x]) for x in items])
        self.assertEqual(len(groups(1)), len(items))

    def test_two_ready_releases_are_one_card_and_loading_only_is_openable(self):
        first, second = row(1), row(2)
        second["meta"] = {"files": [{"height": 2160}]}
        active = row(3, tmdb=99, state="processing")
        groups, render = load_functions(lambda *a: [(first, [first]), (second, [second]), (active, [active])])
        result = groups(1, loading=True)
        self.assertEqual(len(result), 2)
        href, tag, _ = render(*result[0], {}, True)
        self.assertEqual(href, "/kino/1")
        self.assertIn("версії", tag)
        self.assertNotEqual(tag, "4K")
        self.assertEqual(render(*result[1], {}, True)[0], "/kino/manage/3")

    def test_paused_download_card_says_pause(self):
        busy = row(5, tmdb=98, state="downloading")
        busy["pct"] = 0.45
        _, render = load_functions(lambda *a: [])
        _, tag, sub = render(busy, [busy], {}, True)
        self.assertIn("45%", tag)
        self.assertIn("качається", sub)
        busy["pause"] = "auto"
        _, tag, sub = render(busy, [busy], {}, True)
        self.assertEqual(tag, "На паузі 45%")
        self.assertIn("чекає, поки диск встигне", sub)
        self.assertNotIn("на паузі", sub)
        self.assertNotIn("качається", sub)


if __name__ == "__main__":
    unittest.main()
