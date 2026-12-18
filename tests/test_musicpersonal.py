import asyncio
import unittest
from unittest.mock import Mock, patch

import musicpersonal as m


class PersonalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(m, "_cache", None))
        self.enterContext(patch.object(m, "_refresh", None))
        self.enterContext(patch.object(m, "personal_enabled", lambda uid: uid == 11))

    async def test_private_cached_songs(self):
        client = Mock()
        track = {"videoId": "123456789_a", "title": "Трек", "artists": [{"name": "Гурт"}]}
        client.get_home.return_value = [
            {"title": "Мікси", "contents": [track, track, {"playlistId": "PL1"},
                                            {"playlistId": "PL2"}, {"videoId": "https://invalid"}]}]
        client.get_playlist.side_effect = [ValueError(), {"tracks": [track]}]
        with patch.object(m, "_load", side_effect=lambda: m._collect(client)) as fetch:
            self.assertEqual(await m.recommendations(12), {"sections": []})
            fetch.assert_not_called()
            a, b = await asyncio.gather(m.recommendations(11), m.recommendations(11))
            self.assertEqual(a, b)
            self.assertEqual(a, await m.recommendations(11))
            fetch.assert_called_once()
        self.assertEqual([len(s["tracks"]) for s in a["sections"]], [1, 1])
        self.assertNotIn(track["videoId"], str(a))
        key = a["sections"][0]["tracks"][0]["id"]
        self.assertEqual(m.resolve(11, key), "https://www.youtube.com/watch?v=123456789_a")
        self.assertIsNone(m.resolve(12, key))
        self.assertIsNone(m.resolve(11, "https://invalid"))
        with patch.object(m, "time") as clock:
            clock.monotonic.return_value = m._cache[1]
            self.assertIsNone(m.resolve(11, key))

    async def test_failure_cached_and_redacted(self):
        with patch.object(m, "_load", side_effect=RuntimeError("private")) as fetch:
            result = await m.recommendations(11)
            self.assertEqual(result["sections"], [])
            self.assertNotIn("private", str(result))
            self.assertEqual(result, await m.recommendations(11))
            fetch.assert_called_once()


class PermissionTests(unittest.TestCase):
    def test_disabled_without_configuration(self):
        with patch.dict(m.os.environ, {"YTM_OWNER_ID": "11"}, clear=True):
            self.assertFalse(m.personal_enabled(11))
            self.assertFalse(m.personal_enabled(0))
            self.assertFalse(m.personal_enabled("11"))
