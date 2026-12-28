"""«Мій список» (разом із колишнім «Бажаним»): перенесення, приватність «Усіх», стан фільму, фонова перевірка
роздач і ЛС, прапорець ua у /kino/api/trels, кнопка на сторінці фільму, старі адреси, рулетка.
Тимчасова база; Толока, TMDB, Discord і qBittorrent — фальшиві."""
import asyncio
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
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="vm-list-")
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")          # схему створює bot.py при імпорті
os.environ["GUILD_ID"] = "5000"
DATA_EXISTED = (ROOT / "data").is_dir()

import httpx  # noqa: E402
import itsdangerous  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import bot as core  # noqa: E402
import web as W  # noqa: E402
import kino  # noqa: E402
import kino_engine  # noqa: E402
import kinofun  # noqa: E402
import kinonew  # noqa: E402
import kinorecs  # noqa: E402
import kinoweb as K  # noqa: E402

GID = 5000
ME, OLIA, TAI = 1001, 2002, 3003            # я, друг з відкритим списком, друг із закритим
GB = 2 ** 30
TV_UA = "Mozilla/5.0 (Linux; Android 9) Chrome/114.0 KinoTV/1 v99 TV"


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)
    if not DATA_EXISTED:
        shutil.rmtree(ROOT / "data", ignore_errors=True)


def rel(title="Фільм / Film (2024) 1080p Ukr/Eng", seeders=10, ukr=1, voices=None, topic=1):
    p = kino.parse_release(title)
    return kino.Release(title=title, link=f"http://jackett.invalid/{topic}.torrent", size=2 * GB, seeders=seeders, peers=0,
                        details=f"https://toloka.to/t{topic}", ukr=ukr, voices=list(voices or []), series=p["series"],
                        too_big_res=p["too_big_res"])


def add_later(uid, key, title="Фільм", tmdb=None, kind="movie", year=2024, wait=0, shared=0, item_id=None, ts=None):
    core.db.x("INSERT INTO kino_later(uid, key, item_id, kind, tmdb_id, title, year, poster, ts, wait, shared) "
              "VALUES(?,?,?,?,?,?,?,NULL,?,?,?)",
              (uid, key, item_id, kind, tmdb, title, year, ts or int(time.time()), wait, shared))


def later(uid, key=None):
    if key is None:
        return [dict(r) for r in core.db.q("SELECT * FROM kino_later WHERE uid=? ORDER BY key", (uid,))]
    r = core.db.q("SELECT * FROM kino_later WHERE uid=? AND key=?", (uid, key))
    return dict(r[0]) if r else None


def avail(film):
    r = core.db.q("SELECT * FROM kino_avail WHERE key=?", (film,))
    return dict(r[0]) if r else None


def add_item(tmdb, state="ready", kind="movie", title="Фільм"):
    core.db.x("INSERT INTO kino_items(guild_id, title, year, kind, tmdb_id, state, hash, size, added_by, release, meta, "
              "src, ts, ready_ts) VALUES(?,?,2024,?,?,?,?,?,?,'','{}',NULL,1,1)",
              (GID, title, kind, tmdb, state, f"h{time.monotonic_ns()}", GB, ME))
    return core.db.q("SELECT MAX(id) m FROM kino_items")[0]["m"]


class Setup:
    """Чиста база й фальшиві зовнішні служби (спільне для звичайних і асинхронних тестів)."""

    def prepare(self):
        for t in ("kino_later", "kino_avail", "kino_wish", "kino_items", "kino_ui", "kino_recs", "kino_tmdb"):
            core.db.x(f"DELETE FROM {t}")
        W.dirs.members = {u: {"name": n, "avatar": None, "roles": [] if u == ME else [1], "user": n}
                          for u, n in ((ME, "Макс"), (OLIA, "Оля"), (TAI, "Тай"))}
        W.dirs.role_names = {1: W.KINOLOH_ROLE}                     # друзі пускаються в кінозал роллю
        W.dirs.owner = ME
        W.dirs.guild_name = "T"
        W.dirs.ts = time.time() + 10 ** 7
        core.db.x("INSERT INTO kino_ui(uid, pub) VALUES(?, 1)", (OLIA,))
        self.worker = AsyncMock(return_value={"voices": []})
        for target, name, value in ((W, "guild_id", lambda: GID), (kino, "worker", self.worker),
                                    (kino, "TMDB_TOKEN", ""), (kino, "JACKETT_URL", "http://jackett.invalid"),
                                    (kino, "JACKETT_KEY", "k"), (K, "spawn", lambda coro: coro.close()),
                                    (K, "via_tailnet", lambda request: True), (kinofun, "CHECK_GAP", 0)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def mock(self, target, name, value):
        p = patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)
        return value


