import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gamehub import _evenings, _duration
from stats_ui import stats_shell


def row(uid, start, end, channel=1, app=252490):
    return dict(user_id=uid, start=start, end=end, appid=app, channel_id=channel)


class GameHubTests(unittest.TestCase):
    def test_group_time_is_not_pair_time(self):
        rows = [row(i, 0, 1800) for i in range(4)]
        e, = _evenings(rows, rows, 0, 1800)
        self.assertEqual((sum(e["users"].values()), e["shared"], e["voice"]), (7200, 1800, 1800))

    def test_voice_overlap_and_dedup(self):
        games = [row(1, 0, 100), row(1, 20, 110), row(2, 40, 130)]
        voice = [row(1, 0, 90), row(2, 20, 50, 2), row(2, 50, 60), row(2, 51, 65)]
        e, = _evenings(games, voice, 10, 120)
        self.assertEqual((e["users"][1], e["users"][2], e["shared"], e["voice"]), (100, 80, 70, 15))
        self.assertEqual(_duration([(0, 10), (5, 20)]), 20)

    def test_touching_and_different_games(self):
        games = [row(1, 0, 10), row(2, 10, 20), row(3, 0, 15, app=730)]
        evenings = _evenings(games, games, 0, 20)
        self.assertEqual(len(evenings), 3)
        self.assertFalse(any(e["shared"] or e["voice"] for e in evenings))

    def test_two_channels(self):
        games = [row(1, 0, 10), row(2, 0, 10, 2)]
        e, = _evenings(games, games, 0, 10)
        self.assertEqual((e["shared"], e["voice"]), (10, 0))

    def test_routes(self):
        for url in ("/games/pick", "/games/252490?p=30"):
            self.assertTrue(stats_shell(url, "/games"))
        self.assertFalse(stats_shell("/games/foo", "/games"))
