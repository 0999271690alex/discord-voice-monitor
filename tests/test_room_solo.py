"""«Сам(-а)» у програмі (?solo=1): своя кімната поза спільною — без мережі й живої бази."""
import unittest
from unittest.mock import AsyncMock, Mock

from test_room_auto_next import Socket, isolated


def quiet(ns):
    ns['roomlog'] = Mock()
    ns['kinofun'].live_update = Mock()
    ns['seed_watch_note'] = AsyncMock()
    ns['watching_ping'], ns['seed_seen'] = Mock(), Mock()
    return ns


class SoloRoomTests(unittest.IsolatedAsyncioTestCase):
    async def test_solo_does_not_touch_shared_room(self):
        ns = quiet(isolated())
        shared, friend = ns['Room'](), Socket()
        shared.peers[friend] = 2
        shared.playing, shared.pos = True, 500
        ns['rooms'][(1, 0)] = shared
        me = Socket({'t': 'hello', 'pos': 30}, {'t': 'play', 'pos': 30}, {'t': 'seek', 'pos': 60},
                    {'t': 'pause', 'pos': 61}, {'t': 'ping'})
        await ns['room_session'](me, 1, (1, 0), True, solo=True)
        states = [m for m in me.sent if m.get('t') == 'state']
        self.assertEqual(states[0]['viewers'], 1)
        self.assertEqual(states[0]['pos'], 30)
        self.assertEqual(states[-1]['pos'], 61)
        self.assertEqual((shared.playing, shared.pos, friend.sent), (True, 500, []))
        self.assertIs(ns['rooms'][(1, 0)], shared)
        ns['roomlog'].assert_not_called()
        ns['kinofun'].live_update.assert_not_called()

    async def test_solo_leaves_no_room_and_no_reservations(self):
        ns = quiet(isolated())
        ns['_auto_next_starts'][(1, 0)] = reserved = (1e12, 37.0, True)
        me = Socket({'t': 'hello', 'pos': 100, 'playing': True, 'auto_next_v1': True, 'follow_episodes': True},
                    {'t': 'auto_next'}, {'t': 'episode_change', 'iid': 1, 'n': 1})
        await ns['room_session'](me, 1, (1, 0), True, solo=True)
        self.assertEqual(next(m for m in me.sent if m.get('t') == 'state')['pos'], 100)   # чужу бронь не взято
        self.assertIn({'t': 'auto_next', 'iid': 1, 'n': 1}, me.sent)                       # сам переходить далі
        self.assertEqual(ns['_auto_next_starts'], {(1, 0): reserved})
        self.assertEqual(ns['rooms'], {})

    async def test_solo_seed_still_remembers_position(self):
        ns = quiet(isolated())
        me = Socket({'t': 'hello', 'pos': 10}, {'t': 'ping'})
        await ns['room_session'](me, 1, ('s' + 'a' * 40, 0), False, solo=True)
        ns['seed_watch_note'].assert_awaited_once()
        ns['watching_ping'].assert_called()                                   # торенти пригальмовані й під час «Сам(-а)»
        ns['seed_seen'].assert_called_once_with('a' * 40, 0)                  # release.sh бачить глядача роздачі
        self.assertEqual(ns['rooms'], {})


if __name__ == '__main__':
    unittest.main()