class Web(Setup, unittest.TestCase):
    def setUp(self):
        self.prepare()

    def client(self, uid=ME, tv=False):
        c = TestClient(W.app, headers={"User-Agent": TV_UA if tv else "Mozilla/5.0"})
        c.cookies.set("vm_session", itsdangerous.TimestampSigner(W._secret_key()).sign(
            base64.b64encode(json.dumps({"uid": uid, "kcsrf": "tok"}).encode())).decode())
        return c

    def get(self, path, uid=ME, tv=False) -> str:
        r = self.client(uid, tv).get(path, follow_redirects=False)
        self.assertEqual(r.status_code, 200, path)
        return r.text

    def post(self, path, data, uid=ME):
        r = self.client(uid).post(path, data={"csrf": "tok", **data}, follow_redirects=False)
        self.assertEqual(r.status_code, 303, path)
        return r.headers["location"]

    @staticmethod
    def cards(html: str) -> dict:
        """назва → (посилання, стан) з карток списку."""
        out = {}
        for href, body in re.findall(r'<a class="kn-card" href="([^"]+)"[^>]*>(.*?)</a>', html, re.S):
            title = re.search(r'<span class="kn-cn">([^<]*)</span>', body).group(1)
            status = re.search(r'<span class="kn-fst[^"]*">([^<]*)</span>', body)
            out[title] = (href, status.group(1) if status else "")
        return out


class MigrationTests(Setup, unittest.TestCase):
    def setUp(self):
        self.prepare()

    def wish(self, uid, title, release, votes=(), state="open", poster=None, year=2024):
        return core.db.x("INSERT INTO kino_wish(guild_id, uid, title, year, release, ts, state, votes, poster) "
                         "VALUES(?,?,?,?,?,100,?,?,?)", (GID, uid, title, year, release, state, json.dumps(list(votes)), poster))

    def test_open_wishes_go_to_the_list_of_author_and_voters_once(self):
        a = self.wish(OLIA, "Дюна", "Дюна / Dune (2024) Ukr", votes=[OLIA, TAI],
                      poster="https://image.tmdb.org/t/p/w342/d.jpg")
        b = self.wish(TAI, "Серіал", "Серіал / Show (Сезон 1) Ukr", poster="http://evil/x.jpg")
        self.wish(ME, "Старе", "Old (2001) Ukr", state="done")
        self.assertEqual(kinofun.migrate_wishes(), 2)
        self.assertEqual([r["key"] for r in later(OLIA)], [f"w:{a}"])
        self.assertEqual([r["key"] for r in later(TAI)], sorted([f"w:{a}", f"w:{b}"]))
        self.assertEqual(later(ME), [])
        row = later(TAI, f"w:{a}")
        self.assertEqual((row["shared"], row["wait"], row["kind"], row["ts"]), (1, 0, "movie", 100))
        self.assertEqual(row["poster"], "https://image.tmdb.org/t/p/w342/d.jpg")
        self.assertEqual((later(TAI, f"w:{b}")["kind"], later(TAI, f"w:{b}")["poster"]), ("series", None))
        self.assertEqual({r["state"] for r in core.db.q("SELECT state FROM kino_wish")}, {"moved", "done"})
        self.assertEqual(kinofun.migrate_wishes(), 0)                       # ідемпотентно
        self.assertEqual(len(core.db.q("SELECT * FROM kino_later")), 3)

    def test_removed_film_is_not_brought_back(self):
        a = self.wish(OLIA, "Дюна", "Дюна (2024) Ukr")
        kinofun.migrate_wishes()
        kinorecs.later_remove(core.db, OLIA, f"w:{a}")
        kinofun.migrate_wishes()
        self.assertEqual(later(OLIA), [])


