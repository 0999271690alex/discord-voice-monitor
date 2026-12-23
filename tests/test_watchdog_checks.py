"""Сторож: невдала автовикладка, оновлення yt-dlp, застрягле кіно. Без systemd, мережі й живої бази."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watchdog as D  # noqa: E402

H = 3600
SHA = "a" * 40
OK = {"ActiveState": "inactive", "Result": "success", "ExecMainExitTimestamp": "today"}
BAD = {"ActiveState": "failed", "Result": "exit-code", "ExecMainExitTimestamp": "today"}


class UnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.blocked = os.path.join(tmp.name, "blocked-sha")
        p = patch.object(D, "AR_BLOCKED", self.blocked)
        p.start()
        self.addCleanup(p.stop)

    def block(self):
        with open(self.blocked, "w") as f:
            f.write(SHA + "\n")

    def auto(self, st, unit=OK, merged=1, now=1000.0):
        with patch.object(D, "unit_state", return_value=unit), patch.object(D, "sh", return_value=(merged, "")), \
                patch.object(D.time, "time", return_value=now):
            return D.autorelease_problem(st)

    def test_waiting_is_silent(self):
        self.assertIsNone(self.auto({}))

    def test_blocked_sha_alerts_even_if_service_succeeds(self):
        self.block()
        self.assertIn(SHA[:7], self.auto({}))

    def test_blocked_sha_already_deployed_by_hand(self):
        self.block()
        self.assertIsNone(self.auto({}, merged=0))

    def test_repeated_service_failure_needs_time(self):
        st = {}
        self.assertIsNone(self.auto(st, BAD, now=1000))
        self.assertIsNone(self.auto(st, {"ActiveState": "activating"}, now=1500))
        self.assertIsNotNone(self.auto(st, BAD, now=1000 + D.AR_FAIL_MIN * 60))
        self.assertIsNone(self.auto(st, OK, now=9000))
        self.assertIsNone(self.auto(st, BAD, now=9060))

    def test_ytdlp(self):
        st = {}
        for unit, bad in ((OK, False), (BAD, True), ({"ActiveState": "activating"}, True),
                          ({**OK, "ExecMainExitTimestamp": ""}, True), (OK, False)):
            with patch.object(D, "unit_state", return_value=unit):
                self.assertEqual(bool(D.ytdlp_problem(st)), bad, unit)


def row(i=1, state="downloading", pct=0.1, speed=1000, stage=None, ts=0, title="Дюна"):
    return dict(id=i, title=title, state=state, pct=pct, speed=speed, stage=stage, ts=ts)


class StuckTests(unittest.TestCase):
    def run_hours(self, hours, rows_at, st=None):
        """Ганяє сторожа раз на 5 хв; → ключі, що коли-небудь тривожили."""
        st = {} if st is None else st
        seen = set()
        for step in range(int(hours * 12) + 1):
            seen |= set(D.stuck_kino(st, rows_at(step / 12), 100000 + step * 300))
        return seen

    def test_stuck_download(self):
        self.assertEqual(self.run_hours(5.9, lambda h: [row()]), set())
        self.assertEqual(self.run_hours(6.1, lambda h: [row()]), {"stuck:1"})

    def test_slow_big_download_is_fine(self):
        self.assertEqual(self.run_hours(48, lambda h: [row(pct=h * 0.002)]), set())

    def test_pause_is_not_stuck(self):
        self.assertEqual(self.run_hours(30, lambda h: [row(speed=-1)]), set())

    def test_queued_behind_moving_download_waits_longer(self):
        rows = lambda h: [row(1, pct=h * 0.01), row(2, pct=0, speed=0)]
        self.assertEqual(self.run_hours(23, rows), set())
        self.assertEqual(self.run_hours(25, rows), {"stuck:2"})

    def test_processing_queue(self):
        moving = lambda h: [row(1, "processing", h * 0.04, 0, "video"), row(2, "processing", 0, 0, "queued")]
        self.assertEqual(self.run_hours(20, moving), set())
        self.assertEqual(self.run_hours(7, lambda h: [row(2, "processing", 0, 0, "queued")]), {"stuck:2"})

    def test_processing_restart_loop(self):
        loop = lambda h: [row(state="processing", pct=(h * 12 % 3) / 10, stage="video")]
        self.assertEqual(self.run_hours(5, loop), {"stuck:1"})

    def test_new_stage_counts_as_movement(self):
        stages = lambda h: [row(state="processing", pct=0.9, stage="video" if h < 3 else "intro" if h < 6 else "outro")]
        self.assertEqual(self.run_hours(9, stages), set())

    def test_watchdog_downtime_restarts_count(self):
        st = {}
        D.stuck_kino(st, [row()], 0)
        self.assertEqual(D.stuck_kino(st, [row()], 10 * H), {})

    def test_forgotten_choosing(self):
        out = D.stuck_kino({}, [row(state="choosing", ts=1000)], 1000 + 2 * H)
        self.assertIn("«Дюна»", out["stuck:1"][1])
        self.assertEqual(D.stuck_kino({}, [row(state="meta", ts=1000)], 1000 + H), {})


class MainTests(unittest.TestCase):
    """Одне повідомлення на проблему й одне — коли минула; при лежачому qBittorrent нічого не «виправляється»."""

    def test_notify_once_then_fixed(self):
        import json
        import shutil
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sent, rows, clock = [], [row()], [100000.0]
        qbit_up = [True]

        def fake_sh(*cmd, **kw):
            if cmd[:2] == ("systemctl", "is-active"):
                return 0, "active"
            return 0, "ActiveState=inactive\nResult=success\nExecMainExitTimestamp=x"

        du = shutil.disk_usage(tmp.name)._replace(free=10 ** 12, total=10 ** 12)
        kino = {"qbit": ("qBittorrent", "http://q", {})}
        with patch.object(D, "STATE", os.path.join(tmp.name, "s.json")), patch.object(D, "sh", fake_sh), \
                patch.object(D, "kino_rows", lambda: rows[:]), patch.object(D, "KINO", kino), \
                patch.object(D, "notify", lambda st, t: sent.append(t)), patch.object(D, "meta", lambda k: str(int(clock[0]))), \
                patch.object(D, "music_alive", lambda: str(int(clock[0]))), patch.object(D, "AR_BLOCKED", tmp.name + "/none"), \
                patch.object(D, "http_ok", lambda *a: True), patch.object(D, "http_alive", lambda *a: qbit_up[0]), \
                patch.object(D, "PUBLIC", ""), patch.object(D.shutil, "disk_usage", lambda p: du), \
                patch.object(D.time, "time", lambda: clock[0]):
            def tick(n):
                for _ in range(n):
                    clock[0] += 300
                    D.main()
            tick(80)
            self.assertEqual(len(sent), 1)
            self.assertIn("«Дюна»", sent[0])
            qbit_up[0] = False
            tick(2)
            self.assertFalse(any("✅" in t for t in sent))
            qbit_up[0] = True
            tick(2)
            self.assertFalse(any("✅" in t for t in sent))   # збій qBittorrent не дає хибного «відпустило»
            rows.clear()
            tick(1)
            self.assertEqual([t for t in sent if "Дюна" in t and "✅" in t],
                             ["🐕 Сторож: ✅ більше не висить у завантаженні чи підготовці: «Дюна». "
                              "Чим скінчилось — дивись у кінозалі → Керування."])
            with open(D.STATE, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["open"], {})


if __name__ == "__main__":
    unittest.main()
