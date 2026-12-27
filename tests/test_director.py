"""Режисери: дані TMDB (режисери, творці, режисерські роботи), рядок у банері фільму й перемикач на сторінці людини.
Тимчасова база, TMDB і qBittorrent — фальшиві."""
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="vm-dir-")
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")          # схему створює bot.py при імпорті
os.environ["GUILD_ID"] = "5000"
DATA_EXISTED = (ROOT / "data").is_dir()

import itsdangerous  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import bot as core  # noqa: E402
import kino  # noqa: E402
import kino_engine  # noqa: E402
import kinonew  # noqa: E402
import kinotmdb  # noqa: E402
import kinoweb as K  # noqa: E402
import web as W  # noqa: E402

OWNER = 1001
GB = 2 ** 30
TV_UA = "Mozilla/5.0 (Linux; Android 9) Chrome/114.0 KinoTV/1 v99 TV"
SEED = "a" * 40
VILLENEUVE = {"id": 137427, "name": "Дені Вільнев"}
NOLAN = {"id": 525, "name": "Крістофер Нолан"}
EVIL = {"id": 9, "name": '<script>x</script> & "Ко"'}


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)
    if not DATA_EXISTED:
        shutil.rmtree(ROOT / "data", ignore_errors=True)


def item(kind="movie", tmdb=7, src=None, files=1):
    fs = [{"n": i, "src": f"X.S01E{i + 1:02d}.mkv", "duration": 3000, "width": 1920, "height": 800} for i in range(files)]
    core.db.x("INSERT INTO kino_items(guild_id, title, year, kind, tmdb_id, state, hash, size, added_by, release, meta, "
              "src, ts, ready_ts) VALUES(5000,'Фільм',2020,?,?,'ready',?,?,?,'',?,?,1,1)",
              (kind, tmdb, f"h{time.monotonic_ns()}", GB, OWNER, json.dumps({"files": fs}), src))
    return core.db.q("SELECT MAX(id) m FROM kino_items")[0]["m"]


def toloka(topic, director):
    core.db.set_meta(f"autoseed_tmdb3:{topic}", json.dumps({"tmdb": {}, "toloka": {"director": director}}))


def tm(kind="movie", tid=7, directors=()):
    return {"kind": kind, "id": tid, "backdrop": None, "rating": 8.0, "votes": 100, "genres": ["драма"], "runtime": 120,
            "cert": "", "tagline": "", "original": "Film", "countries": [], "imdb": None, "status": "", "seasons": None,
            "next": None, "trailer": None, "cast": [], "similar": [], "directors": list(directors)}


def dir_line(html: str) -> str | None:
    found = re.findall(r'<p class="kn-dir">(.*?)</p>', html)
    assert len(found) <= 1, "рядок режисера повторюється"
    return found[0] if found else None