class AllListTests(Web):
    def seed(self):
        add_later(ME, "movie:1", "Мій фільм", tmdb=1)
        add_later(OLIA, "movie:2", "Олин фільм", tmdb=2)
        add_later(OLIA, "movie:1", "Мій фільм", tmdb=1)
        add_later(TAI, "movie:3", "Таємний фільм", tmdb=3)
        add_later(TAI, "w:9", "Спільний фільм", shared=1)

    def test_all_shows_mine_public_and_shared_but_not_private(self):
        self.seed()
        html = self.get("/kino/fav?t=all")
        self.assertEqual(set(self.cards(html)), {"Мій фільм", "Олин фільм", "Спільний фільм"})
        self.assertNotIn("Таємний фільм", html)
        wants = re.findall(r'<span class="kn-sr">У списку: </span>([^<]*)<', html)
        self.assertIn("ти, Оля", wants)
        self.assertIn("Тай", wants)                                        # лише біля спільного запису
        self.assertEqual(wants.count("Тай"), 1)
        order = re.findall(r'<span class="kn-cn">([^<]*)</span>', html)
        self.assertEqual(order[0], "Мій фільм")                             # хочуть двоє — вгорі
        self.assertEqual(html.count('class="kn-mini kn-mebtn"'), 2)         # «+ мені теж» — лише чужі
        self.assertNotIn("Таємний фільм", self.get("/kino/fav?t=all", tv=True))
        self.assertIn("Таємний фільм", self.get("/kino/fav?t=all", uid=TAI))

    def test_me_too_copies_only_visible_films(self):
        self.seed()
        self.post("/kino/later", {"key": "movie:3", "op": "add", "back": "/kino/fav?t=all"})
        self.assertEqual([r["key"] for r in later(ME)], ["movie:1"])        # закритий чужий — не дістати
        back = self.post("/kino/later", {"key": "movie:2", "op": "add", "back": "/kino/fav?t=all"})
        self.assertEqual(back, "/kino/fav?t=all")
        row = later(ME, "movie:2")
        self.assertEqual((row["title"], row["tmdb_id"], row["kind"], row["shared"]), ("Олин фільм", 2, "movie", 1))      # «+ мені теж» видно всім
        self.post("/kino/later", {"key": "w:9", "op": "add"})
        self.assertEqual(later(ME, "w:9")["title"], "Спільний фільм")

    def test_remove_drops_every_key_of_the_film(self):
        add_later(ME, "k7", "Мій фільм", tmdb=1, item_id=7)
        self.post("/kino/later", {"key": "movie:1", "kind": "movie", "tmdb_id": "1", "op": "del"})
        self.assertEqual(later(ME), [])

    def test_private_hint_and_toggle(self):
        add_later(ME, "movie:1", tmdb=1)
        self.assertNotIn("бачать усі", self.get("/kino/fav"))
        self.post("/kino/ui", {"v": "pub", "next": "/kino/fav"})
        self.assertIn("бачать усі", self.get("/kino/fav"))


class StatusTests(Web):
    def test_each_film_shows_its_state_and_leads_to_the_right_page(self):
        ready = add_item(11, "ready")
        busy = add_item(12, "downloading")
        add_later(ME, "movie:11", "Готовий", tmdb=11)
        add_later(ME, "movie:12", "Качається", tmdb=12)
        add_later(ME, "movie:13", "Є роздача", tmdb=13)
        add_later(ME, "movie:14", "Чекаємо", tmdb=14, wait=1)
        add_later(ME, "movie:15", "Новий", tmdb=15)
        kinorecs.save_avail(core.db, "movie:13", "found")
        kinorecs.save_avail(core.db, "movie:14", "none")
        for tv in (False, True):
            cards = self.cards(self.get("/kino/fav", tv=tv))
            self.assertEqual(cards["Готовий"], (f"/kino/{ready}", "можна дивитись"))
            self.assertEqual(cards["Качається"], (f"/kino/manage/{busy}", "качається"))
            self.assertEqual(cards["Є роздача"], ("/kino/t/movie/13", "є роздача"))
            self.assertEqual(cards["Чекаємо"], ("/kino/t/movie/14", "чекаємо роздачу"))
            self.assertEqual(cards["Новий"], ("/kino/t/movie/15", "перевіримо згодом"))
        # ТВ: «Прибрати» під карткою — лише де нема сторінки з кнопкою списку (поки качається, обидві ведуть у стан)
        shown = re.findall(r'class="kn-favx kn-favx-tv" data-tvconfirm="«([^»]+)» зникне', self.get("/kino/fav", tv=True))
        self.assertEqual(shown, ["Качається"])

    def test_film_without_tmdb_links_to_search(self):
        add_later(ME, "w:4", "Без бази & <b>", shared=1)
        html = self.get("/kino/fav")
        self.assertIn('href="/kino/find?q=%D0%91%D0%B5%D0%B7+', html)
        self.assertIn("Без бази &amp; &lt;b&gt;", html)


