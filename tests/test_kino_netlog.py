"""Журнал з'єднань: справжній uvicorn на 127.0.0.1, тимчасові файли й база. Живі дані не чіпає."""
import asyncio
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402

import kino_netlog as N  # noqa: E402

TV = "KinoTV/1 v25 TV"
FILE_SIZE = 8 * 1024 * 1024


def build(folder: str):
    app = FastAPI()

    @app.middleware("http")                          # як у web.py: BaseHTTPMiddleware між нами й FileResponse
    async def passthrough(request, call_next):
        return await call_next(request)

    @app.get("/kino/m/{uid}/{name}")
    async def media(request: Request, uid: int, name: str):
        N.mark(request.scope, uid, "k", 7, 0, lambda: (f"nick{uid}", "Фільм", 7))
        return FileResponse(os.path.join(folder, name))

    N.install(app, os.path.join(folder, "net.db"))
    return app


class NetlogUnit(unittest.TestCase):
    def test_path(self):
        def p(ip, headers=(), lan=False):
            return N.path_of({"client": (ip, 1), "headers": list(headers), **({"lan_client": True} if lan else {})})
        self.assertEqual(p("192.168.1.5", lan=True), "lan")
        self.assertEqual(p("100.101.1.2"), "tailscale")
        self.assertEqual(p("fd7a:115c:a1e0::1"), "tailscale")
        self.assertEqual(p("8.8.8.8", [(b"tailscale-funnel-request", b"?1")]), "funnel")
        self.assertEqual(p("127.0.0.1"), "other")

    def test_client(self):
        self.assertEqual(N.client_of("KinoTV/1 v25", None), ("програма", 25))
        self.assertEqual(N.client_of("Mozilla/5.0 (Linux; Android 11) KinoTV/1 v25 TV", None), ("програма ТВ", 25))
        self.assertEqual(N.client_of("Dalvik/2.1.0 (Linux; U; Android 11)", (24, "ТВ")), ("програма ТВ", 24))
        self.assertEqual(N.client_of("Dalvik/2.1.0 (Linux; U; Android 11)", None), ("програма", None))
        self.assertEqual(N.client_of("Mozilla/5.0 (Windows NT 10.0) Chrome/1", None)[0], "браузер ПК")
        self.assertEqual(N.client_of("Mozilla/5.0 (iPhone) Mobile/1", None)[0], "браузер телефон")
        self.assertEqual(N.client_of("VLC/3.0.20 LibVLC/3.0.20", None)[0], "VLC")