class Base(unittest.TestCase):
    def setUp(self):
        for t in ("kino_items", "kino_watch", "kino_tmdb"):
            core.db.x(f"DELETE FROM {t}")
        core.db.x("DELETE FROM meta WHERE key LIKE 'autoseed_tmdb3:%'")
        W.dirs.members = {OWNER: {"name": "owner", "avatar": None, "roles": [], "user": "owner"}}
        W.dirs.role_names = {}
        W.dirs.owner = OWNER
        W.dirs.guild_name = "T"
        W.dirs.ts = time.time() + 10 ** 7
        qbit = SimpleNamespace(delete=AsyncMock(), all=AsyncMock(return_value=[]), by_tag=AsyncMock(return_value=None))
        self.mock(kino_engine, "qbit", lambda: qbit)
        self.mock(kino, "worker", AsyncMock(return_value={}))
        self.mock(K, "spawn", lambda coro: coro.close())
        self.mock(K, "via_tailnet", lambda request: True)
        self.mock(kinotmdb, "collection", AsyncMock(return_value=([], False)))
        self.mock(kino_engine, "SEED_ON", False)

    def mock(self, target, name, value):
        p = patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def client(self, tv=False):
        c = TestClient(W.app, headers={"User-Agent": TV_UA if tv else "Mozilla/5.0"})
        c.cookies.set("vm_session", itsdangerous.TimestampSigner(W._secret_key()).sign(
            base64.b64encode(json.dumps({"uid": OWNER, "kcsrf": "tok"}).encode())).decode())
        return c

    def get(self, path, tv=False) -> str:
        response = self.client(tv).get(path, follow_redirects=False)
        self.assertEqual(response.status_code, 200, path)
        return response.text


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def info(self, kind, x):
        async def get(c, path, **params):
            return {"results": []} if path.endswith("/videos") else x
        with patch.object(kinotmdb, "_get", get):
            return await kinotmdb._fetch_info(None, kind, 5)

    async def test_movie_directors_are_crew_directors_without_repeats(self):
        crew = [{"job": "Director", "id": 1, "name": "А"}, {"job": "Screenplay", "id": 2, "name": "Сценарист"},
                {"job": "Director", "id": 1, "name": "А"}, {"job": "Director", "id": None, "name": "Без id"},
                {"job": "Director", "id": 8, "name": ""}, {"job": "Director", "id": 3, "name": "Б"},
                {"job": "Director", "id": 4, "name": "В"}, {"job": "Director", "id": 5, "name": "Г"}]
        info = await self.info("movie", {"credits": {"crew": crew}})
        self.assertEqual(info["directors"], [{"id": 1, "name": "А"}, {"id": 3, "name": "Б"}, {"id": 4, "name": "В"}])

    async def test_series_directors_are_creators(self):
        info = await self.info("series", {"created_by": [{"id": 10, "name": "Творець", "credit_id": "z"}],
                                          "credits": {"crew": [{"job": "Director", "id": 1, "name": "А"}]},
                                          "aggregate_credits": {"cast": []}})
        self.assertEqual(info["directors"], [{"id": 10, "name": "Творець"}])

    async def test_no_crew_means_no_directors(self):
        self.assertEqual((await self.info("movie", {"title": "x"}))["directors"], [])
        self.assertEqual((await self.info("series", {"created_by": None}))["directors"], [])

    async def test_person_directed_works(self):
        crew = [
            dict(id=1, media_type="movie", title="Фільм", job="Director", release_date="2020-01-01"),
            dict(id=1, media_type="movie", title="Фільм", job="Writer", release_date="2020-01-01"),
            dict(id=2, media_type="movie", title="Продюсер", job="Producer"),
            dict(id=3, media_type="tv", name="Серіал", job="Director", episode_count=1, first_air_date="2022-01-01"),
            dict(id=3, media_type="tv", name="Серіал", job="Series Director", episode_count=5, first_air_date="2022-01-01"),
            dict(id=4, media_type="tv", name="Свій серіал", job="Director", episode_count=2, first_air_date="2019-01-01"),
            dict(id=4, media_type="tv", name="Свій серіал", job="Creator", first_air_date="2019-01-01"),
            dict(id=5, media_type="tv", name="Серіал без серій", job="Director", first_air_date="2018-01-01"),
            dict(id=6, media_type="tv", name="Токшоу", job="Director", genre_ids=[10767]),
            dict(id=7, media_type="tv", name="Новини", job="Creator", genre_ids=[10763]),
        ]
        cast = [dict(id=11, media_type="movie", title="Камео", character="Мер")]
        x = {"name": "Людина", "biography": "…", "known_for_department": "Directing",
             "combined_credits": {"cast": cast, "crew": crew}}
        with patch.object(kinotmdb, "_get", AsyncMock(return_value=x)):
            person = await kinotmdb._fetch_person(None, 1)
        self.assertEqual([(w["id"], w["kind"], w["role"]) for w in person["directed"]],
                         [(3, "series", "Режисура: 5 серій"), (1, "movie", ""), (4, "series", "Творець"), (5, "series", "")])
        self.assertEqual(person["department"], "Directing")
        self.assertEqual([(w["id"], w["role"]) for w in person["credits"]], [(11, "Мер")])
        self.assertEqual(set(person["directed"][0]), set(person["credits"][0]))


