"""«Хто дивиться» (/kino/net): доступ, вироки, заміри плеєра, Tailscale, міграція старої бази, без IP.
Тимчасові база й журнал; Discord, Tailscale — фальшиві."""
import asyncio
import base64
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="vm-netpage-")
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")          # схему створює bot.py при імпорті
os.environ["GUILD_ID"] = "5000"
DATA_EXISTED = (ROOT / "data").is_dir()

import itsdangerous  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import bot as core  # noqa: E402
import web as W  # noqa: E402
import kino_netlog as NL  # noqa: E402
import kinoweb as K  # noqa: E402
import kino_netpage as P  # noqa: E402

OWNER, BOH, GUEST = 1001, 2002, 3003
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0 Safari/537.36"
APP = "KinoTV/1 v26 TV"
STATUS = {"Peer": {
    "a": {"TailscaleIPs": ["100.64.1.1", "fd7a:115c:a1e0::11"], "CurAddr": "203.0.113.5:41641", "Active": True},
    "b": {"TailscaleIPs": ["100.64.1.2"], "CurAddr": "", "Relay": "waw", "Active": True},
    "c": {"TailscaleIPs": ["100.64.1.3"], "CurAddr": "", "Relay": "waw", "Active": False},
    "d": {"TailscaleIPs": ["100.64.1.4"], "CurAddr": "", "PeerRelay": "x:1", "Active": True}}}


def setUpModule():
    W.dirs.ts = time.time() + 10 ** 6
    W.dirs.members = {OWNER: {"name": "Власник", "avatar": None, "roles": [], "user": "o"},
                      BOH: {"name": "<b>Бох</b>", "avatar": None, "roles": [1, 2], "user": "b"},
                      GUEST: {"name": "Гість", "avatar": None, "roles": [2], "user": "g"}}
    W.dirs.role_names = {1: "Бох", 2: W.KINOLOH_ROLE}
    W.dirs.owner = OWNER
    core.db.x("INSERT INTO kino_items(id, guild_id, title, year, kind, state, meta) VALUES(1,5000,'Дюна',2021,'movie','ready',?)",
              (json.dumps({"files": [{"n": 0, "duration": 9000}]}),))


def tearDownModule():
    core.db.c.close()
    shutil.rmtree(TMP, ignore_errors=True)
    if not DATA_EXISTED:
        shutil.rmtree(ROOT / "data", ignore_errors=True)


def cookie(uid):
    return itsdangerous.TimestampSigner(W._secret_key()).sign(base64.b64encode(json.dumps({"uid": uid}).encode())).decode()


def session(uid=GUEST, path="tailscale", client="браузер ПК", ip="100.64.1.1", film=8000, key="x"):
    s = NL.Session(uid, "k", "1", 0, path)
    s.name, s.title, s.client, s.ip, s.film_kbit = W.dirs.name(uid), "Дюна", client, ip, film
    s.started -= 600
    NL.SESSIONS[(key, s.sid)] = s
    return s


def client(uid):
    c = TestClient(W.app, base_url="http://testserver")
    if uid:
        c.cookies.set("vm_session", cookie(uid))
    return c


class Base(unittest.TestCase):
    def setUp(self):
        NL.SESSIONS.clear()
        NL._ts.update(at=-1e9, map={})
        P._part_last.clear()
        K._diag_last_http.clear()
        self.status = patch.object(NL, "_status_raw", AsyncMock(return_value=json.dumps(STATUS).encode()))
        self.status.start()
        self.addCleanup(self.status.stop)