class TrelsTests(Web):
    def trels(self, q="Фільм 2024", **params):
        r = self.client().get("/kino/api/trels", params={"q": q, "y": 2024, "s": 1, **params})
        self.assertEqual(r.status_code, 200)
        return r.json()

    def search(self, result):
        return self.mock(K, "search_releases",
                         AsyncMock(side_effect=result) if isinstance(result, Exception) else AsyncMock(return_value=result))

    def test_ua_flag(self):
        self.search([rel()])
        data = self.trels()
        self.assertTrue(data["ua"])
        self.assertNotIn("У бажане", data["html"])
        self.assertNotIn("/kino/wish", data["html"])
        self.assertIn(">Качати</button>", data["html"])
        self.search([rel(ukr=0, voices=[]), rel(seeders=0, topic=2)])     # українська лише без сідів — не рахується
        self.assertFalse(self.trels()["ua"])
        self.search([rel("Інший (1999) Ukr", topic=3)])                    # не той рік
        self.assertFalse(self.trels()["ua"])
        self.search([])
        data = self.trels(l=1)                                             # на сторінці є кнопка «Повідомити»
        self.assertFalse(data["ua"])
        self.assertIn("бот напише, коли зʼявиться", data["html"])
        self.assertNotIn("бот напише", self.trels()["html"])               # кнопки нема (пошук, фільм уже в списку)

    def test_voices_from_toloka_page_count(self):
        self.search([rel(ukr=0, title="Film (2024) 1080p")])
        self.worker.return_value = {"voices": ["дубляж"]}
        self.assertTrue(self.trels()["ua"])

    def test_original_track_alone_is_not_ukrainian(self):
        """Воркер пише оригінальну доріжку порожнім рядком — voices == [""] не означає українську."""
        self.search([rel(ukr=0, title="Film (2024) 1080p", voices=[""])])
        self.worker.return_value = {"voices": [""]}
        self.assertFalse(self.trels()["ua"])

    def test_no_flag_when_unknown(self):
        self.search([rel(ukr=0, title="Film (2024) 1080p")])
        self.worker.side_effect = kino.KinoError("воркер мовчить")
        self.assertNotIn("ua", self.trels())                              # не прочитали описи — не знаємо
        self.search(kino.KinoError("Jackett лежить"))
        self.assertNotIn("ua", self.trels())
        self.search([rel()])
        self.assertNotIn("ua", self.trels(q="https://toloka.to/t123"))    # вставлене посилання


class FilmPageTests(Web):
    def setUp(self):
        super().setUp()
        basic = {"title": "Дюна", "original": "Dune", "year": 2024, "overview": "", "poster": None,
                 "countries": [], "seasons": None, "episodes": None}
        self.mock(kinonew, "tmdb_page_data", AsyncMock(return_value=(basic, None)))
        self.mock(kinonew, "seeds", AsyncMock(return_value=[]))

    def button(self, tv=False):
        html = self.get("/kino/t/movie/603", tv=tv)
        self.assertNotIn("У бажане", html)
        form = re.search(r'<form method="post" action="/kino/later"[^>]*>.*?</form>', html, re.S).group(0)
        shown = [re.sub(r"<[^>]+>", "", m.group(0)) for m in
                 re.finditer(r'<span class="kn-face [^"]*">.*?<span class="kn-lt-long">[^<]*</span>', form, re.S)]
        return form, shown

    def test_plain_add_then_waiting_states(self):
        form, shown = self.button()
        self.assertEqual(shown, ["У мій список"])
        self.assertIn('data-knlist="add"', form)
        self.assertIn('name="wait" value=""', form)
        self.assertRegex(form, r'<span class="kn-face kn-face-wait" hidden>')
        kinorecs.save_avail(core.db, "movie:603", "none")
        form, shown = self.button(tv=True)
        self.assertEqual(shown, ["Повідомити, коли зʼявиться"])
        self.assertIn('name="wait" value="1"', form)
        fields = dict(re.findall(r'name="(\w+)" value="([^"]*)"', form))
        self.post("/kino/later", fields)
        row = later(ME, "movie:603")
        self.assertEqual((row["title"], row["wait"], row["notified"], row["kind"], row["tmdb_id"]),
                         ("Дюна", 1, 0, "movie", 603))
        form, _ = self.button()
        self.assertIn("У списку · повідомимо", form)
        self.assertNotIn("data-knlist", form)
        self.post("/kino/later", dict(re.findall(r'name="(\w+)" value="([^"]*)"', form)))
        self.assertIsNone(later(ME, "movie:603"))

    def test_confirmation_shows_on_the_film_page(self):
        c = self.client()
        r = c.post("/kino/later", data={"csrf": "tok", "key": "movie:603", "kind": "movie", "tmdb_id": "603",
                                        "title": "Дюна", "op": "add", "wait": "1", "back": "/kino/t/movie/603"},
                   follow_redirects=True)
        self.assertIn("Бот напише в Discord, коли зʼявиться роздача.", r.text)

    def test_in_list_without_waiting(self):
        add_later(ME, "movie:603", "Дюна", tmdb=603)
        form, _ = self.button()
        self.assertIn("У моєму списку", form)
        self.assertNotIn("повідомимо", form)

    def test_release_seen_on_the_page_beats_an_old_none(self):
        kinorecs.save_avail(core.db, "movie:603", "none")                  # кілька годин тому роздачі не було
        self.post("/kino/later", {"key": "movie:603", "kind": "movie", "tmdb_id": "603", "title": "Дюна", "op": "add",
                                  "wait": "0"})                            # а сторінка щойно її показала
        self.assertIsNone(avail("movie:603"))
        self.assertEqual(later(ME, "movie:603")["wait"], 0)

    def test_form_without_op_toggles_a_film_listed_by_tmdb(self):
        iid = add_item(603)                                               # так перемикає smoke.py перед викладкою
        add_later(ME, "movie:603", "Дюна", tmdb=603)
        fields = {"key": f"k{iid}", "item_id": str(iid), "back": "/kino/fav"}
        self.post("/kino/later", dict(fields))
        self.assertEqual(later(ME), [])
        self.post("/kino/later", dict(fields))
        self.assertEqual([r["tmdb_id"] for r in later(ME)], [603])

    def test_wait_button_rechecks_a_film_that_was_found(self):
        kinorecs.save_avail(core.db, "movie:603", "found")
        self.post("/kino/later", {"key": "movie:603", "kind": "movie", "tmdb_id": "603", "title": "Дюна", "op": "add",
                                  "wait": "1"})
        self.assertIsNone(avail("movie:603"))
        self.assertEqual(later(ME, "movie:603")["wait"], 1)


