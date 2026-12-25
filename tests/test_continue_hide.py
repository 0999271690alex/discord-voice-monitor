"""«Прибрати з Продовжити»: лише свій ряд, історія ціла, повернення після нового перегляду. Тимчасова база."""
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="vm-hide-")
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")          # схему створює bot.py при імпорті
os.environ["GUILD_ID"] = "5000"
DATA_EXISTED = (ROOT / "data").is_dir()

import itsdangerous  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import bot as core  # noqa: E402
import kinoweb as K  # noqa: E402
import kinonew  # noqa: E402
import web as W  # noqa: E402

ME, FRIEND = 1001, 1002
TV_UA = "Mozilla/5.0 (Linux; Android 9) Chrome/114.0 KinoTV/1 v99 TV"


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)
    if not DATA_EXISTED:
        shutil.rmtree(ROOT / "data", ignore_errors=True)


def item(title, kind="movie", tmdb=None, files=1, grp=None):
    fs = [{"n": i, "src": f"X.S01E{i + 1:02d}.mkv" if kind == "series" else "X.mkv", "duration": 3000} for i in range(files)]
    core.db.x("INSERT INTO kino_items(guild_id, title, year, kind, state, meta, ts, ready_ts, tmdb_id, grp) "
              "VALUES(5000,?,2020,?,'ready',?,1,1,?,?)", (title, kind, json.dumps({"files": fs}), tmdb, grp))
    return core.db.q("SELECT MAX(id) m FROM kino_items")[0]["m"]


def watch(uid, iid, n, pos, ts):
    core.db.x("INSERT OR REPLACE INTO kino_watch(uid, item_id, n, pos, dur, ts) VALUES(?,?,?,?,3000,?)", (uid, iid, n, pos, ts))


def history():
    return [tuple(r) for r in core.db.q("SELECT * FROM kino_watch ORDER BY uid, item_id, n")]