class NetlogServer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        N.SESSIONS.clear()
        N._hints.clear()
        N._db["pruned"] = 0.0
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.data = os.urandom(FILE_SIZE)
        for name in ("s0_00001.m4s", "movie.mkv"):
            Path(self.dir, name).write_bytes(self.data)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(build(self.dir), port=self.port, log_level="error",
                                                    proxy_headers=True))
        self.task = asyncio.create_task(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.02)
        self.base = f"http://127.0.0.1:{self.port}/kino/m/"

    async def asyncTearDown(self):
        self.server.should_exit = True
        await self.task
        self.tmp.cleanup()

    def rows(self):
        c = sqlite3.connect(os.path.join(self.dir, "net.db"))
        c.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in c.execute("SELECT * FROM kino_net ORDER BY uid")]
        finally:
            c.close()

    async def test_full_and_range(self):
        h = {"User-Agent": TV, "X-Forwarded-For": "100.90.1.2"}
        async with httpx.AsyncClient() as cl:
            r = await cl.get(self.base + "1/s0_00001.m4s", headers=h)
            self.assertEqual((r.status_code, r.content == self.data), (200, True))
            r = await cl.get(self.base + "1/s0_00001.m4s", headers={**h, "Range": "bytes=100-"})
            self.assertEqual((r.status_code, r.content == self.data[100:]), (206, True))
            r = await cl.get(self.base + "1/s0_00001.m4s", headers={**h, "Range": "bytes=100-2000099"})
            self.assertEqual((r.status_code, r.content == self.data[100:2000100]), (206, True))
        await asyncio.sleep(0.1)
        await N.flush()
        row, = self.rows()
        self.assertEqual((row["uid"], row["name"], row["title"], row["path"], row["client"], row["ver"]),
                         (1, "nick1", "Фільм", "tailscale", "програма ТВ", 25))
        self.assertEqual((row["bytes"], row["segs"], row["rated"], row["aborted"], row["slow"], row["frozen"]),
                         (FILE_SIZE + FILE_SIZE - 100 + 2000000, 2, 2, 0, 0, 0))
        self.assertGreater(row["typical_kbit"], 0)
        self.assertNotIn("100.90", str(row))

    async def test_disconnect_is_not_a_fast_segment(self):
        def cut():
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32 * 1024)
            s.connect(("127.0.0.1", self.port))
            s.sendall(b"GET /kino/m/2/s0_00001.m4s HTTP/1.1\r\nHost: x\r\nTailscale-Funnel-Request: ?1\r\n\r\n")
            s.recv(1000)
            time.sleep(0.5)
            s.close()
        await asyncio.to_thread(cut)
        await asyncio.sleep(1)
        await N.flush()
        row, = self.rows()
        self.assertEqual((row["path"], row["aborted"], row["segs"], row["rated"]), ("funnel", 1, 0, 0))
        self.assertLess(row["bytes"], FILE_SIZE)
        self.assertEqual([s.active for s in N.SESSIONS.values()], [0])

    async def test_slow_frozen_and_diag(self):
        slow, frozen = N.SLOW_SECS, N.FROZEN_SECS
        N.SLOW_SECS, N.FROZEN_SECS = -1.0, 999.0
        try:
            async with httpx.AsyncClient() as cl:
                await cl.get(self.base + "3/s0_00001.m4s")
                await cl.get(self.base + "3/movie.mkv")          # суцільний файл: ні швидкості, ні «повільних»
        finally:
            N.SLOW_SECS, N.FROZEN_SECS = slow, frozen
        N.diag(3, 7, 0, "stall", 9.5, "buf x2/65s 4200k 1s")
        N.diag(3, 7, 0, "reconnect", 3.0, "380k")
        N.diag(3, 7, 0, "stall", 2.0, "buffer")
        N.diag(3, 7, 0, "seek", 2.0, "buffer")
        N.diag(3, 8, 0, "stall", 50, "buffer")                    # інший фільм — не сюди
        N.diag(3, "k8", 0, "stall", 50, "buffer")                 # сміття замість номера — тихо ігнорується
        await asyncio.sleep(0.1)
        await N.flush()
        row, = self.rows()
        self.assertEqual((row["slow"], row["segs"], row["stalls"], row["stall_s"], row["reconnects"],
                          row["seek_waits"], row["player_kbit"]), (1, 1, 3, 11.5, 1, 1, 380))
        self.assertEqual(row["bytes"], 2 * FILE_SIZE)

    async def test_broken_db_never_breaks_playback(self):
        N._db["path"] = self.dir                                   # тека замість файлу — запис неможливий
        async with httpx.AsyncClient() as cl:
            r = await cl.get(self.base + "4/s0_00001.m4s")
            await N.flush()
            self.assertEqual((r.status_code, len(r.content)), (200, FILE_SIZE))
        self.assertTrue(all(s.dirty for s in N.SESSIONS.values()))
        old, N._session = N._session, None                         # збій самого обліку
        try:
            async with httpx.AsyncClient() as cl:
                r = await cl.get(self.base + "4/s0_00001.m4s")
                self.assertEqual((r.status_code, r.content == self.data), (200, True))
        finally:
            N._session = old

    async def test_retention_idle_and_report(self):
        db = os.path.join(self.dir, "net.db")
        old = N.Session(9, "k", "1", 0, "lan")
        old.started = old.ended = time.time() - 61 * 86400
        N._write(db, [old.row()], False)
        async with httpx.AsyncClient() as cl:
            await cl.get(self.base + "5/s0_00001.m4s")
        await asyncio.sleep(0.1)
        for s in N.SESSIONS.values():
            s.seen -= N.IDLE_CLOSE + 1
        N._db["pruned"] = 0.0
        await N.flush()
        self.assertEqual([r["uid"] for r in self.rows()], [5])
        self.assertEqual(N.SESSIONS, {})
        out = subprocess.run([sys.executable, str(ROOT / "scripts" / "kino_net_report.py"), "--db", db],
                             capture_output=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("По людях", out.stdout.decode("utf-8"))
        self.assertIn("nick5", out.stdout.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
