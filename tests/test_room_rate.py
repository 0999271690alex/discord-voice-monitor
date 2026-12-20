"""Спільна швидкість кімнати: позиція їде за нею, зміна не стрибає, сервер відсікає сміття."""
import ast
import asyncio
import itertools
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def room_class():
    source = Path(__file__).resolve().parents[1] / 'kinoweb.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    tree.body = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Room']
    ns = dict(time=time, asyncio=asyncio, itertools=itertools,
              WebSocket=object, STALE_ACT=2, SEEK_HOLD=3,
              core=types.SimpleNamespace(log=types.SimpleNamespace(info=lambda *a, **k: None)),
              W=types.SimpleNamespace(dirs=types.SimpleNamespace(name=lambda u: str(u), avatar=lambda *a: '')))
    mod = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)] + tree.body,
                     type_ignores=[])
    exec(compile(ast.fix_missing_locations(mod), str(source), 'exec'), ns)
    return ns['Room']


class RoomRateTests(unittest.TestCase):
    def setUp(self):
        self.Room = room_class()

    def test_position_moves_with_rate(self):
        r = self.Room()
        r.playing, r.pos, r.at = True, 100.0, 1000.0
        with patch('time.monotonic', return_value=1010.0):
            self.assertAlmostEqual(r.now_pos(), 110.0)
            self.assertTrue(r.set_rate(2.0, 5, 7))
            self.assertAlmostEqual(r.now_pos(), 110.0)        # зміна швидкості не стрибає
        with patch('time.monotonic', return_value=1020.0):
            self.assertAlmostEqual(r.now_pos(), 130.0)        # далі їде вдвічі швидше
            self.assertEqual((r.by, r.by_cid, r.state()['rate']), (5, 7, 2.0))

    def test_paused_room_does_not_move(self):
        r = self.Room()
        r.playing, r.pos, r.at = False, 50.0, 1000.0
        with patch('time.monotonic', return_value=1100.0):
            r.set_rate(1.5, 1)
            self.assertAlmostEqual(r.now_pos(), 50.0)

    def test_hold_keeps_position_still(self):
        r = self.Room()
        r.playing, r.pos, r.at = True, 40.0, 1005.0           # SEEK_HOLD: ще 5 с стоїмо
        with patch('time.monotonic', return_value=1000.0):
            r.set_rate(2.0, 1)
            self.assertAlmostEqual(r.now_pos(), 40.0)
        with patch('time.monotonic', return_value=1007.0):
            self.assertAlmostEqual(r.now_pos(), 44.0)         # 2 с після кінця очікування × 2

    def test_same_rate_is_noop(self):
        r = self.Room()
        self.assertFalse(r.set_rate(1.0, 1))

    def test_snap_rate(self):
        s = self.Room.snap_rate
        self.assertEqual(s(1.5), 1.5)
        self.assertEqual(s(9), 2.0)
        self.assertEqual(s(0.1), 0.5)
        self.assertEqual(s(1.26), 1.25)
        for bad in ('2', None, True, float('nan'), [1], {}):
            self.assertIsNone(s(bad))


class RoomSessionRateTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_message_broadcasts_and_junk_is_ignored(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('t_auto', Path(__file__).with_name('test_room_auto_next.py'))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        ns = m.isolated()
        ns['rooms_restore'] = lambda key: None
        ws = m.Socket({'t': 'hello', 'pos': 10, 'playing': True, 'rate_v1': True},
                      {'t': 'rate', 'rate': 'fast'}, {'t': 'rate', 'rate': 1.5}, {'t': 'rate', 'rate': 99})
        await ns['room_session'](ws, 1, (1, 0), True)
        rates = [x['rate'] for x in ws.sent if x.get('why') == 'rate']
        self.assertEqual(rates, [1.5, 2.0])                  # сміття відкинуто, 99 → 2
        self.assertEqual(ws.sent[-1]['rate'], 2.0)
        old = ns['rooms'][(1, 0)] if (1, 0) in ns['rooms'] else None
        ns['rooms'].clear()
        legacy = m.Socket({'t': 'hello', 'pos': 1}, {'t': 'rate', 'rate': 2})
        await ns['room_session'](legacy, 1, (1, 0), True)
        self.assertTrue(any(x.get('t') == 'rate_unsupported' for x in legacy.sent))
        self.assertTrue(all(x.get('rate', 1.0) == 1.0 for x in legacy.sent))
        seed = m.Socket({'t': 'hello', 'pos': 1}, {'t': 'rate', 'rate': 2})
        await ns['room_session'](seed, 1, ('s' + 'a' * 40, 0), False)
        self.assertTrue(all(x.get('rate', 1.0) == 1.0 for x in seed.sent))   # у роздачах швидкості нема


if __name__ == '__main__':
    unittest.main()