class CacheTests(Base):
    def cache(self, key, data):
        core.db.x("INSERT OR REPLACE INTO kino_tmdb(key, data, ts) VALUES(?,?,?)", (key, json.dumps(data), int(time.time())))

    def test_old_cache_versions_and_newest_backdrop(self):
        self.assertIsNone(kinotmdb.old_info("movie", 42))
        for ver in (3, 4, 5):
            self.cache(f"movie:42:{ver}", {"backdrop": f"b{ver}"})
            self.assertEqual(kinotmdb.old_info("movie", 42)["backdrop"], f"b{ver}")
        it = {"tmdb_id": 42, "kind": "movie"}
        self.assertEqual(kinonew._backdrop(it), "b5")
        self.cache("movie:42:6", {"backdrop": "b6"})
        self.assertEqual(kinonew._backdrop(it), "b6")

    def test_info_and_person_read_the_new_keys(self):
        self.cache("movie:42:6", tm(tid=42, directors=[NOLAN]))
        self.cache("person:525:3", {"id": 525, "name": "Нолан"})
        offline = AsyncMock(return_value=None)
        with patch.object(kinotmdb, "_get", offline), patch.object(kino, "TMDB_TOKEN", "t"):
            import asyncio
            info = asyncio.run(kinotmdb.info({"tmdb_id": 42, "kind": "movie"}))
            person = asyncio.run(kinotmdb.person(525))
        self.assertEqual(info["directors"], [NOLAN])
        self.assertEqual(person["name"], "Нолан")
        offline.assert_not_called()


class FilmPageTests(Base):
    def page(self, info, tv=False, **kw):
        iid = item(**kw)
        self.mock(kinotmdb, "info", AsyncMock(return_value=info))
        return self.get(f"/kino/{iid}", tv)

    def test_one_director_links_to_directing_works_on_web_and_tv(self):
        for tv in (False, True):
            html = self.page(tm(directors=[VILLENEUVE]), tv=tv)
            self.assertEqual(dir_line(html), 'Режисер: <a href="/kino/person/137427?r=dir">Дені Вільнев</a>', tv)
            self.assertLess(html.index('class="kn-dir"'), html.index('id="knplay"'))

    def test_two_directors_and_series_creators(self):
        line = dir_line(self.page(tm(directors=[VILLENEUVE, NOLAN])))
        self.assertTrue(line.startswith("Режисери: <a "))
        self.assertIn('</a>, <a href="/kino/person/525?r=dir">Крістофер Нолан</a>', line)
        for people, label in (([NOLAN], "Творець: "), ([NOLAN, VILLENEUVE], "Творці: ")):
            line = dir_line(self.page(tm("series", directors=people), kind="series", files=2))
            self.assertTrue(line.startswith(label), line)

    def test_name_is_escaped(self):
        html = self.page(tm(directors=[EVIL]))
        self.assertNotIn("<script>x", html)
        self.assertIn('?r=dir">&lt;script&gt;x&lt;/script&gt; &amp; &quot;Ко&quot;</a>', dir_line(html))

    def test_toloka_fallback_is_plain_escaped_text(self):
        toloka(555, "Джон <b>Сміт</b>")
        for info in (tm(), None):                       # TMDB знає фільм без режисера чи не відповідає зовсім
            for tv in (False, True):
                line = dir_line(self.page(info, tv=tv, src="https://toloka.to/t555"))
                self.assertEqual(line, "Режисер: Джон &lt;b&gt;Сміт&lt;/b&gt;")
        toloka(556, "Ана Ліллі, Бен Стіллер")
        self.assertEqual(dir_line(self.page(tm(), src="https://toloka.to/t556")), "Режисери: Ана Ліллі, Бен Стіллер")

    def test_toloka_field_tail_is_cut(self):
        cases = (("Тревіс Найт (Travis Knight) Актори озвучення: Хтось", "Режисер: Тревіс Найт (Travis Knight)"),
                 ("Нік Мерфі / Nick Murphy Актори/ролі озвучують: Хтось", "Режисер: Нік Мерфі / Nick Murphy"),
                 ("Тревіс Найт Ролі озвучили: Хтось", "Режисер: Тревіс Найт"),
                 ("Ана Ліллі та Бен Стіллер", "Режисери: Ана Ліллі та Бен Стіллер"))
        for n, (raw, line) in enumerate(cases, 560):
            toloka(n, raw)
            self.assertEqual(dir_line(self.page(tm(), src=f"https://toloka.to/t{n}")), line)

    def test_tmdb_wins_over_toloka(self):
        toloka(555, "Хтось Інший")
        html = self.page(tm(directors=[NOLAN]), src="https://toloka.to/t555")
        self.assertNotIn("Хтось Інший", html)

    def test_unknown_director_shows_nothing(self):
        core.db.set_meta("autoseed_tmdb3:557", "не json")
        toloka(558, "")
        for src in (None, "https://toloka.to/t999", "https://toloka.to/t557", "https://toloka.to/t558", "magnet:?x"):
            html = self.page(tm(), src=src)
            self.assertIsNone(dir_line(html), src)
            self.assertNotIn("Режисер", html, src)