class OldAddressTests(Web):
    def test_redirects(self):
        for path, want in (("/kino/wish", "/kino/fav?t=all"), ("/kino/wish?won=1&iid=5", "/kino/fav?t=all&won=1&iid=5"),
                           ("/kino/fav?t=wish", "/kino/fav?t=all"), ("/kino/fav?t=others", "/kino/fav?t=all"),
                           ("/kino/random", "/kino/fav?t=all#kroll"), ("/kino/later", "/kino/fav")):
            for tv in (False, True):
                r = self.client(tv=tv).get(path, follow_redirects=False)
                self.assertEqual((r.status_code, r.headers["location"]), (303, want), path)

    def test_old_wish_forms_change_nothing(self):
        core.db.x("INSERT INTO kino_wish(guild_id, uid, title, state) VALUES(?,?,?,'open')", (GID, OLIA, "Дюна"))
        wid = core.db.q("SELECT MAX(id) m FROM kino_wish")[0]["m"]
        for path in ("/kino/wish/add", f"/kino/wish/{wid}/del", f"/kino/wish/{wid}/vote"):
            self.assertEqual(self.post(path, {"pick": "1"}), "/kino/fav?t=all")
        self.assertEqual(core.db.q("SELECT state, votes FROM kino_wish")[0]["state"], "open")
        self.assertEqual(core.db.q("SELECT * FROM kino_later"), [])

    def test_no_wish_button_left(self):
        add_later(ME, "movie:1", tmdb=1)
        for tv in (False, True):
            for path in ("/kino/fav", "/kino/fav?t=all", "/kino/manage"):
                html = self.get(path, tv=tv)
                self.assertNotIn("У бажане", html, path)
                self.assertNotIn('action="/kino/wish/add"', html, path)
                self.assertNotIn("Спільне", html, path)


class RouletteTests(Web):
    def setUp(self):
        super().setUp()
        add_later(ME, "movie:1", "Є", tmdb=1)
        add_later(OLIA, "movie:1", "Є", tmdb=1)
        add_later(ME, "movie:2", "Ще чекає", tmdb=2, wait=1)
        kinorecs.save_avail(core.db, "movie:1", "found")
        self.iid = add_item(999, "downloading")                  # «щойно поставлений» запис
        self.add = self.mock(kino_engine, "add", AsyncMock(return_value=self.iid))
        self.mock(core, "fetch_torrent", AsyncMock(return_value=(b"d", None)))
        self.mock(kino_engine, "finish", AsyncMock())

    def test_pool_is_only_films_with_a_release(self):
        html = self.get("/kino/fav?t=all")
        names = json.loads(re.search(r'id="kreel" data-names="([^"]*)"', html).group(1).replace("&quot;", '"'))
        self.assertEqual(names, ["Є"])
        self.assertIn('action="/kino/wish/roll"', html)

    def test_roll_downloads_the_best_ukrainian_release(self):
        self.mock(K, "search_releases", AsyncMock(return_value=[
            rel("Є (2024) 1080p Eng", ukr=0, topic=1), rel("Є (2024) 1080p Ukr", topic=2),
            rel("Є (2024) 2160p Ukr", seeders=0, topic=3)]))
        self.assertEqual(self.post("/kino/wish/roll", {}), f"/kino/fav?t=all&won=1&iid={self.iid}")
        src = self.add.await_args.args[3]
        self.assertEqual(src["release"], "Є (2024) 1080p Ukr")
        self.assertEqual(src["src"], "https://toloka.to/t2")

    def test_roll_without_release_goes_back_to_waiting(self):
        self.mock(K, "search_releases", AsyncMock(return_value=[]))
        self.assertEqual(self.post("/kino/wish/roll", {}), "/kino/fav?t=all")
        self.add.assert_not_awaited()
        self.assertEqual(avail("movie:1")["state"], "none")

    def test_empty_pool(self):
        core.db.x("DELETE FROM kino_avail")
        self.assertEqual(self.post("/kino/wish/roll", {}), "/kino/fav?t=all")
        self.assertIn("Рулетка запрацює", self.get("/kino/fav?t=all"))


