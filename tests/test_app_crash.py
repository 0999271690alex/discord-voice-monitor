"""POST /kino/app/crash: доступ, перевірка тіла, ліміти, дублі, ЛС без згадок. Тимчасова база, без Discord."""
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)   # Windows: базу тримає з'єднання
os.environ["DB_PATH"] = os.path.join(_TMP.name, "t.db")
os.environ.pop("WATCHDOG_USER", None)
sys.path.insert(0, str(ROOT))

import itsdangerous  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import web as W  # noqa: E402
import kinoweb as K  # noqa: E402

USER, STRANGER = 101, 202


class CrashTests(unittest.TestCase):
    def setUp(self):
        K.core.db.x("DROP TABLE IF EXISTS app_crashes")
        K._crash_seen.clear()
        K._crash_sending.clear()
        self.sent = []
        self._saved = K.kino_ok, K.crash_notify, W.dirs.ts

        async def notify(key, uid, rec):
            self.sent.append(K.crash_message("Тест", rec))
            K.core.db.x("UPDATE app_crashes SET notified=1 WHERE hash=?", (key,))
            K._crash_sending.discard(key)

        K.kino_ok = lambda uid: uid == USER
        K.crash_notify = notify
        W.dirs.ts = time.time() + 10 ** 6
        self.c = TestClient(W.app, base_url="https://testserver")
        self.addCleanup(self.restore)

    def restore(self):
        K.kino_ok, K.crash_notify, W.dirs.ts = self._saved

    def cookie(self, uid):
        raw = base64.b64encode(json.dumps({"uid": uid}).encode())
        return "vm_session=" + itsdangerous.TimestampSigner(W._secret_key()).sign(raw).decode()

    def post(self, uid=USER, headers=None, body=None, raw=None, **over):
        d = dict(v=15, ver="2.4", device="TCL", android="8.0", tv=True, ts=1700000000,
                 trace="java.lang.NullPointerException: x\n\tat ua.ozu.Main.a(Main.java:10)")
        d.update(over)
        h = {"X-KinoTV": "1", "Content-Type": "application/json", **(headers or {})}
        h = {k: v for k, v in h.items() if v is not None}
        if uid:
            h["Cookie"] = self.cookie(uid)
        return self.c.post("/kino/app/crash", headers=h, content=raw if raw is not None else json.dumps(d))

    def rows(self):
        return K.core.db.q("SELECT * FROM app_crashes")

    def test_accepted_and_notified_once(self):
        for _ in range(3):
            r = self.post()
            self.assertEqual((r.status_code, r.json()), (200, {"ok": True}))
        self.assertEqual((len(self.rows()), self.rows()[0]["n"], len(self.sent)), (1, 3, 1))

    def test_object_addresses_do_not_make_new_crash(self):
        self.post(trace="E: Foo@1a2b3c id 5\n at a.b(C.java:1)")
        self.post(trace="E: Foo@9f8e7d id 77\n at a.b(C.java:1)")
        self.assertEqual(len(self.rows()), 1)
        self.post(trace="E: Foo@9f8e7d id 77\n at a.b(C.java:2)")
        self.post(v=16, trace="E: Foo@9f8e7d id 77\n at a.b(C.java:2)")
        self.assertEqual(len(self.rows()), 3)

    def test_access(self):
        self.assertEqual(self.post(uid=None).status_code, 403)
        self.assertEqual(self.post(uid=STRANGER).status_code, 403)
        self.assertEqual(self.post(headers={"X-KinoTV": None}).status_code, 403)
        self.assertEqual(self.post(headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.post(headers={"Origin": "https://testserver"}).status_code, 200)

    def test_bad_input(self):
        self.assertEqual(self.post(headers={"Content-Type": "text/plain"}).status_code, 415)
        self.assertEqual(self.post(trace="x" * 17000).status_code, 413)
        for raw in ("{", "[]", "null", '{"v":1}', "[" * 9000):
            self.assertEqual(self.post(raw=raw).status_code, 400, raw[:20])
        for over in ({"v": "1"}, {"v": True}, {"ts": -1}, {"tv": "yes"}, {"trace": "  "}, {"trace": None}):
            self.assertEqual(self.post(**over).status_code, 400, over)

    def test_fields_are_trimmed_and_cleaned(self):
        r = self.post(ver="v" * 100, device="a\nb\x00\ud800" + "d" * 200, trace="boom\x00\n" + "y" * 12000)
        self.assertEqual(r.status_code, 200)
        row = self.rows()[0]
        self.assertEqual((len(row["ver"]), len(row["device"]), len(row["trace"])), (32, 80, 8000))
        self.assertNotIn("\n", row["device"])
        self.assertNotIn("\x00", row["trace"])

    def test_message_cannot_break_out(self):
        self.post(device="```@everyone", trace="``` @here <@123> " + "z" * 5000)
        msg = self.sent[0]
        self.assertEqual(msg.count("```"), 2)
        self.assertTrue(msg.endswith("```"))
        self.assertLess(len(msg), 2000)

    def test_per_user_limit(self):
        codes = [self.post(trace=f"E{i}\n at a(b:{i})").status_code for i in range(K.CRASH_PER_USER + 1)]
        self.assertEqual(codes, [200] * K.CRASH_PER_USER + [429])

    def test_total_limit(self):
        K._crash_seen.extend((time.time(), 999) for _ in range(K.CRASH_TOTAL))
        self.assertEqual(self.post().status_code, 429)

    def test_failed_notify_is_retried(self):
        async def fail(key, uid, rec):
            self.sent.append(1)
            K._crash_sending.discard(key)

        K.crash_notify = fail
        with self.c:
            self.post()
            self.post()
        self.assertEqual(len(self.sent), 2)


class RealNotifyTests(unittest.IsolatedAsyncioTestCase):
    async def test_dm_disables_mentions(self):
        import httpx
        seen = []

        def handler(req):
            seen.append((req.url.path, json.loads(req.content)))
            return httpx.Response(200, json={"id": "5"})

        real, owner = K.httpx.AsyncClient, W.dirs.owner
        K.httpx.AsyncClient = lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
        W.dirs.owner = 42
        K.core.db.x("DROP TABLE IF EXISTS app_crashes")
        K.core.db.x("CREATE TABLE app_crashes (hash TEXT PRIMARY KEY, notified INTEGER DEFAULT 0)")
        K.core.db.x("INSERT INTO app_crashes(hash) VALUES('k')")
        try:
            await K.crash_notify("k", USER, dict(v=1, ver="1", device="d", android="8", tv=False, trace="@everyone"))
        finally:
            K.httpx.AsyncClient, W.dirs.owner = real, owner
        self.assertEqual(seen[0][1], {"recipient_id": "42"})
        self.assertEqual(seen[1][1]["allowed_mentions"], {"parse": []})
        self.assertEqual(K.core.db.q("SELECT notified FROM app_crashes")[0]["notified"], 1)


if __name__ == "__main__":
    unittest.main()