class PreviewPageTests(Base):
    def page(self, info, kind="movie"):
        basic = {"title": "Нове", "year": 2026, "overview": "", "poster": None, "original": "New", "countries": [],
                 "seasons": None, "episodes": None}
        self.mock(kinonew, "tmdb_page_data", AsyncMock(return_value=(basic, info)))
        return self.get(f"/kino/t/{kind}/111")

    def test_director_line_on_tmdb_page(self):
        self.assertEqual(dir_line(self.page(tm(tid=111, directors=[NOLAN]))),
                         'Режисер: <a href="/kino/person/525?r=dir">Крістофер Нолан</a>')
        line = dir_line(self.page(tm("series", 111, [EVIL]), "series"))
        self.assertTrue(line.startswith('Творець: <a href="/kino/person/9?r=dir">&lt;script&gt;'), line)

    def test_nothing_without_directors_or_info(self):
        for info in (tm(tid=111), None):
            self.assertIsNone(dir_line(self.page(info)))


class SeedPageTests(Base):
    def page(self, info, director="Режисер <Толоки>", tv=False):
        seed = {"hash": SEED, "name": "Film.2024.1080p", "size": GB, "progress": 1.0, "tid": None, "seeds": 3, "leech": 0,
                "uploaded": 0, "added": int(time.time()), "upspeed": 0, "iid": None, "save_path": "",
                "meta": {"tmdb": {"title": "Роздача", "year": 2024, "poster": None, "overview": "Опис.",
                                  "id": 7 if info else None},
                         "toloka": {"director": director, "cast": "Актор"}}}
        self.mock(kino_engine, "SEED_ON", True)
        self.mock(kino_engine, "seed_list", AsyncMock(return_value=[seed]))
        self.mock(K, "_seed_cache", {"ts": 0.0, "list": []})
        self.mock(K, "seed_videos", AsyncMock(return_value=[{"i": 0, "name": "Film.mkv", "path": "x", "size": 1}]))
        self.mock(K, "seed_quality", AsyncMock(return_value=""))
        self.mock(kinotmdb, "info", AsyncMock(return_value=info))
        return self.get(f"/kino/seed/{SEED}", tv)

    def test_toloka_director_in_banner_only_once(self):
        for tv in (False, True):
            html = self.page(None, tv=tv)
            self.assertEqual(dir_line(html), "Режисер: Режисер &lt;Толоки&gt;", tv)
            self.assertEqual(html.count("Режисер:"), 1, tv)          # у «Про фільм» того самого вже нема

    def test_tmdb_director_is_a_link(self):
        html = self.page(tm(directors=[NOLAN]))
        self.assertEqual(dir_line(html), 'Режисер: <a href="/kino/person/525?r=dir">Крістофер Нолан</a>')
        self.assertNotIn("&lt;Толоки&gt;", html)                    # режисера з Толоки ніде не видно

    def test_no_director_anywhere(self):
        self.assertIsNone(dir_line(self.page(None, director="")))


def work(i, kind="movie", role=""):
    return {"id": i, "kind": kind, "title": f"Назва {i}", "year": 2000, "date": f"2000-01-{i % 28 + 1:02d}", "poster": None,
            "rating": 7, "votes": 100, "role": role, "popularity": i}


