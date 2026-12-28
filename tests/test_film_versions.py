import ast
import html
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kino
import kino_engine


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("CREATE TABLE kino_items (id INTEGER, guild_id INTEGER, kind TEXT, tmdb_id INTEGER, "
                                "state TEXT, hash TEXT, grp TEXT, release TEXT, meta TEXT, size INTEGER)")

    def q(self, query, params):
        return self.connection.execute(query, params).fetchall()

    def add(self, iid, guild, kind, tmdb, state, release, meta=None, size=1024, group=None):
        self.connection.execute("INSERT INTO kino_items VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                (iid, guild, kind, tmdb, state, f"hash{iid}", group, release,
                                 json.dumps(meta or {}), size))
        return self.q("SELECT * FROM kino_items WHERE id=?", (iid,))[0]


def load_render(db):
    tree = ast.parse((Path(__file__).resolve().parents[1] / "kinonew.py").read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in ("_film_variants", "film_versions")]
    module = ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[]))
    namespace = {"core": SimpleNamespace(db=db), "kino": kino, "kino_engine": kino_engine,
                 "K": SimpleNamespace(meta_of=lambda row: json.loads(row["meta"]),
                                      quality=lambda f: "1080p" if f.get("width", 0) >= 1600 else "?"),
                 "esc": lambda value: html.escape(str(value), quote=True)}
    exec(compile(module, "<film_versions>", "exec"), namespace)
    return namespace["film_versions"]


class FilmVersionsTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.render = load_render(self.db)

    def test_ready_and_processing_versions_are_isolated(self):
        current = self.db.add(12, 1, "movie", 693134, "ready", "Dune 1080p",
                              {"files": [{"width": 1920, "height": 804}]})
        self.db.add(18, 1, "movie", 693134, "processing", "Dune 2160p 4K")
        self.db.add(19, 2, "movie", 693134, "ready", "Other guild 4K")
        self.db.add(20, 1, "series", 693134, "ready", "Another series")
        self.db.add(21, 1, "movie", 693134, "removed", "Removed")
        result = self.render(current)
        self.assertIn("1080p", result)
        self.assertIn("4K", result)
        self.assertIn("Готується", result)
        self.assertIn('href="/kino/manage/18"', result)
        self.assertNotIn('/kino/19', result)
        self.assertNotIn('/kino/20', result)
        self.assertNotIn('/kino/21', result)
        self.assertIn('aria-current="page"', result)

    def test_ready_other_version_links_to_its_own_film_and_escapes_release(self):
        current = self.db.add(1, 1, "movie", 7, "ready", "A")
        self.db.add(2, 1, "movie", 7, "ready", '<bad "title">',
                    {"files": [{"width": 3840, "height": 1608}]})
        result = self.render(current)
        self.assertIn('href="/kino/2?exact=1"', result)      # свідомий вибір — повільний шлях не підмінить
        self.assertIn("4K", result)
        self.assertNotIn('<bad', result)

    def test_only_one_version_and_series_hide_switcher(self):
        current = self.db.add(1, 1, "movie", 7, "ready", "A")
        self.assertEqual(self.render(current), "")
        series = self.db.add(2, 1, "series", 7, "ready", "Series")
        self.assertEqual(self.render(series), "")
        no_tmdb = self.db.add(3, 1, "movie", None, "ready", "Unknown")
        self.assertEqual(self.render(no_tmdb), "")

    def test_version_numbers_remain_stable_after_switching(self):
        first = self.db.add(12, 1, "movie", 7, "ready", "1080p",
                            {"files": [{"width": 1920, "height": 1080}]})
        second = self.db.add(18, 1, "movie", 7, "ready", "4K",
                             {"files": [{"width": 3840, "height": 2160}]})
        for row in (first, second):
            result = self.render(row)
            self.assertLess(result.index("Версія 1: 1080p"), result.index("Версія 2: 4K"))

    def test_same_release_group_is_not_shown_as_another_version(self):
        first = self.db.add(12, 1, "movie", 7, "ready", "1080p", group="same-torrent")
        self.db.add(13, 1, "movie", 7, "ready", "1080p", group="same-torrent")
        self.assertEqual(self.render(first), "")


if __name__ == "__main__":
    unittest.main()
