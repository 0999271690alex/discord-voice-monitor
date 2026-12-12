import ast
from pathlib import Path
from types import SimpleNamespace
import unittest


def load_functions(ready_groups):
    tree = ast.parse((Path(__file__).resolve().parents[1] / "kinonew.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)
             and n.name in ("_catalog_groups", "item_card")]
    namespace = {
        "_ready_groups": ready_groups,
        "kino_engine": SimpleNamespace(group_key=lambda row: row["hash"]),
        "K": SimpleNamespace(meta_of=lambda row: row.get("meta", {}), quality=lambda _: "1080p"),
        "on_tv": lambda: False,
        "card": lambda href, it, tag="", sub="", extra="": (href, tag, sub),
        "plural": lambda n, one, few, many: f"{n} {few}",
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                 "<catalog functions>", "exec"), namespace)
    return namespace["_catalog_groups"], namespace["item_card"]


def row(i, guild=1, kind="movie", tmdb=7, state="ready", group=None):
    return {"id": i, "guild_id": guild, "kind": kind, "tmdb_id": tmdb, "state": state,
            "hash": group or str(i), "year": 2024, "pct": .9, "meta": {"files": []}}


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

    def test_series_missing_id_and_different_guild_are_never_merged(self):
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


if __name__ == "__main__":
    unittest.main()
