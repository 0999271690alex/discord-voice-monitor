"""Повільний шлях (публічний Funnel): замість 4K ведемо на легшу версію того самого фільму. Тимчасова база,
воркер і TMDB — фальшиві; справжні маршрути сайту."""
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
TMP = tempfile.mkdtemp(prefix="vm-slow-")
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")          # схему створює bot.py при імпорті
os.environ["GUILD_ID"] = "5000"
DATA_EXISTED = (ROOT / "data").is_dir()

import itsdangerous  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import bot as core  # noqa: E402
import kino  # noqa: E402
import kinoweb as K  # noqa: E402
import kinonew  # noqa: E402
import kinotmdb  # noqa: E402
import web as W  # noqa: E402

OWNER, GB, DUR = 1001, 2 ** 30, 7200
TV_UA = "Mozilla/5.0 (Linux; Android 9) AppleWebKit/537.36 KinoTV/1 v15 TV"
FUNNEL = {"Tailscale-Funnel-Request": "?1"}                  # так позначає запити публічний вхід


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)
    if not DATA_EXISTED:
        shutil.rmtree(ROOT / "data", ignore_errors=True)


def item(width, size=8 * GB, dur=DUR, kind="movie", tmdb=7, state="ready", files=1, guild=5000, release=""):
    fs = [{"n": i, "src": f"X.S01E{i + 1:02d}.mkv", "duration": dur, "width": width, "height": width * 9 // 16}
          for i in range(files)]
    core.db.x("INSERT INTO kino_items(guild_id, title, year, kind, tmdb_id, state, size, added_by, release, meta, ts, "
              "ready_ts) VALUES(?,'Фільм',2020,?,?,?,?,?,?,?,1,1)",
              (guild, kind, tmdb, state, size, OWNER, release, json.dumps({"files": fs})))
    return core.db.q("SELECT MAX(id) m FROM kino_items")[0]["m"]


def watch(iid, pos, ts=None):
    core.db.x("INSERT OR REPLACE INTO kino_watch(uid, item_id, n, pos, dur, ts) VALUES(?,?,0,?,?,?)",
              (OWNER, iid, pos, DUR, ts or int(time.time())))


class Base(unittest.TestCase):
    def setUp(self):
        for t in ("kino_items", "kino_watch", "kino_hidden"):
            core.db.x(f"DELETE FROM {t}")
        core.db.x("DELETE FROM meta WHERE key LIKE 'allow4k:%'")
        K.rooms.clear()
        W.dirs.members = {OWNER: {"name": "owner", "avatar": None, "roles": [9], "user": "owner"}}
        W.dirs.role_names = {9: "Бох"}                      # роль «Локалки» — для перевірки домашньої мережі
        W.dirs.owner = OWNER
        W.dirs.guild_name = "T"
        W.dirs.ts = time.time() + 10 ** 7
        for target, name, value in ((kino, "worker", AsyncMock(return_value={})), (K, "spawn", lambda coro: coro.close()),
                                    (kinotmdb, "info", AsyncMock(return_value=None)),
                                    (kinotmdb, "collection", AsyncMock(return_value=([], False)))):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def client(self, path="funnel", tv=False):
        ip = {"funnel": "127.0.0.1", "tailnet": "100.100.1.2", "lan": "192.168.1.50"}[path]
        headers = {"User-Agent": TV_UA if tv else "Mozilla/5.0"}
        if path == "funnel":
            headers.update(FUNNEL)
        c = TestClient(W.app, headers=headers, client=(ip, 50000), follow_redirects=False)
        lan = path == "lan"                                  # з домашньої мережі — окрема сесія з іншим ключем
        signer = itsdangerous.TimestampSigner(W._LAN_KEY.hex() if lan else W._secret_key())
        c.cookies.set("vm_lan" if lan else "vm_session", signer.sign(
            base64.b64encode(json.dumps({"uid": OWNER}).encode())).decode())
        return c

    def pair(self):
        """4K доданий першим (менший id — під ним прогрес і кімната), поруч 1080p тієї ж тривалості."""
        return item(3840, size=20 * GB), item(1920, size=8 * GB, dur=DUR + 1)


class RedirectTests(Base):
    def test_slow_visitor_goes_to_1080p_and_query_is_kept(self):
        big, small = self.pair()
        for url, want in ((f"/kino/{big}", f"/kino/{small}"), (f"/kino/{big}?n=0", f"/kino/{small}?n=0"),
                          (f"/kino/{big}?n=0&next_room=1", f"/kino/{small}?n=0&next_room=1")):
            r = self.client().get(url)
            self.assertEqual((r.status_code, r.headers["location"]), (302, want), url)
            self.assertEqual(r.headers["cache-control"], "no-store")
        r = self.client(tv=True).get(f"/kino/{big}")          # ТВ-програма поза домом
        self.assertEqual((r.status_code, r.headers["location"]), (302, f"/kino/{small}"))
        page = self.client().get(f"/kino/{small}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'data-iid="{small}"', page.text)
        self.assertNotIn("найпевніше, гальмуватиме", page.text)

    def test_app_at_home_keeps_4k_even_through_funnel(self):
        big, small = self.pair()
        with patch.object(K, "HOME_NETS", K.netcheck_keys('{"GlobalV4": "127.0.0.1:41641", "GlobalV6": ""}')):
            r = self.client(tv=True).get(f"/kino/{big}")         # відео програма вдома бере з локальної мережі
            self.assertEqual(r.status_code, 200)
            self.assertIn(f'data-iid="{big}"', r.text)
            r = self.client().get(f"/kino/{big}")                # а браузер вдома тягне відео тим самим Funnel
            self.assertEqual((r.status_code, r.headers["location"]), (302, f"/kino/{small}"))

    def test_netcheck_report_gives_home_addresses(self):
        report = '{"GlobalV4": "203.0.113.7:41641", "GlobalV6": "[2001:db8:1:2:3:4:5:6]:53"}'
        self.assertEqual(K.netcheck_keys(report), {"203.0.113.7", "2001:db8:1:2::/64"})
        self.assertEqual(K.netcheck_keys('{"GlobalV4": "", "GlobalV6": ""}'), set())

    def test_tailscale_and_lan_are_unchanged(self):
        big, _ = self.pair()
        core.db.set_meta(f"allow4k:{big}", "1")
        for path in ("tailnet", "lan"):
            r = self.client(path).get(f"/kino/{big}")
            self.assertEqual(r.status_code, 200, path)
            self.assertIn(f'data-iid="{big}"', r.text)
            self.assertIn("натисни «VLC» вище", r.text)        # стара примітка про 4K — як була
            self.assertNotIn("найпевніше, гальмуватиме", r.text)  # нової примітки тут нема

    def test_explicit_choice_opens_4k_with_one_warning(self):
        big, small = self.pair()
        core.db.set_meta(f"allow4k:{big}", "1")
        r = self.client().get(f"/kino/{big}?exact=1")
        self.assertEqual(r.status_code, 200)
        self.assertIn(f'data-iid="{big}"', r.text)
        self.assertEqual(r.text.count("найпевніше, гальмуватиме"), 1)
        self.assertNotIn("Це 4K", r.text)
        self.assertIn(f'<a href="/kino/{small}">Дивитись&nbsp;у&nbsp;1080p</a>', r.text)
        self.assertNotIn("натисни «VLC» вище", r.text)

    def test_coming_back_from_the_same_page_keeps_4k(self):
        big, small = self.pair()
        c = self.client()
        for ref in (f"http://testserver/kino/{big}?exact=1", f"http://testserver/kino/{big}",
                    f"http://testserver/kino/{big}/releases"):
            self.assertEqual(c.get(f"/kino/{big}", headers={"Referer": ref}).status_code, 200, ref)
        for ref in ("http://testserver/kino", f"http://testserver/kino/{small}", f"http://testserver/kino/{big}0",
                    "https://discord.com/"):
            self.assertEqual(c.get(f"/kino/{big}", headers={"Referer": ref}).status_code, 302, ref)

    def test_nothing_lighter_means_no_redirect_and_the_old_note(self):
        cases = {"only 4K": [item(3840)],
                 "other cut": [item(3840, tmdb=8), item(1920, tmdb=8, dur=DUR + 300)],
                 "not ready": [item(3840, tmdb=9), item(1920, tmdb=9, state="processing")],
                 "other guild": [item(3840, tmdb=10), item(1920, tmdb=10, guild=2)],
                 "heavier 1080p remux": [item(3840, tmdb=11, size=12 * GB), item(1920, tmdb=11, size=30 * GB)],
                 "no tmdb": [item(3840, tmdb=None), item(1920, tmdb=None)]}
        for name, ids in cases.items():
            core.db.set_meta(f"allow4k:{ids[0]}", "1")
            r = self.client().get(f"/kino/{ids[0]}")
            self.assertEqual(r.status_code, 200, name)
            self.assertIn("натисни «VLC» вище", r.text, name)
            self.assertNotIn("найпевніше, гальмуватиме", r.text, name)

    def test_series_is_never_redirected(self):
        a = item(3840, kind="series", files=3)
        item(1920, kind="series", files=3)
        self.assertEqual(self.client().get(f"/kino/{a}").status_code, 200)

    def test_prefers_1080p_then_the_smallest(self):
        big = item(3840, size=30 * GB)
        item(1280, size=3 * GB)
        item(2560, size=12 * GB)
        item(1920, size=16 * GB)
        light = item(1920, size=9 * GB)
        r = self.client().get(f"/kino/{big}")
        self.assertEqual(r.headers["location"], f"/kino/{light}")

    def test_without_1080p_takes_the_lighter_one(self):
        big = item(3840, size=30 * GB)
        item(2560, size=12 * GB)
        hd = item(1280, size=3 * GB)
        self.assertEqual(self.client().get(f"/kino/{big}").headers["location"], f"/kino/{hd}")

    def test_4k_known_only_by_release_name(self):
        big = item(0, release="Film 2160p HEVC")             # метадані без розміру кадру
        small = item(1920)
        self.assertEqual(self.client().get(f"/kino/{big}").headers["location"], f"/kino/{small}")

    def test_version_selector_links_are_explicit(self):
        big, small = self.pair()
        page = self.client().get(f"/kino/{small}").text
        self.assertIn(f'href="/kino/{big}?exact=1"', page)
        r = self.client().get(f"/kino/{big}?exact=1")
        self.assertEqual(r.status_code, 200)
        self.assertIn(f'href="/kino/{small}?exact=1"', r.text)

    def test_manage_and_space_rows_open_that_release(self):
        big, small = self.pair()
        for url in ("/kino/manage", f"/kino/manage/{big}", "/kino/space"):
            with patch.object(K.kino_engine, "disk", AsyncMock(return_value={"downloads": 0, "library": 0})), \
                    patch.object(K.kino_engine, "free_bytes", AsyncMock(return_value=GB)):
                page = self.client().get(url)
            self.assertEqual(page.status_code, 200, url)
            self.assertIn(f'href="/kino/{big}?exact=1"', page.text, url)


class CardTests(Base):
    """Картки з data-iid програма грає напряму, без сторінки фільму — тож iid у них уже має бути легшої версії."""

    def cards(self, html):
        return [(cls, int(iid)) for cls, iid in re.findall(r'<a class="(kn-cont|kn-live|kn-hrow)[^"]*"[^>]*data-iid="(\d+)"', html)]

    def test_continue_card(self):
        big, small = self.pair()
        watch(big, 1500)
        for tv in (False, True):
            self.assertEqual(self.cards(self.client(tv=tv).get("/kino").text), [("kn-cont", small)])
        page = self.client().get("/kino").text
        self.assertIn(f'href="/kino/{small}?n=0"', page)
        self.assertIn("продовжити з 25:00", page)
        self.assertEqual(self.cards(self.client("tailnet").get("/kino").text), [("kn-cont", big)])

    def test_tv_history_row(self):
        big, small = self.pair()
        watch(big, 1500)
        page = self.client(tv=True).get("/kino/history").text
        self.assertEqual(self.cards(page), [("kn-hrow", small)])
        self.assertIn(f'href="/kino/{small}?n=0"', page)
        self.assertEqual(self.cards(self.client("tailnet", tv=True).get("/kino/history").text), [("kn-hrow", big)])

    def test_live_room_card_and_poll(self):
        big, small = self.pair()
        room = K.Room()
        room.peers[object()] = OWNER
        K.rooms[(big, 0)] = room
        for path, want in (("funnel", small), ("tailnet", big)):
            html = self.client(path).get("/kino/api/live").json()["html"]
            self.assertEqual(self.cards(html), [("kn-live", want)], path)
            self.assertIn(f'href="/kino/{want}?n=0" data-iid="{want}" data-n="0" data-key="{big}/0"', html)

    def test_outside_a_request_nothing_changes(self):
        big, _ = self.pair()
        K.REQ.set(None)
        self.assertEqual(K.for_viewer(K.item(big))["id"], big)


class ApiProgressRoomTests(Base):
    def test_versions_api_says_if_the_path_is_slow(self):
        big, _ = self.pair()
        for path, slow in (("funnel", True), ("tailnet", False), ("lan", False)):
            data = self.client(path).get(f"/kino/api/versions/{big}/0").json()
            self.assertIs(data["slow"], slow, path)
            self.assertEqual(len(data["versions"]), 2)

    def test_resume_and_saving_survive_the_switch(self):
        big, small = self.pair()
        watch(big, 1500)
        c = self.client()
        self.assertIn('data-resume="1500"', c.get(f"/kino/{small}?n=0").text)
        self.assertEqual(c.get(f"/kino/api/play/{small}?n=0").json()["resume"], 1500)
        r = c.post("/kino/api/pos", json={"iid": small, "n": 0, "pos": 2000, "dur": DUR + 1})
        self.assertEqual(r.status_code, 200)
        rows = core.db.q("SELECT item_id, pos FROM kino_watch WHERE uid=?", (OWNER,))
        self.assertEqual([(x["item_id"], x["pos"]) for x in rows], [(big, 2000)])
        self.assertIn('data-resume="2000"', self.client("tailnet").get(f"/kino/{big}").text)

    def test_rating_is_one_per_film_across_versions(self):
        big, small = self.pair()
        core.db.x("DELETE FROM kino_rate")
        c = self.client()

        def rate(iid, score):
            r = c.post("/kino/api/rate", json={"iid": iid, "n": 0, "s": score}, headers={"Origin": "http://testserver"})
            self.assertEqual(r.status_code, 200)
            return r.json()["html"]

        def stored():
            return [(x["item_id"], x["score"]) for x in core.db.q("SELECT item_id, score FROM kino_rate")]

        core.db.x("INSERT INTO kino_rate(item_id, n, uid, score, ts) VALUES(?,-1,?,6,1)", (small, OWNER))  # стара, на версії
        self.assertIn("Твоя: <b>6</b>", self.client("tailnet").get(f"/kino/{big}").text)
        self.assertIn("Твоя: <b>8</b>", rate(big, 8))
        self.assertEqual(stored(), [(big, 8)])
        self.assertIn("Твоя: <b>9</b>", rate(small, 9))
        self.assertEqual(stored(), [(big, 9)])
        self.assertNotIn("Твоя: <b>", rate(small, 9))                  # той самий бал ще раз — прибрано
        self.assertEqual(stored(), [])

    def test_rating_survives_removing_the_first_version(self):
        big, small = self.pair()
        core.db.x("DELETE FROM kino_rate")
        core.db.x("INSERT INTO kino_rate(item_id, n, uid, score, ts) VALUES(?,-1,?,7,1)", (big, OWNER))
        K.kino_engine.watch_handover(core.db, big)
        core.db.x("UPDATE kino_items SET state='removed' WHERE id=?", (big,))
        self.assertIn("Твоя: <b>7</b>", self.client("tailnet").get(f"/kino/{small}").text)

    def test_both_versions_share_one_room(self):
        big, small = self.pair()
        origin = {"Origin": "http://testserver"}
        with self.client("tailnet").websocket_connect(f"/kino/ws/{big}/0", headers=origin) as fast:
            fast.send_json({"t": "hello", "pos": 100, "playing": False})
            with self.client().websocket_connect(f"/kino/ws/{small}/0", headers=origin) as slow:
                slow.send_json({"t": "hello", "pos": 0})
                for _ in range(10):
                    m = slow.receive_json()
                    if m.get("t") == "state":
                        break
                self.assertEqual((m["viewers"], m["pos"]), (2, 100))     # обидва пристрої, позиція — спільна
                self.assertEqual(list(K.rooms), [(big, 0)])


if __name__ == "__main__":
    unittest.main()
