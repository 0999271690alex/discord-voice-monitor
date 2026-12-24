"""Сторож: сповіщення, яке не дійшло (Discord моргнув), надсилається наступними запусками — рівно один раз.
Без systemd, мережі й живої бази: Discord, systemctl і перевірки підмінені."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import watchdog as D  # noqa: E402


class RetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = os.path.join(tmp.name, "s.json")
        self.clock, self.sent, self.broken = 100000.0, [], None      # broken — виняток замість відправки
        self.down, self.web_up = set(), True
        du = shutil.disk_usage(tmp.name)._replace(free=10 ** 12, total=10 ** 12)

        def sh(*cmd, **kw):
            if cmd[:2] == ("systemctl", "is-active"):
                return (3, "failed") if cmd[2] in self.down else (0, "active")
            return 0, "ActiveState=inactive\nResult=success\nExecMainExitTimestamp=x"

        def discord(method, path, body=None):
            if self.broken:
                raise self.broken
            if path.endswith("/messages"):
                self.sent.append(body["content"])
            return {"id": "77"}

        for name, value in (("STATE", self.state), ("sh", sh), ("discord", discord), ("KINO", {}), ("PUBLIC", ""),
                            ("ENV", {"WATCHDOG_USER": "1"}), ("kino_rows", lambda: []), ("DB", tmp.name + "/none.db"),
                            ("AR_BLOCKED", tmp.name + "/none"), ("http_ok", lambda *a: self.web_up),
                            ("meta", lambda k: str(int(self.clock))), ("music_alive", lambda: str(int(self.clock)))):
            p = patch.object(D, name, value)
            p.start()
            self.addCleanup(p.stop)
        for target, name, value in ((D.shutil, "disk_usage", lambda p: du), (D.time, "time", lambda: self.clock)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tick(self, n=1) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            for _ in range(n):
                self.clock += 60
                D.main()
        return out.getvalue()

    def saved(self) -> dict:
        with open(self.state, encoding="utf-8") as f:
            return json.load(f)

    def test_failed_alert_is_retried_and_sent_once(self):
        self.broken = urllib.error.URLError("boom")
        self.down = {"voicemon"}
        self.assertIn("notify failed", self.tick())
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.saved()["outbox"]), 1)
        self.broken = None
        self.tick()                                     # служба ще лежить — та сама біда, не нова
        self.assertEqual(len(self.sent), 1)
        self.assertIn("бот статистики", self.sent[0])
        self.assertNotIn("раніше надіслати", self.sent[0])     # затримка на хвилину — без приписки
        self.tick()
        self.assertEqual(len(self.sent), 1)             # доставлене не повторюється
        self.down = set()
        self.tick(3)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("✅", self.sent[1])
        self.assertEqual(self.saved()["outbox"], [])

    def test_problem_gone_before_discord_is_back_still_reported_in_order(self):
        self.broken = TimeoutError("timed out")
        self.down = {"voicemon"}
        self.tick()
        self.down = set()
        self.tick(10)                                   # «✅ знову працює» теж чекає
        self.assertEqual(self.sent, [])
        self.broken = None
        self.tick()
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Перезапустив", self.sent[0])
        self.assertIn("✅", self.sent[1])
        self.assertIn("<t:100060:f>: раніше надіслати не вдалося", self.sent[0])

    def test_rejected_message_does_not_block_the_queue(self):
        self.broken = urllib.error.URLError("boom")
        self.down = {"voicemon"}
        self.tick()
        rejected = urllib.error.HTTPError("u", 400, "Bad Request", None, None)
        calls = []

        def discord(method, path, body=None):
            if path.endswith("/messages"):
                calls.append(body["content"])
                if len(calls) == 1:
                    raise rejected
                self.sent.append(body["content"])
            return {"id": "77"}

        self.down = set()
        with patch.object(D, "discord", discord):
            out = self.tick()
        self.assertIn("ALERT (dropped)", out)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("✅", self.sent[0])
        self.assertEqual(self.saved()["outbox"], [])

    def test_unknown_owner_keeps_the_message_and_queue_is_bounded(self):
        with patch.object(D, "ENV", {}):                # нема WATCHDOG_USER і бази — власника ще не знаємо
            self.down = {"voicemon"}
            self.tick()
        self.assertEqual(len(self.saved()["outbox"]), 1)
        st = self.saved()
        for i in range(D.OUTBOX_MAX + 5):
            D.notify(st, f"m{i}")
        self.assertEqual([t for _, t in st["outbox"]], [f"m{i}" for i in range(5, D.OUTBOX_MAX + 5)])

    def test_site_restart_is_announced(self):
        self.web_up = False
        self.tick()                                     # перша невдача — ще мовчимо
        self.assertEqual(self.sent, [])
        self.tick()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("**сайт**: не відповідає. Перезапустив.", self.sent[0])

    def test_single_blip_is_silent(self):
        self.web_up = False
        self.tick()
        self.web_up = True
        self.tick(2)
        self.assertEqual(self.sent, [])                 # без тривоги не буває й «знову все працює»


if __name__ == "__main__":
    unittest.main()