class Access(Base):
    def test_only_owner_and_boh(self):
        for uid, code in ((OWNER, 200), (BOH, 200), (GUEST, 403)):
            for url in ("/kino/net", "/kino/net?part=1"):
                self.assertEqual(client(uid).get(url, follow_redirects=False).status_code, code, (uid, url))
        r = client(None).get("/kino/net", follow_redirects=False)
        self.assertIn(r.status_code, (302, 303, 307))

    def test_menu_link(self):
        self.assertIn('href="/kino/net"', client(OWNER).get("/kino/net").text)
        self.assertNotIn('href="/kino/net"', client(GUEST).get("/kino/net").text)

    def test_part_rate_limit(self):
        c = client(OWNER)
        self.assertEqual(c.get("/kino/net?part=1").status_code, 200)
        self.assertEqual(c.get("/kino/net?part=1").status_code, 429)

    def test_escaped_and_no_ip(self):
        s = session(BOH)
        s.title = "<script>x</script>"
        html = client(OWNER).get("/kino/net").text
        self.assertNotIn("<script>x", html)
        self.assertNotIn("<b>Бох</b>", html)
        self.assertIn("&lt;b&gt;Бох", html)
        self.assertNotIn("100.64.", html)
        self.assertIn("Tailscale напряму", html)


class Links(Base):
    def test_parse_status(self):
        m = {str(k): v for k, v in NL.parse_status(json.dumps(STATUS)).items()}
        self.assertEqual(m, {"100.64.1.1": "direct", "fd7a:115c:a1e0::11": "direct", "100.64.1.2": "relay",
                             "100.64.1.4": "relay"})

    def test_labels_and_cache(self):
        a, b, c = session(ip="100.64.1.1"), session(ip="100.64.1.2"), session(ip="100.64.1.3")
        asyncio.run(NL.refresh_links())
        asyncio.run(NL.refresh_links())
        self.assertEqual((a.link(), b.link(), c.link()), ("direct", "relay", ""))
        self.assertEqual(NL._status_raw.await_count, 1)

    def test_no_tailscale(self):
        NL._status_raw.side_effect = FileNotFoundError
        s = session()
        asyncio.run(NL.refresh_links())
        self.assertEqual(s.link(), "")
        self.assertEqual(client(OWNER).get("/kino/net").status_code, 200)

    def test_hung_tailscale_is_killed(self):
        self.status.stop()
        real = asyncio.create_subprocess_exec
        procs = []

        async def slow(*a, **k):
            procs.append(await real(sys.executable, "-c", "import time; time.sleep(30)", **k))
            return procs[-1]
        with patch.object(NL, "TS_TIMEOUT", 0.3), patch("asyncio.create_subprocess_exec", slow):
            self.assertEqual(asyncio.run(NL.tailnet_links()), {})
        self.assertIsNotNone(procs[0].returncode)
        self.status.start()


class Reports(Base):
    def post(self, uid=GUEST, ua=UA, **extra):
        body = {"iid": 1, "n": 0, "pos": 30, "dur": 9000, **extra}
        return client(uid).post("/kino/api/pos", json=body, headers={"User-Agent": ua})

    def test_pos_carries_player_numbers(self):
        s = session(path="funnel")
        tv = session(path="lan", client="програма ТВ", key="tv")
        self.assertEqual(self.post(pl={"kbit": 12300, "buf": 35, "h": 1080, "err": 2}).status_code, 200)
        self.assertEqual((s.cur_kbit, s.cur_buf, s.height, s.errors), (12300, 35, 1080, 2))
        self.assertIsNone(tv.cur_kbit)                      # браузерний замір не чіпляється до ТВ тієї ж людини
        self.post(pl={"kbit": 100, "buf": 1})               # частіше за BEAT_EVERY — відкинуто
        self.assertEqual(s.cur_kbit, 12300)

    def test_garbage_is_ignored(self):
        s = session()
        for bad in ("x", [1], {"kbit": "9", "buf": True, "h": -5, "err": float(10 ** 30)}, {"kbit": 10 ** 400}):
            s.beat_at = -1e9
            r = self.post(pl=bad)
            self.assertEqual(r.status_code, 200, bad)
        self.assertLessEqual(s.errors, 100)
        self.assertLessEqual(s.cur_kbit or 0, 2_000_000)

    def test_no_session_no_row(self):
        self.assertEqual(self.post(pl={"kbit": 5}).status_code, 200)
        self.assertEqual(NL.SESSIONS, {})

    def test_seed_room_stat_over_websocket(self):
        h = "a" * 40
        s = NL.Session(GUEST, "w", h, 0, "funnel")
        s.group, s.client = h, "браузер ПК"
        NL.SESSIONS[("w",)] = s
        with patch.object(K, "seed_videos", AsyncMock(return_value=[{"i": 0, "name": "a.mkv", "path": "a.mkv"}])):
            c = client(GUEST)
            with c.websocket_connect(f"/kino/ws/s/{h}/0", headers={"origin": "http://testserver", "User-Agent": UA}) as ws:
                ws.send_json({"t": "hello", "pos": 0})
                ws.send_json({"t": "stat", "pl": {"buf": 22, "h": 2160}})
                ws.send_json({"t": "ping", "c": 1})
                while ws.receive_json().get("t") != "pong":
                    pass
        self.assertEqual((s.cur_buf, s.height, s.cur_kbit), (22, 2160, None))
        self.assertIn("для роздачі в браузері не міряємо", P.live_card(s, time.monotonic(), {}))

    def test_app_stall_gives_speed_and_buffer(self):
        s = session(client="програма ТВ")
        NL.diag(GUEST, 1, 0, "stall", 9.0, "buf x3/60s 900k 5s", K.primary_id, APP)
        self.assertEqual((s.stalls, s.stall_s, s.player_kbit, s.cur_kbit, s.cur_buf), (3, 9.0, 900, 900, 5.0))


