"""«Що видалити?»: релізи назви, пункт у «⋯», видалення одного релізу чи всього. Тимчасова база, qBittorrent і воркер — фальшиві."""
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
TMP = tempfile.mkdtemp(prefix="vm-del-")
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")          # схему створює bot.py при імпорті
os.environ["GUILD_ID"] = "5000"
DATA_EXISTED = (ROOT / "data").is_dir()

import itsdangerous  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import bot as core  # noqa: E402
import kino  # noqa: E402
import kino_engine  # noqa: E402
import kinoweb as K  # noqa: E402
import kinonew  # noqa: E402
import web as W  # noqa: E402

OWNER, LIMITED = 1001, 1003                                  # власник (повний доступ) і «Кінолох»
GB = 2 ** 30


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)
    if not DATA_EXISTED:
        shutil.rmtree(ROOT / "data", ignore_errors=True)


def item(title="Фільм", kind="movie", tmdb=7, state="ready", h=None, grp=None, size=8 * GB, by=OWNER, width=1920,
         release="", guild=5000, files=1, season=1, srcs=None):
    srcs = srcs if srcs is not None else [f"X.S{season:02d}E{i + 1:02d}.mkv" for i in range(files)]
    fs = [{"n": i, "src": src, "duration": 3000, "width": width, "height": width * 9 // 16}
          for i, src in enumerate(srcs)]
    core.db.x("INSERT INTO kino_items(guild_id, title, year, kind, tmdb_id, state, hash, grp, size, added_by, release, "
              "meta, ts, ready_ts) VALUES(?,?,2020,?,?,?,?,?,?,?,?,?,1,1)",
              (guild, title, kind, tmdb, state, h, grp, size, by, release, json.dumps({"files": fs})))
    return core.db.q("SELECT MAX(id) m FROM kino_items")[0]["m"]


def row(iid):
    return core.db.q("SELECT * FROM kino_items WHERE id=?", (iid,))[0]


def states(*ids):
    return [row(i)["state"] for i in ids]


class Base(unittest.TestCase):
    def setUp(self):
        for t in ("kino_items", "kino_watch"):
            core.db.x(f"DELETE FROM {t}")
        core.db.x("DELETE FROM meta WHERE key LIKE 'kinoclean:%'")
        W.dirs.members = {OWNER: {"name": "owner", "avatar": None, "roles": [], "user": "owner"},
                          LIMITED: {"name": "loh", "avatar": None, "roles": [1], "user": "loh"}}
        W.dirs.role_names = {1: W.KINOLOH_ROLE}
        W.dirs.owner = OWNER
        W.dirs.guild_name = "T"
        W.dirs.ts = time.time() + 10 ** 7
        self.qbit = SimpleNamespace(delete=AsyncMock(), all=AsyncMock(return_value=[]), by_tag=AsyncMock(return_value=None))
        for target, name, value in ((kino_engine, "qbit", lambda: self.qbit), (kino, "worker", AsyncMock(return_value={})),
                                    (K, "spawn", lambda coro: coro.close())):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def client(self, uid=OWNER):
        c = TestClient(W.app, headers={"User-Agent": "Mozilla/5.0"})
        c.cookies.set("vm_session", itsdangerous.TimestampSigner(W._secret_key()).sign(
            base64.b64encode(json.dumps({"uid": uid, "kcsrf": "tok"}).encode())).decode())
        return c

    def releases(self, iid, uid=OWNER):
        K.VIEWER.set(uid)
        return kinonew.title_releases(row(iid))

    def entry(self, iid, uid=OWNER):
        K.VIEWER.set(uid)
        return kinonew.delete_entry(row(iid), "tok")

    def delete(self, iid, what, uid=OWNER, csrf="tok", c=None, seen=None):
        c = c or self.client(uid)
        data = {"csrf": csrf, "what": str(what)}
        if what == "all":                                   # як на сторінці: записи, що були на ній
            if seen is None:
                K.VIEWER.set(uid)
                seen = [x["id"] for r in kinonew.title_releases(row(iid)) for x in r["rows"]]
            data["seen"] = ",".join(map(str, seen))
        return c.post(f"/kino/{iid}/delete", data=data, follow_redirects=False)


class GroupingTests(Base):
    def test_labels_match_film_page_and_other_states_follow_the_numbered(self):
        a = item(h="a", size=int(20.3 * GB), width=3840, release="Film 2160p")
        bad = item(h="bad", state="error", size=int(4 * GB), release="Film 720p")
        b = item(h="b", size=int(8.7 * GB), release="Film 1080p")
        rels = self.releases(b)
        self.assertEqual([r["label"] for r in rels],
                         ["Версія 1: 4K · 20,3 ГБ", "Версія 2: 1080p · 8,7 ГБ", "1080p · 4,0 ГБ"])
        self.assertEqual([r["status"] for r in rels], ["", "", "Помилка"])
        self.assertEqual([r["current"] for r in rels], [False, True, False])
        self.assertEqual([r["rows"][0]["id"] for r in rels], [a, b, bad])
        page = kinonew.film_versions(row(b))
        for r in rels[:2]:
            self.assertIn(r["label"], page)

    def test_series_chain_is_one_release_with_all_its_records(self):
        first = item("Шоу", "series", tmdb=9, h="H", release="Show Сезон 1")
        auto = item("Шоу", "series", tmdb=9, h="H2", grp="H", state="downloading", release="Show Сезон 1 (1-9)")
        season2 = item("Шоу", "series", tmdb=9, h="S", release="Show Сезон 2", size=3 * GB, season=2)
        rels = self.releases(season2)
        self.assertEqual([[x["id"] for x in r["rows"]] for r in rels], [[first, auto], [season2]])
        self.assertEqual([r["label"] for r in rels], ["Сезон 1: 1080p · 16,0 ГБ", "Сезон 2: 1080p · 3,0 ГБ"])
        self.assertEqual(rels[0]["status"], "Докачуються серії")

    def test_other_titles_and_guilds_stay_out(self):
        a = item(h="a")
        item(h="b", tmdb=8)
        item("Інше", "series", tmdb=7, h="c")
        item(h="d", guild=2)
        item(h="e", state="removed")
        self.assertEqual([[x["id"] for x in r["rows"]] for r in self.releases(a)], [[a]])

    def test_same_torrent_other_film_is_left_alone(self):
        mine = item("Фільм", tmdb=7, h="PACK")
        other = item("Інший", tmdb=8, h="PACK")                      # збірка: два фільми з однієї роздачі
        self.assertEqual([[x["id"] for x in r["rows"]] for r in self.releases(mine)], [[mine]])
        self.assertIn(f'action="/kino/manage/{mine}/delete"', self.entry(mine))
        self.delete(mine, mine)
        self.assertEqual(states(mine, other), ["removed", "ready"])

    def test_unknown_series_does_not_pull_two_different_tmdb_series(self):
        mine = item("Шерлок", "series", tmdb=None, h="m")
        item("Шерлок", "series", tmdb=1, h="x")
        item("Шерлок", "series", tmdb=2, h="y")
        self.assertEqual([[x["id"] for x in r["rows"]] for r in self.releases(mine)], [[mine]])


class MenuTests(Base):
    def test_single_record_keeps_the_old_button(self):
        a = item(h="a")
        html = self.entry(a)
        self.assertIn(f'action="/kino/manage/{a}/delete"', html)
        self.assertIn('data-confirm="Видалити «Фільм» з кінозалу? Файли зітруться."', html)

    def test_several_releases_open_the_chooser(self):
        a = item(h="a")
        item(h="b")
        html = self.entry(a)
        self.assertIn(f'href="/kino/{a}/delete"', html)
        self.assertNotIn("<form", html)

    def test_one_release_of_several_records_deletes_them_all(self):
        first = item("Шоу", "series", tmdb=9, h="H")
        auto = item("Шоу", "series", tmdb=9, h="H2", grp="H")
        html = self.entry(first)
        self.assertIn(f'action="/kino/{first}/delete"', html)
        self.assertIn(f'name="what" value="{first}"', html)
        self.assertIn('data-confirm="Видалити з кінозалу всі серії «Шоу»? Файли зітруться."', html)
        later = item("Шоу", "series", tmdb=9, h="NEW", release="Show Сезон 2", season=2)   # додали, поки сторінка була відкрита
        self.delete(first, first)
        self.assertEqual(states(first, auto, later), ["removed", "removed", "ready"])

    def test_series_switcher_still_labels_seasons_or_versions(self):
        one = item("Шоу", "series", tmdb=9, h="1", release="Show Сезон 1")
        two = item("Шоу", "series", tmdb=9, h="2", release="Show Сезон 2", season=2)
        html = kinonew.series_parts(row(two))
        self.assertIn(">Сезони<", html)
        self.assertIn(f'href="/kino/{one}" title="Show Сезон 1">Сезон 1</a>', html)
        self.assertIn('aria-current="page" title="Show Сезон 2">Сезон 2</span>', html)
        item("Шоу", "series", tmdb=9, h="3", release="Show Сезон 2 WEB", season=2)
        html = kinonew.series_parts(row(two))
        self.assertIn(">Інші версії<", html)
        self.assertIn(">Версія 3</a>", html)

    def test_limited_role_sees_entry_only_when_something_is_his(self):
        a = item(h="a")
        item(h="b")
        self.assertEqual(self.entry(a, LIMITED), "")
        item(h="c", state="downloading", by=LIMITED)
        self.assertIn(f'href="/kino/{a}/delete"', self.entry(a, LIMITED))

    def test_film_page_renders_the_entry(self):
        a = item(h="a")
        item(h="b")
        page = self.client().get(f"/kino/{a}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'href="/kino/{a}/delete"', page.text)
        self.assertNotIn(f'action="/kino/manage/{a}/delete"', page.text)


class PageTests(Base):
    def test_chooser_lists_every_release_and_delete_all(self):
        a = item(h="a", size=int(20.3 * GB), width=3840, release="Film <2160p>")
        b = item(h="b", size=int(8.7 * GB))
        page = self.client().get(f"/kino/{a}/delete")
        self.assertEqual(page.status_code, 200)
        for text in ("Що видалити?", "Версія 1: 4K · 20,3 ГБ", "Версія 2: 1080p · 8,7 ГБ", "Зараз відкрито",
                     "Видалити все (2 роздачі · 29,0 ГБ)", "Скасувати", f'href="/kino/{a}"', f'value="{b}"',
                     "Film &lt;2160p&gt;", "Кожен рядок — окрема роздача.", 'aria-label="Видалити: Версія 2: 1080p · 8,7 ГБ"',
                     "Видалити з кінозалу лише одну роздачу «Фільм» (Версія 2: 1080p · 8,7 ГБ)? Інші лишаться. Файли зітруться.",
                     "Видалити «Фільм» з кінозалу повністю — усі 2 роздачі (29,0 ГБ)? Файли зітруться.",
                     f'name="seen" value="{a},{b}"'):
            self.assertIn(text, page.text)
        self.assertEqual(len(re.findall(r'<form method="post" action="/kino/\d+/delete" class="k-del"', page.text)), 3)

    def test_nothing_left_is_404(self):
        a = item(h="a", state="removed")
        self.assertEqual(self.client().get(f"/kino/{a}/delete").status_code, 404)
        self.assertEqual(self.client().get("/kino/999999/delete").status_code, 404)

    def test_limited_role_gets_only_his_button(self):
        a = item(h="a")
        item(h="b")
        own = item(h="c", state="downloading", by=LIMITED)
        page = self.client(LIMITED).get(f"/kino/{a}/delete").text
        self.assertEqual(re.findall(r'name="what" value="(\w+)"', page), [str(own)])
        self.assertNotIn("Видалити все", page)
        self.assertIn("лише додане тобою й ще не готове", page)


class PostTests(Base):
    def test_delete_one_release_goes_to_the_remaining_one(self):
        a = item(h="a")
        b = item(h="b")
        c = self.client()
        r = self.delete(a, a, c=c)
        self.assertEqual((r.status_code, r.headers["location"]), (303, f"/kino/{b}"))
        self.assertEqual(states(a, b), ["removed", "ready"])
        self.qbit.delete.assert_awaited_once_with("a", files=True)
        self.assertIn("🗑️ Видалено одну роздачу «Фільм» (1080p · 8,0 ГБ). Інші лишилися.", c.get(f"/kino/{b}").text)

    def test_delete_other_release_stays_on_the_open_one(self):
        a = item(h="a")
        b = item(h="b")
        self.assertEqual(self.delete(a, b).headers["location"], f"/kino/{a}")
        self.assertEqual(states(a, b), ["ready", "removed"])

    def test_remaining_not_ready_goes_to_manage(self):
        a = item(h="a")
        b = item(h="b", state="downloading")
        self.assertEqual(self.delete(a, a).headers["location"], f"/kino/manage/{b}")

    def test_delete_all_leaves_other_titles(self):
        a = item(h="a")
        b = item(h="b")
        bad = item(h="bad", state="error")
        other = item(h="o", tmdb=8)
        c = self.client()
        r = self.delete(a, "all", c=c)
        self.assertEqual(r.headers["location"], "/kino")
        self.assertEqual(states(a, b, bad, other), ["removed", "removed", "removed", "ready"])
        self.assertIn("🗑️ Видалено «Фільм» повністю — 3 роздачі.", c.get("/kino").text)

    def test_series_release_removes_every_record_of_the_group(self):
        first = item("Шоу", "series", tmdb=9, h="H")
        auto = item("Шоу", "series", tmdb=9, h="H2", grp="H", state="processing")
        season2 = item("Шоу", "series", tmdb=9, h="S", release="Show Сезон 2", season=2)
        self.assertEqual(self.delete(first, auto).headers["location"], f"/kino/{season2}")
        self.assertEqual(states(first, auto, season2), ["removed", "removed", "ready"])
        self.assertEqual(sorted(c.args[0] for c in self.qbit.delete.await_args_list), ["H", "H2"])

    def test_shared_torrent_of_a_group_is_deleted_once(self):
        first = item("Шоу", "series", tmdb=9, h="H")
        second = item("Шоу", "series", tmdb=9, h="H")
        core.db.x("UPDATE kino_items SET seeding=1 WHERE id IN (?,?)", (first, second))
        self.assertEqual(self.delete(first, "all").headers["location"], "/kino")
        self.assertEqual(states(first, second), ["removed", "removed"])
        self.qbit.delete.assert_awaited_once_with("H", files=True)

    def test_dead_services_are_waited_for_once_and_retried_later(self):
        ids = [item("Шоу", "series", tmdb=9, h=f"H{i}", grp="G") for i in range(3)]
        self.qbit.delete.side_effect = kino_engine.httpx.ConnectError("down")
        kino.worker.side_effect = kino_engine.httpx.ConnectError("down")
        self.assertEqual(self.delete(ids[0], "all").headers["location"], "/kino")
        self.assertEqual(states(*ids), ["removed"] * 3)
        self.assertEqual((self.qbit.delete.await_count, kino.worker.await_count), (1, 1))
        for i in ids:                                        # файли приберуться пізніше — позначки на місці
            todo = json.loads(core.db.meta(f"kinoclean:{i}"))
            self.assertTrue(todo["torrent"] and todo["worker"])

    def test_foreign_id_does_nothing(self):
        a = item(h="a")
        b = item(h="b")
        other = item(h="o", tmdb=8)
        far = item(h="f", guild=2)
        for what in (other, far, 999999, "x", ""):
            r = self.delete(a, what)
            self.assertEqual(r.status_code, 303, what)
        self.assertEqual(states(a, b, other, far), ["ready"] * 4)
        self.qbit.delete.assert_not_awaited()

    def test_bad_csrf_does_nothing(self):
        a = item(h="a")
        b = item(h="b")
        self.delete(a, "all", csrf="nope")
        self.assertEqual(states(a, b), ["ready", "ready"])

    def test_repeated_post_is_harmless(self):
        a = item(h="a")
        b = item(h="b")
        self.delete(a, a)
        self.delete(a, a)
        self.assertEqual(states(a, b), ["removed", "ready"])
        self.assertEqual(self.delete(a, "all").headers["location"], "/kino")
        self.assertEqual(self.delete(a, "all").headers["location"], "/kino")

    def test_limited_role_cannot_delete_ready_or_all(self):
        a = item(h="a")
        b = item(h="b", by=LIMITED)
        own = item(h="c", state="downloading", by=LIMITED)
        for what in (a, b, "all"):
            c = self.client(LIMITED)
            self.delete(a, what, c=c)
            self.assertIn(K.NO_DELETE, c.get(f"/kino/{a}").text, what)
        self.assertEqual(states(a, b, own), ["ready", "ready", "downloading"])
        self.qbit.delete.assert_not_awaited()
        self.assertEqual(self.delete(a, own, LIMITED).headers["location"], f"/kino/{a}")
        self.assertEqual(states(a, b, own), ["ready", "ready", "removed"])

    def test_limited_role_cannot_delete_group_with_a_foreign_record(self):
        mine = item("Шоу", "series", tmdb=9, h="H", state="downloading", by=LIMITED)
        his = item("Шоу", "series", tmdb=9, h="H", state="downloading")
        self.delete(mine, mine, LIMITED)
        self.assertEqual(states(mine, his), ["downloading", "downloading"])


class SeasonTests(Base):
    def test_pack_of_seasons_is_not_called_season_one(self):
        pack = item("Шоу", "series", tmdb=9, h="P", release="Show Сезони 1-3",
                    srcs=["Show/S01/e01.mkv", "Show/S02/e01.mkv", "Show/S03/e01.mkv"])
        four = item("Шоу", "series", tmdb=9, h="F", release="Show Сезон 4", season=4)
        rels = self.releases(four)
        self.assertEqual([r["label"].split(":")[0] for r in rels], ["Сезони 1–3", "Сезон 4"])
        self.assertIn(">Сезони 1–3</a>", kinonew.series_parts(row(four)))
        self.assertIn("(Сезони 1–3: 1080p · 8,0 ГБ)? Інші лишаться.", self.client().get(f"/kino/{four}/delete").text)
        self.assertEqual(kinonew.delete_confirm(row(pack)), "Видалити «Шоу» (сезони 1–3) з кінозалу? Файли зітруться.")

    def test_same_season_twice_keeps_version_numbers_and_shows_the_season(self):
        a = item("Шоу", "series", tmdb=9, h="1")
        item("Шоу", "series", tmdb=9, h="2")
        self.assertEqual([r["label"].split(":")[0] for r in self.releases(a)],
                         ["Версія 1 · Сезон 1", "Версія 2 · Сезон 1"])

    def test_downloading_record_takes_seasons_from_chosen_files(self):
        a = item("Шоу", "series", tmdb=9, h="H")
        got = item("Шоу", "series", tmdb=9, h="H2", grp="H", state="downloading", srcs=[])
        core.db.x("UPDATE kino_items SET files=? WHERE id=?", (json.dumps([{"name": "Show.S05E01.mkv"}]), got))
        self.assertEqual(self.releases(a)[0]["label"].split(":")[0], "Сезони 1, 5")

    def test_seasons_from_release_name_while_there_are_no_files(self):
        for name, want in (("Show Сезони 1-3 WEB", [1, 2, 3]), ("Show S01-S03", [1, 2, 3]), ("Show Seasons 2-3", [2, 3]),
                           ("Шоу (Сезон 2, серії 1-10)", [2]), ("Шоу Сезон 1 - 10 серій", [1]), ("Show S02E05", []),
                           ("Show 2160p", [])):
            iid = item("Шоу", "series", tmdb=9, state="meta", srcs=[], release=name)
            self.assertEqual(kinonew.release_seasons([row(iid)]), want, name)

    def test_season_in_title_does_not_narrow_the_confirm(self):
        a = item("Шоу (Сезон 3)", "series", tmdb=9, h="H", season=3)
        item("Шоу (Сезон 2)", "series", tmdb=9, h="J", season=2)
        page = self.client().get(f"/kino/{a}/delete").text
        self.assertIn("Видалити «Шоу» з кінозалу повністю — усі 2 роздачі", page)


class GuardTests(Base):
    def hidden_seen(self, page):
        return re.search(r'name="seen" value="([\d,]+)"', page).group(1).split(",")

    def test_delete_all_refuses_when_a_release_was_added_meanwhile(self):
        a = item(h="a")
        b = item(h="b")
        c = self.client()
        seen = self.hidden_seen(c.get(f"/kino/{a}/delete").text)
        new = item(h="new")                                          # друг додав, поки сторінка була відкрита
        r = self.delete(a, "all", c=c, seen=seen)
        self.assertEqual(r.headers["location"], f"/kino/{a}/delete")
        self.assertEqual(states(a, b, new), ["ready"] * 3)
        self.assertIn("Тим часом додали ще одну роздачу", c.get(f"/kino/{a}/delete").text)
        self.qbit.delete.assert_not_awaited()

    def test_new_episode_record_of_a_listed_release_goes_with_it(self):
        first = item("Шоу", "series", tmdb=9, h="H")
        second = item("Шоу", "series", tmdb=9, h="S", season=2)
        c = self.client()
        seen = self.hidden_seen(c.get(f"/kino/{first}/delete").text)
        auto = item("Шоу", "series", tmdb=9, h="H2", grp="H", state="downloading")
        self.assertEqual(self.delete(first, "all", c=c, seen=seen).headers["location"], "/kino")
        self.assertEqual(states(first, second, auto), ["removed"] * 3)

    def test_already_removed_release_says_so(self):
        a = item(h="a")
        b = item(h="b")
        c = self.client()
        self.delete(a, b, c=c)
        self.assertEqual(self.delete(a, b, c=c).headers["location"], f"/kino/{a}/delete")
        self.assertIn("Цю роздачу вже прибрали.", c.get(f"/kino/{a}/delete").text)

    def test_tv_has_no_delete_page(self):
        a = item(h="a")
        item(h="b")
        c = self.client()
        c.headers["User-Agent"] = "Mozilla/5.0 (Linux; Android 9) KinoTV/1 v20 TV"
        r = c.get(f"/kino/{a}/delete", follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (303, f"/kino/{a}"))


if __name__ == "__main__":
    unittest.main()
