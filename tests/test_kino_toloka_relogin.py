"""Статистика Толоки: прострочений вхід поновлюється пошуком у Jackett, не частіше разу на RELOGIN_EVERY."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kino_worker as W  # noqa: E402


class Relogin(unittest.TestCase):
    def setUp(self):
        W._relogin_at = W._relogin_done = 0.0

    def test_expired_login_is_refreshed_and_retried_once(self):
        with patch.object(W, "_toloka_stats", side_effect=[RuntimeError("login"), {"up": "1"}]) as stats, \
                patch.object(W, "jackett_relogin", return_value=True) as relogin:
            self.assertEqual(W.toloka_me(), {"up": "1"})
        self.assertEqual(stats.call_count, 2)
        relogin.assert_called_once()

    def test_other_errors_are_not_retried(self):
        with patch.object(W, "_toloka_stats", side_effect=RuntimeError("не знайшов свій профіль")), \
                patch.object(W, "jackett_relogin") as relogin:
            with self.assertRaises(RuntimeError):
                W.toloka_me()
        relogin.assert_not_called()

    def test_relogin_searches_jackett_and_is_rate_limited(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "ServerConfig.json")
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"APIKey": "k", "Port": 9117}, f)
            with patch.object(W, "JACKETT_SERVER", cfg), \
                    patch.object(W.urllib.request, "urlopen", return_value=MagicMock()) as urlopen:
                self.assertTrue(W.jackett_relogin(time.time()))
                self.assertFalse(W.jackett_relogin(time.time() + 1))          # щойно поновлювали
                self.assertTrue(W.jackett_relogin(W._relogin_done - 1))       # чекав на замок, поки поновив інший
            self.assertEqual(urlopen.call_count, 1)
            self.assertIn("/indexers/toloka/results/torznab/api?apikey=k", urlopen.call_args[0][0])
            self.assertIn("&cache=false", urlopen.call_args[0][0])          # не з памʼяті Jackett

    def test_failed_search_is_not_reported_as_fresh_login(self):
        since = time.time() - 1                                              # запит, що чекав, поки шукали
        with patch.object(W, "JACKETT_SERVER", os.path.join(tempfile.gettempdir(), "нема-такого.json")):
            self.assertFalse(W.jackett_relogin(since))
            self.assertFalse(W.jackett_relogin(since))

    def test_broken_jackett_config_does_not_raise(self):
        with patch.object(W, "JACKETT_SERVER", os.path.join(tempfile.gettempdir(), "нема-такого.json")):
            self.assertFalse(W.jackett_relogin(time.time()))


if __name__ == "__main__":
    unittest.main()