class PersonPageTests(Base):
    def page(self, query="", department="Directing", acting=(1, 2), directing=(101, 102), tv=False):
        person = {"id": 5, "name": "Людина", "photo": None, "biography": "", "biography_language": "uk", "birthday": None,
                  "deathday": None, "place_of_birth": "", "department": department,
                  "credits": [work(i) for i in acting], "directed": [work(i) for i in directing]}
        self.mock(kinotmdb, "person", AsyncMock(return_value=person))
        return self.get(f"/kino/person/5{query}", tv)

    def ids(self, html):
        return {int(i) for i in re.findall(r'href="/kino/t/movie/(\d+)"', html)}

    def heading(self, html):
        return re.search(r'id="filmography"><div class="kn-sh"><h2>(.*?)</h2>', html).group(1)

    def switch(self, html):
        found = re.search(r'<div class="kn-bar kn-person-roles" id="roles">(.*?)</div>', html)
        return found.group(1) if found else None

    def test_default_list_follows_department(self):
        html = self.page()
        self.assertEqual((self.ids(html), self.heading(html)), ({101, 102}, "Режисерські роботи"))
        self.assertIn('<a href="/kino/person/5?r=dir#roles" aria-current=true>Режисерські роботи</a>', self.switch(html))
        html = self.page(department="Acting")
        self.assertEqual((self.ids(html), self.heading(html)), ({1, 2}, "Акторські ролі"))
        self.assertIn('<a href="/kino/person/5?r=act#roles" aria-current=true>Акторські ролі</a>', self.switch(html))

    def test_creator_only_list_is_not_called_directing(self):
        person = {"id": 5, "name": "Людина", "photo": None, "biography": "", "biography_language": "uk", "birthday": None,
                  "deathday": None, "place_of_birth": "", "department": "Writing", "credits": [work(1)],
                  "directed": [work(201, "series", "Творець")]}
        self.mock(kinotmdb, "person", AsyncMock(return_value=person))
        html = self.get("/kino/person/5?r=dir", False)
        self.assertEqual(self.heading(html), "Створені серіали")
        self.assertIn('aria-current=true>Створені серіали</a>', self.switch(html))

    def test_r_picks_the_list_and_bad_r_is_ignored(self):
        self.assertEqual(self.ids(self.page("?r=act")), {1, 2})
        self.assertEqual(self.ids(self.page("?r=dir", department="Acting")), {101, 102})
        self.assertEqual(self.ids(self.page("?r=<x>", department="Acting")), {1, 2})
        self.assertNotIn("<x>", self.page("?r=<x>"))

    def test_tv_links_have_no_anchor(self):
        html = self.page("?r=act", tv=True)                 # ТВ повертає фокус на кнопку за точною адресою
        self.assertIn('<a href="/kino/person/5?r=act" aria-current=true>', self.switch(html))
        self.assertNotIn("#roles", html)
        self.assertNotIn("#filmography", html)

    def test_only_one_list_means_no_switch(self):
        for query in ("", "?r=act", "?r=dir"):
            html = self.page(query, department="Acting", directing=())
            self.assertEqual((self.ids(html), self.heading(html), self.switch(html)), ({1, 2}, "Фільмографія", None))
            html = self.page(query, acting=())
            self.assertEqual((self.ids(html), self.heading(html), self.switch(html)), ({101, 102}, "Режисерські роботи", None))
            links = re.findall(r'href="(/kino/person/5[^"]*)"', html)
            self.assertTrue(links)
            self.assertEqual([h for h in links if re.search(r"[?;]r=", h)], [], "одна фільмографія — r не потрібен")

    def test_nothing_at_all_is_a_plain_filmography(self):
        for department in ("Acting", "Directing"):
            html = self.page(department=department, acting=(), directing=())
            self.assertIn("Робіт у цьому розділі поки немає.", html)
            self.assertIsNone(self.switch(html))
            self.assertEqual(self.heading(html), "Фільмографія" if department == "Acting" else "Режисерські роботи")

    def test_type_sort_and_pages_keep_the_list(self):
        html = self.page("?r=act&s=rating&t=movie", acting=range(1, 61), directing=range(101, 103))
        for href in ("?t=all&amp;s=rating&amp;r=act#filmography", "?t=series&amp;s=rating&amp;r=act#filmography",
                     "?s=new&amp;t=movie&amp;r=act#filmography",
                     "?t=movie&amp;page=2&amp;s=rating&amp;r=act#filmography"):
            self.assertIn(f'href="/kino/person/5{href}"', html)
        self.assertIn('href="/kino/person/5?r=dir&amp;s=rating#roles"', self.switch(html))   # перемикач тримає сортування й місце
        second = self.page("?r=act&page=2", acting=range(1, 61))
        self.assertIn('href="/kino/person/5?t=all&amp;page=1&amp;r=act#filmography"', second)
        self.assertEqual(len(re.findall(r'class="kn-grid"', second)), 1)


if __name__ == "__main__":
    unittest.main()
