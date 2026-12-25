"""«Рейтинг роздач»: релізи одного фільму — один рядок (сезони окремо) і «хто дивився» без подвійного рахунку."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(prefix="vm-rating-"), "t.db"))    # лише тимчасова база
os.environ.setdefault("GUILD_ID", "5000")

try:
    import bot as core
    import kinonew
except Exception:  # noqa: BLE001 — сайт може не імпортуватись без залежностей/оточення
    kinonew = None

H = ["%040x" % i for i in range(1, 9)]


@unittest.skipIf(kinonew is None, "сайт не імпортується в цьому оточенні")
class RatingFilms(unittest.TestCase):
    def setUp(self):
        db = core.db
        self.assertIn("vm-", os.environ["DB_PATH"])
        db.x("DELETE FROM meta WHERE key LIKE 'autoseed_tmdb3:%' OR key LIKE 'seedwatch:%'")
        db.x("DELETE FROM kino_items")
        db.x("DELETE FROM kino_watch")

    def tmdb(self, tid, title, tmdb_id, kind="movie"):
        core.db.set_meta(f"autoseed_tmdb3:{tid}", json.dumps({"tmdb": {"title": title, "year": 2026, "id": tmdb_id, "kind": kind}}))

    def item(self, iid, state, h=None, tmdb_id=None, kind="movie", release="x"):
        core.db.x("INSERT INTO kino_items(id,guild_id,title,kind,state,ts,hash,tmdb_id,release) VALUES(?,5000,'t',?,?,?,?,?,?)",
                  (iid, kind, state, int(time.time()), h, tmdb_id, release))

    def watch(self, uid, iid, pos, seen=None):
        core.db.x("INSERT INTO kino_watch(uid,item_id,n,pos,dur,ts,seen) VALUES(?,?,0,?,7000,0,?)", (uid, iid, pos, seen))

    def rec(self, tid, name, gone=0):
        return {"tid": tid, "name": name, "up": 2**30, "size": 2**30, "gone": gone, "pct": 1}

    def test_two_releases_one_film_gone_and_live(self):
        self.tmdb(1, "Глиноликий", 77)
        films = kinonew.rating_films({H[0]: self.rec(1, "Clayface.(2026).2160p.SDR"),
                                      H[1]: self.rec(1, "Clayface.(2026).2160p.HDR", gone=int(time.time()))})
        self.assertEqual(len(films), 1)
        self.assertEqual(set(films[0]["rels"]), {H[0], H[1]})
        self.assertEqual(kinonew._rhref(films[0]), f"/kino/seed/{H[0]}")

    def test_seasons_stay_apart(self):
        self.tmdb(2, "Серіал", 88, "series")
        films = kinonew.rating_films({H[0]: self.rec(2, "Серіал (Сезон 1) / Show (2024)"),
                                      H[1]: self.rec(2, "Серіал (2 сезон) / Show (2025)"),
                                      H[2]: self.rec(2, "Show.S02.1080p")})
        self.assertEqual(sorted((f["season"], len(f["rels"])) for f in films), [("1", 1), ("2", 2)])
        self.assertEqual(kinonew._rseason("Show S01-S03 WEB-DL"), "1-3")
        self.assertEqual(kinonew._rseason("Show.S01E05"), "1")
        self.assertEqual(kinonew._rseason("Шоу (Сезон 1, серії 1-8)"), "1")

    def test_series_without_season_mark_and_next_episode(self):
        self.tmdb(3, "Аніме", 99, "series")
        self.item(20, "ready", tmdb_id=99, kind="series", release="Anime (S1)")
        core.db.set_meta("seedwatch:" + H[0], json.dumps({"1": {"n": 2, "pos": 40, "max": 40}}))
        core.db.set_meta("seedwatch:" + H[1], json.dumps({"2": {"n": 0, "pos": 40, "max": 40, "long": 1}}))
        films = kinonew.rating_films({H[0]: self.rec(3, "Anime [1080p]"), H[1]: self.rec(3, "Anime S01 [1080p]")})
        self.assertEqual(len(films), 1)
        self.assertEqual((films[0]["iid"], films[0]["watchers"], films[0]["season"]), (20, 2, "1"))

    def test_season_from_name_when_tmdb_says_movie(self):
        self.tmdb(4, "Готель", 100)
        films = kinonew.rating_films({H[0]: self.rec(4, "Haunted.Hotel.S01.1080p"), H[1]: self.rec(4, "Haunted.Hotel.S02.1080p")})
        self.assertEqual(sorted(f["season"] for f in films), ["1", "2"])

    def test_watchers_union_and_links(self):
        self.tmdb(1, "Фільм", 77)
        self.item(10, "removed", h=H[0])
        self.item(11, "ready", tmdb_id=77)                  # інший реліз того ж фільму вже в кінозалі
        self.watch(1, 10, 4000)
        self.watch(1, 11, 500)                              # той самий глядач — один раз
        self.watch(2, 11, 12)                               # відкрив на кілька секунд — не рахуємо
        self.watch(3, 11, 0, seen="f" * 8)                  # 32 шматки по 10 с — дивився, потім почав спочатку
        core.db.set_meta("seedwatch:" + H[1], json.dumps({"1": {"pos": 900, "max": 900}, "4": {"pos": 10, "max": 600},
                                                          "5": {"pos": 10, "max": 10}}))
        films = kinonew.rating_films({H[0]: self.rec(1, "a.2026"), H[1]: self.rec(1, "b.2026")})
        self.assertEqual(films[0]["watchers"], 3)           # 1, 3, 4
        self.assertEqual((films[0]["iid"], kinonew._rhref(films[0])), (11, "/kino/11"))

    def test_gone_film_leads_to_tmdb_or_search(self):
        self.tmdb(1, "Фільм", 77)
        films = kinonew.rating_films({H[0]: self.rec(1, "a.2026", gone=5)})
        self.assertEqual(kinonew._rhref(films[0]), "/kino/t/movie/77")
        films = kinonew.rating_films({H[0]: self.rec(None, "Unknown.Movie.2020.1080p", gone=5)})
        self.assertTrue(kinonew._rhref(films[0]).startswith("/kino/find?q=Unknown"))


class _Req:
    def __init__(self, query=""):
        self.url = type("U", (), {"query": query})()
        self.headers = {}
        self.session = {}
        self.scope = {}


@unittest.skipIf(kinonew is None, "сайт не імпортується в цьому оточенні")
class OnePage(unittest.TestCase):
    """«Торенти» і «Рейтинг» — одна сторінка «Роздачі»: стара адреса, права на паузу, повернення після неї."""

    def setUp(self):
        self.assertIn("vm-", os.environ["DB_PATH"])
        self.K = kinonew.K
        core.db.x("DELETE FROM meta WHERE key IN (?,?) OR key LIKE 'seedlog:%' OR key LIKE 'upday:%'",
                  (self.K.HOLD_KEY, self.K.AUTO_KEY))
        self.user = {"id": 1}

    def test_old_address_redirects(self):
        for query, url in (("", "/kino/rating"), ("p=all", "/kino/rating?p=all")):
            r = asyncio.run(self.K.kino_torrents(_Req(query)))
            self.assertEqual((r.status_code, r.headers["location"]), (303, url))

    def hold(self, admin, form):
        req = _Req()
        with mock.patch.object(self.K, "kgate", mock.AsyncMock(return_value=(self.user, None))), \
                mock.patch.object(self.K, "post_form", mock.AsyncMock(return_value=form)), \
                mock.patch.object(kinonew.W.dirs, "is_admin", return_value=admin), \
                mock.patch.object(self.K, "pause_seeding", mock.AsyncMock(return_value=2)):
            r = asyncio.run(kinonew.kino_seeds_hold(req))
        return r.headers["location"], core.db.meta(self.K.HOLD_KEY), req.session.get("kflash", "")

    def test_pause_only_for_admin_and_returns_back(self):
        form = {"act": ["pause"], "back": ["rating"]}
        self.assertEqual(self.hold(False, form), ("/kino/rating", None, ""))
        url, held, flash = self.hold(True, form)
        self.assertEqual((url, held), ("/kino/rating", "1"))
        self.assertIn("зупинено", flash)
        self.assertEqual(self.hold(True, {"act": ["pause"]})[0], "/kino/seeds")
        self.assertEqual(self.hold(True, {"act": ["pause"], "back": ["https://evil.example"]})[0], "/kino/seeds")
        self.assertEqual(self.hold(True, None)[0], "/kino/seeds")                    # чужа форма

    def page(self, admin, worker=None):
        class Q:
            async def call(self, *a, **k):
                return type("R", (), {"json": lambda s: {"server_state": {"alltime_ul": 3 << 30, "alltime_dl": 1 << 30}}})()

            async def all(self):
                return []
        tl = {"ratio": "2.5 (добре)", "up": "1 GB", "down": "1 GB", "bonus": "0 B"}
        req = _Req()
        with mock.patch.object(self.K, "kgate", mock.AsyncMock(return_value=(self.user, None))), \
                mock.patch.object(kinonew.kino_engine, "qbit", lambda: Q()), \
                mock.patch.object(kinonew.kino, "worker", worker or mock.AsyncMock(return_value=tl)), \
                mock.patch.object(kinonew.W.dirs, "is_admin", return_value=admin), \
                mock.patch.object(self.K, "kpage", lambda title, body, user: (title, body)):
            return asyncio.run(kinonew.kino_rating(req, "week"))

    def test_one_page_with_collapsed_details_and_visible_pause(self):
        title, body = self.page(True)
        self.assertEqual(title, "Статистика роздач")
        top, tech = body.split('<details class="kn-tech"')
        self.assertNotIn("kn-rstate", top)
        self.assertNotIn("/kino/torrents", body)
        self.assertIn("Рейтинг на Толоці <b>2,5</b>", top)
        self.assertIn("<dt>Віддали</dt><dd>1,0\u00a0ГБ</dd>", top)            # статистика Толоки — вгорі, не в деталях
        self.assertNotIn("kn-rtn", tech)
        self.assertIn('name="back" value="rating"', tech)
        self.assertNotIn("/kino/seeds/hold", self.page(False)[1])
        core.db.set_meta(self.K.HOLD_KEY, "1")
        top = self.page(False)[1].split('<details class="kn-tech"')[0]
        self.assertIn("Роздачі зупинені вручну", top)

    def test_slow_toloka_keeps_last_numbers(self):
        kinonew._TL_OK.clear()
        down = mock.AsyncMock(side_effect=asyncio.TimeoutError)
        self.assertIn("Цифри з Толоки зараз не завантажились", self.page(False, down)[1])
        self.assertIn("сьогодні", self.page(False)[1].split("kn-rtn")[1])       # вдала відповідь — запамʼятали
        body = self.page(False, down)[1]
        self.assertIn("Рейтинг на Толоці <b>2,5</b>", body)
        self.assertIn("за весь час, станом\u00a0на", body)
        self.assertIn("показую старі цифри", body)
        block = body.split('<div class="kn-rtol">')[1].split("</dl>")[0]
        self.assertNotIn("сьогодні", block)                                     # вчорашнє «сьогодні» не показуємо
        kinonew._TL_OK.clear()


if __name__ == "__main__":
    unittest.main()