class Verdicts(unittest.TestCase):
    def v(self, **kw):
        return P.verdict({"path": "funnel", "client": "браузер ПК", "film_kbit": 8000, **kw})

    def test_lines(self):
        self.assertEqual(self.v(avg_kbit=20000), ("усе гаразд", False))
        self.assertEqual(self.v(stalls=3, stall_s=14, player_kbit=4100),
                         ("3 підвисання (разом 14 с), швидкість 4,1 Мбіт/с, а фільму треба 8,0", True))
        self.assertEqual(self.v(stalls=5, avg_kbit=30000), ("5 підвисань, ішло через публічне посилання", True))
        self.assertEqual(self.v(stalls=1, path="tailscale", link="relay"), ("1 підвисання, ішло через ретранслятор", True))
        self.assertEqual(self.v(reconnects=2)[0], "з'єднання завмирало 2 рази, ішло через публічне посилання")
        self.assertEqual(self.v(cant=1), ("пристрій не зміг показати відео", True))
        self.assertFalse(self.v(avg_kbit=8500)[1])
        self.assertIn("ледь вистачає", self.v(avg_kbit=8500)[0])
        self.assertEqual(self.v(client="VLC")[0], "цей плеєр нічого не повідомляє")


class History(Base):
    def test_old_database_is_migrated(self):
        path = os.path.join(TMP, "old.db")
        c = sqlite3.connect(path)
        old = NL.SCHEMA.replace(",\n    film_kbit INTEGER, avg_kbit INTEGER, errors INTEGER, height INTEGER, link TEXT", "")
        self.assertNotIn("film_kbit", old)
        c.executescript(old)
        c.close()
        s = session()
        s.speeds.extend([4000, 6000, 8000])
        NL._write(path, [s.row()], False)
        NL._write(path, [s.row()], False)                   # повторно — міграція нічого не ламає
        rows = P.history(path)
        self.assertEqual((len(rows), rows[0]["avg_kbit"], rows[0]["film_kbit"]), (1, 6000, 8000))
        self.assertNotIn("100.64.", json.dumps(rows))

    def test_short_trouble_free_views_are_hidden(self):
        path = os.path.join(TMP, "short.db")
        a, b = session(key="a"), session(key="b")
        a.started = b.started = time.time() - 10
        b.stalls = 1
        NL._write(path, [a.row(), b.row()], False)
        self.assertEqual([r["sid"] for r in P.history(path)], [b.sid])


if __name__ == "__main__":
    unittest.main()