class ContinueHideTests(unittest.TestCase):
    def setUp(self):
        for t in ("kino_items", "kino_watch", "kino_hidden"):
            core.db.x(f"DELETE FROM {t}")
        W.dirs.members = {u: {"name": str(u), "avatar": None, "roles": [1], "user": str(u)} for u in (ME, FRIEND)}
        W.dirs.role_names = {1: W.KINOLOH_ROLE}
        W.dirs.owner = ME
        W.dirs.guild_name = "T"
        W.dirs.ts = time.time() + 10 ** 7
        K.spawn = lambda coro: coro.close()
        self.old = int(time.time()) - 1000

    def client(self, uid, ua="Mozilla/5.0"):
        c = TestClient(W.app, headers={"User-Agent": ua})
        c.cookies.set("vm_session", itsdangerous.TimestampSigner(W._secret_key()).sign(
            base64.b64encode(json.dumps({"uid": uid}).encode())).decode())
        return c

    def row(self, c, url="/kino"):
        html = c.get(url).text
        return html, set(re.findall(r'class="kn-cont" href="/kino/(\d+)', html))

    def post(self, c, what, iid, html=None, **over):
        html = html or c.get("/kino").text
        data = {"csrf": re.search(r'name="csrf" value="([^"]+)"', html).group(1), "iid": str(iid), "next": "/kino", **over}
        return c.post(f"/kino/continue/{what}", data=data, follow_redirects=False)

    def test_hide_is_per_user_keeps_history_and_undo(self):
        a, b = item("Фільм А"), item("Фільм Б")
        for u in (ME, FRIEND):
            watch(u, a, 0, 600, self.old)
            watch(u, b, 0, 600, self.old)
        before = history()
        me = self.client(ME)
        html, ids = self.row(me)
        self.assertEqual(ids, {str(a), str(b)})
        self.assertIn('aria-label="Прибрати з «Продовжити»: Фільм А"', html)
        self.assertEqual(self.post(me, "hide", a, html).status_code, 303)
        html, ids = self.row(me)
        self.assertEqual(ids, {str(b)})
        self.assertIn('action="/kino/continue/show"', html)          # «Повернути»
        self.assertNotIn('action="/kino/continue/show"', self.row(me)[0])   # лише раз
        self.assertEqual(self.row(self.client(FRIEND))[1], {str(a), str(b)})
        self.assertEqual(history(), before)
        self.post(me, "show", a)
        self.assertEqual(self.row(me)[1], {str(a), str(b)})

    def test_returns_after_new_watch(self):
        a = item("Фільм А")
        watch(ME, a, 0, 600, self.old)
        me = self.client(ME)
        self.post(me, "hide", a)
        self.assertEqual(self.row(me)[1], set())
        watch(ME, a, 0, 700, int(time.time()) + 5)
        self.assertEqual(self.row(me)[1], {str(a)})

    def test_bad_csrf_and_foreign_origin_change_nothing(self):
        a = item("Фільм А")
        watch(ME, a, 0, 600, self.old)
        me = self.client(ME)
        html = me.get("/kino").text
        self.post(me, "hide", a, html, csrf="nope")
        tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
        me.post("/kino/continue/hide", data={"csrf": tok, "iid": str(a)}, headers={"Origin": "https://evil.example"},
                follow_redirects=False)
        self.assertEqual(core.db.q("SELECT COUNT(*) c FROM kino_hidden")[0]["c"], 0)
        for bad in ("", "x", "9" * 40, "-5"):
            self.assertEqual(self.post(me, "hide", bad, html).status_code, 303)
        self.assertEqual(self.post(me, "hide", a, html, next="//evil.example").headers["location"], "/kino")

    def test_film_versions_hidden_together(self):
        a, b = item("Фільм", tmdb=7), item("Фільм 4K", tmdb=7)
        watch(ME, a, 0, 500, self.old)
        watch(ME, b, 0, 600, self.old + 1)
        me = self.client(ME)
        ids = self.row(me)[1]
        self.assertEqual(len(ids), 1)
        self.post(me, "hide", ids.pop())
        self.assertEqual(self.row(me)[1], set())

    def test_series_hides_all_records(self):
        a = item("Серіал", "series", files=4, grp="g1")
        b = item("Серіал S2", "series", files=2, grp="g1")
        watch(ME, a, 2, 600, self.old)
        watch(ME, b, 0, 600, self.old)
        me = self.client(ME)
        self.post(me, "hide", a)
        self.assertEqual(self.row(me)[1], set())

    def test_series_next_up_hidden_until_watched_again(self):
        a = item("Серіал", "series", files=4)
        watch(ME, a, 0, 2990, int(time.time()) - 100)       # досмотрено → «Далі: E02»
        me = self.client(ME)
        html = me.get("/kino").text
        self.assertIn("Далі:", html)
        self.post(me, "hide", a, html)
        self.assertNotIn("Далі:", me.get("/kino").text)
        watch(ME, a, 1, 2990, int(time.time()) + 5)         # додивився наступну — серіал знову в ряду
        self.assertIn("Далі:", me.get("/kino").text)

    def test_hidden_do_not_take_the_six_slots(self):
        now = int(time.time())
        films = [item(f"Ф{i}") for i in range(9)]
        for i, f in enumerate(films):
            watch(ME, f, 0, 600, now - 100 - i)
        me = self.client(ME)
        for f in films[:3]:
            self.post(me, "hide", f)
        self.assertEqual(self.row(me)[1], {str(f) for f in films[3:9]})

    def test_tv_home_keeps_row_catalog_does_not(self):
        a = item("Фільм А")
        watch(ME, a, 0, 600, self.old)
        tv = self.client(ME, TV_UA)
        self.assertEqual(self.row(tv, "/kino/catalog")[1], set())          # у каталозі — одразу постери
        html, ids = self.row(tv)
        self.assertEqual(ids, {str(a)})
        r = self.post(tv, "hide", a, html)
        self.assertEqual(r.headers["location"], "/kino")
        html, ids = self.row(tv)
        self.assertEqual(ids, set())
        self.assertIn("Повернути", html)


if __name__ == "__main__":
    unittest.main()