class CheckerTests(Setup, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prepare()
        self.found = []                     # що «знайде» Толока
        self.search = self.mock(K, "search_releases", AsyncMock(side_effect=lambda q: list(self.found)))
        self.dm = self.mock(kinofun, "send_dm", AsyncMock(return_value=True))
        self.mock(kinofun.asyncio, "sleep", AsyncMock())

    def age(self, hours=7):
        core.db.x("UPDATE kino_avail SET checked_ts=checked_ts-?", (hours * 3600,))

    async def test_none_then_found_sends_exactly_one_dm(self):
        add_later(ME, "movie:603", "Дюна_2", tmdb=603)
        await kinofun.avail_pass()
        self.assertEqual(avail("movie:603")["state"], "none")
        self.assertEqual(later(ME, "movie:603")["wait"], 1)
        self.dm.assert_not_awaited()
        await kinofun.avail_pass()                                        # раніше як за 6 год — не шукаємо
        self.assertEqual(self.search.await_count, 1)
        self.found = [rel("Дюна (2024) Ukr")]
        self.age()
        await kinofun.avail_pass()
        self.assertEqual(avail("movie:603")["state"], "found")
        self.dm.assert_awaited_once()
        uid, text = self.dm.await_args.args
        self.assertEqual(uid, ME)
        self.assertIn("🍿 **Дюна\\_2** (2024): на Толоці зʼявилась роздача з українською.", text)
        self.assertIn(f"<{W.WEB_URL}/kino/t/movie/603>", text)
        self.assertIn("-# Цей фільм у твоєму списку на сайті.", text)
        row = later(ME, "movie:603")
        self.assertEqual(row["wait"], 0)
        self.assertTrue(row["notified"])
        self.age()
        await kinofun.avail_pass()
        await kinofun.avail_pass()
        self.dm.assert_awaited_once()

    async def test_found_at_first_check_sends_nothing(self):
        add_later(ME, "movie:603", "Дюна", tmdb=603)
        self.found = [rel("Дюна (2024) Ukr")]
        await kinofun.avail_pass()
        self.assertEqual(avail("movie:603")["state"], "found")
        self.assertEqual(later(ME, "movie:603")["wait"], 0)
        self.age()
        await kinofun.avail_pass()
        self.assertEqual(self.search.await_count, 1)                        # знайдене вдруге не шукаємо
        self.dm.assert_not_awaited()

    async def test_films_that_fail_do_not_block_the_rest(self):
        for n in (1, 2, 3):
            add_later(ME, f"movie:{n}", f"Лихий {n}", tmdb=n)
        add_later(ME, "movie:603", "Дюна", tmdb=603)

        async def search(q):
            if q.startswith("Лихий"):
                raise kino.KinoError("сторінка не читається")
            return []
        self.search.side_effect = search
        await kinofun.avail_pass()
        await kinofun.avail_pass()                                        # невдалі — не раніше ніж за годину
        self.assertEqual(avail("movie:603")["state"], "none")
        self.assertEqual(sum(c.args[0].startswith("Лихий") for c in self.search.await_args_list), 3)

    async def test_search_error_changes_nothing(self):
        add_later(ME, "movie:603", "Дюна", tmdb=603)
        self.search.side_effect = kino.KinoError("Jackett лежить")
        await kinofun.avail_pass()
        self.assertIsNone(avail("movie:603")["state"])
        self.assertEqual(later(ME, "movie:603")["wait"], 0)
        kinorecs.save_avail(core.db, "movie:603", "none")
        core.db.x("UPDATE kino_later SET wait=1")
        self.age()
        await kinofun.avail_pass()
        self.assertEqual(avail("movie:603")["state"], "none")
        self.assertEqual(later(ME, "movie:603")["wait"], 1)
        self.dm.assert_not_awaited()

    async def test_three_failures_stop_the_pass(self):
        for i in range(5):
            add_later(ME, f"movie:{i}", tmdb=i + 1)
        self.search.side_effect = kino.KinoError("Jackett лежить")
        await kinofun.avail_pass()
        self.assertEqual(self.search.await_count, 3)

    async def test_without_jackett_nothing_is_marked_missing(self):
        add_later(ME, "movie:603", tmdb=603)
        self.mock(kino, "JACKETT_KEY", "")
        await kinofun.avail_pass()
        self.assertIsNone(avail("movie:603"))
        self.search.assert_not_awaited()

    async def test_waiting_film_that_is_now_in_the_library(self):
        add_later(ME, "movie:603", "Дюна", tmdb=603, wait=1)
        add_later(OLIA, "movie:603", "Дюна", tmdb=603)
        iid = add_item(603, "downloading")
        await kinofun.avail_pass()
        self.dm.assert_not_awaited()                                      # ще качається
        self.search.assert_not_awaited()
        core.db.x("UPDATE kino_items SET state='ready' WHERE id=?", (iid,))
        await kinofun.avail_pass()
        self.dm.assert_awaited_once()                                      # лише тому, хто чекав
        uid, text = self.dm.await_args.args
        self.assertEqual(uid, ME)
        self.assertIn("уже можна дивитись.", text)
        self.assertIn(f"/kino/{iid}>", text)

    async def test_dm_retries_only_temporary_failures(self):
        add_later(ME, "movie:1", tmdb=1, wait=1)
        add_later(OLIA, "movie:2", tmdb=2, wait=1)
        for f in ("movie:1", "movie:2"):
            kinorecs.save_avail(core.db, f, "found")
        self.dm.side_effect = lambda uid, text: None if uid == ME else False
        await kinofun.avail_pass()
        self.assertEqual((later(ME, "movie:1")["wait"], later(ME, "movie:1")["notified"]), (1, 0))
        self.assertEqual(later(OLIA, "movie:2")["wait"], 0)                 # закриті ЛС — більше не пробуємо
        self.dm.reset_mock(side_effect=True)
        self.dm.return_value = True
        await kinofun.avail_pass()
        self.dm.assert_awaited_once()
        self.assertEqual(self.dm.await_args.args[0], ME)

    async def test_migrated_wish_gets_its_tmdb_film(self):
        core.db.x("INSERT INTO kino_wish(guild_id, uid, title, year, release, ts, state, votes) "
                  "VALUES(?,?,'Дюна',2024,'Дюна (2024) Ukr',1,'open',?)", (GID, OLIA, json.dumps([ME])))
        add_later(ME, "movie:603", "Дюна", tmdb=603)
        self.mock(kino, "TMDB_TOKEN", "x")
        self.mock(kino, "tmdb_search", AsyncMock(return_value=[
            {"id": 1, "kind": "movie", "title": "Дюна: інша", "original": "", "year": 2024, "poster": None},
            {"id": 603, "kind": "movie", "title": "Дюна", "original": "Dune", "year": 2023,
             "poster": "https://image.tmdb.org/t/p/w342/d.jpg"}]))
        await kinofun.avail_pass()
        self.assertEqual([r["key"] for r in later(OLIA)], ["movie:603"])
        self.assertEqual([r["key"] for r in later(ME)], ["movie:603"])          # злито з моїм
        row = later(OLIA, "movie:603")
        self.assertEqual((row["tmdb_id"], row["shared"], row["poster"]),
                         (603, 1, "https://image.tmdb.org/t/p/w342/d.jpg"))
        self.assertEqual(later(ME, "movie:603")["shared"], 1)
        self.assertEqual(self.search.await_count, 1)                          # один фільм — один пошук
        self.assertEqual((later(ME, "movie:603")["wait"], later(OLIA, "movie:603")["wait"]), (1, 1))

    async def test_wish_merging_into_a_checked_film_still_waits(self):
        add_later(ME, "movie:603", "Дюна", tmdb=603)
        await kinofun.avail_pass()                                        # перевірено: нема
        core.db.x("INSERT INTO kino_wish(guild_id, uid, title, year, release, ts, state) "
                  "VALUES(?,?,'Дюна',2024,'Дюна (2024) Ukr',1,'open')", (GID, OLIA))
        self.mock(kino, "TMDB_TOKEN", "x")
        self.mock(kino, "tmdb_search", AsyncMock(return_value=[
            {"id": 603, "kind": "movie", "title": "Дюна", "original": "Dune", "year": 2024, "poster": None}]))
        await kinofun.avail_pass()
        self.assertEqual(self.search.await_count, 1)                        # щойно перевірений — не шукаємо вдруге
        self.assertEqual(later(OLIA, "movie:603")["wait"], 1)

    async def test_merging_into_an_already_notified_row_never_writes_again(self):
        add_later(ME, "movie:603", "Дюна", tmdb=603)
        core.db.x("UPDATE kino_later SET notified=5 WHERE uid=?", (ME,))     # ЛС про цей фільм уже була
        add_later(ME, "w:9", "Дюна", wait=1, shared=1)                       # з «Бажаного», чекав без TMDB
        self.mock(kino, "TMDB_TOKEN", "x")
        self.mock(kino, "tmdb_search", AsyncMock(return_value=[
            {"id": 603, "kind": "movie", "title": "Дюна", "original": "Dune", "year": 2024, "poster": None}]))
        self.found = [rel()]
        await kinofun.avail_pass()
        self.assertEqual([r["key"] for r in later(ME)], ["movie:603"])
        row = later(ME, "movie:603")
        self.assertEqual((row["wait"], row["shared"], row["notified"]), (0, 1, 5))
        self.dm.assert_not_awaited()

    async def test_film_already_in_the_library_never_starts_waiting(self):
        kinorecs.save_avail(core.db, "movie:603", "none")                   # колись не було
        add_item(603, "ready")
        add_later(ME, "movie:603", "Дюна", tmdb=603)
        await kinofun.avail_pass()
        self.assertEqual(later(ME, "movie:603")["wait"], 0)
        self.dm.assert_not_awaited()


class LoopTests(Setup, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prepare()
        self.mock(kinofun, "CHECK_FIRST", 0)
        self.mock(kinofun, "CHECK_EVERY", 0)

    async def test_one_task_per_site_and_registered_at_startup(self):
        self.assertIn(kinofun._start_avail_checker, W.app.router.on_startup)
        self.mock(kinofun, "CHECKER", {"task": None})
        await kinofun._start_avail_checker()
        task = kinofun.CHECKER["task"]
        await kinofun._start_avail_checker()
        self.assertIs(kinofun.CHECKER["task"], task)
        task.cancel()

    async def test_loop_survives_a_failed_pass(self):
        calls = []

        async def failing_pass():
            calls.append(1)
            if len(calls) == 3:
                raise asyncio.CancelledError                               # вийти з нескінченного циклу
            raise RuntimeError("тестовий збій")
        self.mock(kinofun, "avail_pass", failing_pass)
        with self.assertRaises(asyncio.CancelledError):
            await kinofun.avail_loop()
        self.assertEqual(len(calls), 3)


class DmTests(Setup, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prepare()
        self.mock(core, "TOKEN", "test-token")
        self.code = 200
        real = httpx.AsyncClient

        def handler(request):                                              # фальшивий Discord
            if request.url.path.endswith("/users/@me/channels"):
                return httpx.Response(self.code, json={"id": "9"})
            self.sent = json.loads(request.content)
            return httpx.Response(self.code, json={})
        self.mock(kinofun.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def status(self, code):
        self.code = code
        return await kinofun.send_dm(ME, "привіт @everyone")

    async def test_results(self):
        self.assertIs(await self.status(200), True)
        self.assertEqual(self.sent["allowed_mentions"], {"parse": []})
        self.assertIs(await self.status(403), False)
        self.assertIs(await self.status(429), None)
        self.assertIs(await self.status(500), None)


class PickTmdbTests(unittest.TestCase):
    def test_only_an_exact_title_of_the_same_kind(self):
        x = lambda i, title, year, kind="movie", original="": {"id": i, "title": title, "year": year, "kind": kind,
                                                               "original": original}
        pick = kinofun.pick_tmdb
        hits = [x(1, "Дюна 2", 2024), x(2, "Дюна", 2021), x(3, "Дюна", 1984), x(4, "Дюна", 2021, "series")]
        self.assertEqual(pick("Дюна", 2022, "movie", hits)["id"], 2)
        self.assertEqual(pick("дюна!", 1984, "movie", hits)["id"], 3)
        self.assertIsNone(pick("Дюна", 2010, "movie", hits))
        self.assertIsNone(pick("Дюна", None, "movie", hits))              # двоє однойменних без року
        self.assertEqual(pick("Дюна", 2026, "series", hits)["id"], 4)      # серіал: рік — сезону
        self.assertEqual(pick("Dune", 2021, "movie", [x(5, "Дюна", 2021, original="Dune")])["id"], 5)


if __name__ == "__main__":
    unittest.main()
