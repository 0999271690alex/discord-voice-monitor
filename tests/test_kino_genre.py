"""Сторінка жанру на «Добірках»: перевірка параметрів, відповідь TMDB-заглушки, картки, екранування. Без мережі й живої бази."""
import ast
import asyncio
import html
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]


def load_discover(results, calls):
    kino = types.ModuleType("kino")
    kino.TMDB_TOKEN = "test"
    tmdb = types.ModuleType("kinotmdb")
    tmdb.IMG = "https://image.tmdb.org/t/p/"
    tmdb._year = lambda d: int(d[:4]) if d and d[:4].isdigit() else None

    async def get(client, path, **params):
        calls.append((path, params))
        return results

    async def cached(key, ttl, fetch):
        calls.append(("cache", key, ttl))
        return await fetch(None)
    tmdb._get, tmdb._cached = get, cached
    web = types.ModuleType("web")

    class DB:
        def q(self, sql, args):
            return [{"id": 10, "kind": "movie", "tmdb_id": 7, "state": "ready"}]
    web.core = types.SimpleNamespace(db=DB())
    with patch.dict(sys.modules, {"kino": kino, "kinotmdb": tmdb, "web": web, "kino_trakt": types.ModuleType("kino_trakt")}):
        spec = importlib.util.spec_from_file_location("kino_discover_genre", ROOT / "kino_discover.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def load_render(disc):
    tree = ast.parse((ROOT / "kinonew.py").read_text(encoding="utf-8"))
    names = {"_genre_menu", "_genre_pills", "_genre_href", "_genre_pager", "poster_card", "_discover_card", "_stub", "_num"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    ns = {"esc": html.escape, "urlencode": urlencode, "kino_discover": disc,
          "K": types.SimpleNamespace(poster_html=lambda it: f'<div class="k-poster">{html.escape(it["title"])}</div>'),
          "__builtins__": __builtins__}
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), "<render>", "exec"), ns)
    return ns


ROWS = {"results": [
    {"id": 7, "title": "Фільм <b>x</b>", "release_date": "2024-01-01", "poster_path": "/p.jpg", "vote_average": 7.25},
    {"id": 7, "title": "Дубль", "poster_path": "/p.jpg"},
    {"id": 8, "title": "Без постера"},
    {"id": 9, "title": "Хибний постер", "poster_path": "/a/../b.jpg"},
    {"id": 11, "title": '"Лапки"', "release_date": "2020-05-05", "poster_path": "/q.jpg", "vote_average": 0},
], "total_pages": 3}


class GenreTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.d = load_discover(ROWS, self.calls)

    def test_args_validation(self):
        p = self.d.parse_genre_args
        self.assertIsNone(p(99999, "movie", "popular", 1))
        self.assertIsNone(p(True, "movie", "popular", 1))
        self.assertIsNone(p("28", "movie", "popular", 1))
        self.assertEqual(p(28, "x", "y", "z"), (28, "movie", "popular", 1))
        self.assertEqual(p(28, "tv", "top", 0)[3], 1)
        self.assertEqual(p(28, "tv", "top", 9999)[3], 20)
        self.assertEqual(p(28, "tv", "top", -5)[3], 1)
        self.assertEqual(p(27, "tv", "new", 2)[1], "movie")        # жахів у серіалів нема

    def test_every_genre_has_unique_id_and_tv_mapping_is_valid(self):
        ids = [g[0] for g in self.d.GENRES]
        self.assertEqual(len(ids), len(set(ids)))
        for gid in self.d.ROW_GENRE.values():
            self.assertIn(gid, self.d.GENRE_BY_ID)

    def test_params_per_sort(self):
        gp = self.d.genre_params
        top = gp(35, "movie", "top", 2, "2026-12-17")
        self.assertEqual((top["sort_by"], top["vote_count.gte"], top["page"], top["with_genres"]), ("vote_average.desc", 200, 2, "35"))
        new = gp(35, "movie", "new", 1, "2026-12-17")
        self.assertEqual((new["sort_by"], new["primary_release_date.lte"]), ("primary_release_date.desc", "2026-12-17"))
        tv = gp(28, "tv", "new", 1, "2026-12-17")
        self.assertEqual((tv["with_genres"], tv["sort_by"], tv["first_air_date.lte"]), ("10759", "first_air_date.desc", "2026-12-17"))

    def test_page_items_cache_and_more(self):
        res = asyncio.run(self.d.genre_page(1, 35, "movie", "popular", 2))
        titles = [i["title"] for i in res["items"]]
        self.assertEqual(titles, ["Фільм <b>x</b>", '"Лапки"'])
        self.assertEqual(res["items"][0]["state"], "ready")
        self.assertIsNone(res["items"][1]["rating"])
        self.assertTrue(res["more"])                                 # сторінка 2 із 3
        key = [c for c in self.calls if c[0] == "cache"][0]
        self.assertEqual(key[2], 12 * 3600)
        self.assertIn("genre:v2:movie:35:popular:2", key[1])
        path, params = [c for c in self.calls if c[0] != "cache"][0]
        self.assertEqual((path, params["language"]), ("/discover/movie", "uk-UA"))
        last = asyncio.run(self.d.genre_page(1, 35, "movie", "popular", 3))
        self.assertFalse(last["more"])

    def test_more_stops_at_page_limit(self):
        d = load_discover({"results": [], "total_pages": 500}, [])
        self.assertTrue(asyncio.run(d.genre_page(1, 35, "movie", "popular", 19))["more"])
        self.assertFalse(asyncio.run(d.genre_page(1, 35, "movie", "popular", 20))["more"])

    def test_tmdb_down_gives_none(self):
        d = load_discover(None, [])
        res = asyncio.run(d.genre_page(1, 35, "movie", "popular", 1))
        self.assertIsNone(res["items"])
        self.assertFalse(res["nokey"])

    def test_no_token_and_empty_page(self):
        d = load_discover(ROWS, [])
        d.kino.TMDB_TOKEN = ""
        res = asyncio.run(d.genre_page(1, 35, "movie", "popular", 1))
        self.assertIsNone(res["items"])
        self.assertTrue(res["nokey"])
        e = load_discover({"results": [], "total_pages": 2}, [])
        res = asyncio.run(e.genre_page(1, 35, "movie", "popular", 9))
        self.assertEqual((res["items"], res["more"]), ([], False))

    def test_render_escapes_and_menu(self):
        ns = load_render(self.d)
        items = asyncio.run(self.d.genre_page(1, 35, "movie", "popular", 1))["items"]
        card = ns["_discover_card"](items[0])
        self.assertNotIn("<b>x</b>", card)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", card)
        self.assertIn("У кінозалі", card)
        self.assertIn('href="/kino/10"', card)
        self.assertIn("&quot;Лапки&quot;", ns["_discover_card"](items[1]))
        menu = ns["_genre_menu"](35, "movie")
        self.assertIn('aria-expanded="false"', menu)
        self.assertIn('href="/kino/genre/27"', menu)
        self.assertEqual(menu.count("aria-current=page"), 1)
        self.assertNotIn("style=", menu)
        tvmenu = ns["_genre_menu"](28, "tv")
        self.assertIn('href="/kino/genre/28?kind=tv"', tvmenu)
        self.assertIn('href="/kino/genre/27"', tvmenu)               # жанр без серіалів лишається на фільмах
        pills = ns["_genre_pills"](27, "movie", "top", "kind", self.d.KINDS, "Що показувати")
        self.assertIn('aria-disabled="true"', pills)
        pills = ns["_genre_pills"](28, "movie", "top", "sort", self.d.SORTS, "Сортування")
        self.assertIn("sort=new", pills)
        self.assertIn("Найкращі", pills)
        self.assertIn("Новинки", pills)
        self.assertNotIn("З високою оцінкою", pills)
        off = ns["_genre_pills"](27, "movie", "top", "kind", self.d.KINDS, "Що показувати")
        self.assertIn("Серіали — для цього жанру недоступні", off)
        self.assertIn('aria-describedby="kn-gn"', off)

    def test_pager(self):
        ns = load_render(self.d)
        mid = ns["_genre_pager"](35, "movie", "top", 2, 5, True)
        self.assertIn("Попередня сторінка", mid)
        self.assertIn("Наступна сторінка", mid)
        self.assertIn("Сторінка 2 з 5", mid)
        self.assertIn('aria-label="Перемикання сторінок"', mid)
        self.assertIn("kind=movie&amp;sort=top&amp;page=3", mid)
        self.assertNotIn("page=1", mid)                         # назад на 1-шу — без параметра page
        self.assertEqual(ns["_genre_pager"](35, "movie", "top", 1, 1, False), "")
        empty = ns["_genre_pager"](35, "tv", "top", 7, None, False, True)
        self.assertIn("На першу сторінку", empty)
        self.assertIn("Попередня", empty)
        self.assertNotIn("Сторінка 7", empty)

    def test_popular_matches_discover_row(self):
        row = [c for c in self.d.COLLECTIONS if c[0] in self.d.ROW_GENRE]
        for key, _t, path, params in row:
            gid = self.d.ROW_GENRE[key]
            gp = self.d.genre_params(gid, "movie", "popular", 1, "2026-12-17")
            for k in (() if gid in self.d.NO_REGION_GENRES else ("region",)) + ("sort_by", "vote_count.gte", "vote_average.gte", "with_genres"):
                self.assertEqual(str(gp[k]), str(params[k]), (key, k))

    def test_anime_kind_merges_movies_and_series(self):
        calls = []
        d = load_discover({"results": [dict(r, name="Назва") for r in ROWS["results"]], "total_pages": 3}, calls)
        self.assertEqual(d.parse_genre_args(28, "anime", "new", 1), (28, "anime", "new", 1))
        res = asyncio.run(d.genre_page(1, 28, "anime", "popular", 1))
        self.assertEqual({i["kind"] for i in res["items"]}, {"movie", "series"})
        sent = {path: p for path, p in (c for c in calls if c[0] != "cache")}
        self.assertEqual(sent["/discover/movie"]["with_genres"], "16,28")
        self.assertEqual(sent["/discover/tv"]["with_genres"], "16,10759")
        self.assertEqual(sent["/discover/tv"]["with_original_language"], "ja")
        self.assertNotIn("region", sent["/discover/movie"])
        self.assertEqual(d.anime_params(16, "movie", "top", 1, "2026-12-30")["with_genres"], "16")
        only = []
        asyncio.run(load_discover(ROWS, only).genre_page(1, 27, "anime", "popular", 1))      # жахів у серіалів нема
        self.assertEqual([c[0] for c in only if c[0] != "cache"], ["/discover/movie"])

    def test_tv_merged_labels(self):
        for gid, g in self.d.GENRE_BY_ID.items():
            if g[3] in (10759, 10765):
                self.assertIn(g[3], self.d.TV_MERGED)


if __name__ == "__main__":
    unittest.main()
