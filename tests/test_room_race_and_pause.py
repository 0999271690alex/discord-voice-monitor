"""Кімната «Разом»: одночасний вхід і прибирання з реєстру; автопауза роздач: повтор після збою qBittorrent."""
import ast
import asyncio
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock

from test_room_auto_next import Disconnect, Socket, isolated


class Live(Socket):
    """Сокет, що чекає команд із черги; send_json може «померти» після N відправок і віддає керування циклу."""
    def __init__(self, hello, die_after=None):
        super().__init__()
        self.first, self.q, self.die_after = hello, asyncio.Queue(), die_after

    async def receive_json(self):
        if self.first is not None:
            m, self.first = self.first, None
            return m
        m = await self.q.get()
        if m is None:
            raise Disconnect()
        return m

    async def send_json(self, msg):
        await asyncio.sleep(0)
        if self.die_after is not None and len(self.sent) >= self.die_after:
            raise RuntimeError("closed")
        self.sent.append(msg)


class RoomRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_simultaneous_join_one_first_room_survives(self):
        ns = isolated()
        a, b = Live({'t': 'hello', 'pos': 50, 'playing': True}), Live({'t': 'hello', 'pos': 5, 'playing': False})
        ta = asyncio.create_task(ns['room_session'](a, 1, (1, 0), True))
        tb = asyncio.create_task(ns['room_session'](b, 2, (1, 0), True))
        await asyncio.sleep(0.05)
        room = ns['rooms'][(1, 0)]
        self.assertEqual(len(room.peers), 2)
        self.assertTrue(room.playing)                       # стан задав саме перший, не другий
        self.assertGreaterEqual(room.pos, 50)
        a.q.put_nowait(None)
        await ta
        self.assertIn((1, 0), ns['rooms'])                  # B ще тут — кімната жива
        b.q.put_nowait(None)
        await tb
        self.assertNotIn((1, 0), ns['rooms'])

    async def test_room_removed_when_last_peer_is_dead(self):
        ns = isolated()
        a = Live({'t': 'hello', 'pos': 1})
        b = Live({'t': 'hello', 'pos': 1}, die_after=2)    # welcome+join прийняв, далі «мертвий»
        ta = asyncio.create_task(ns['room_session'](a, 1, (1, 0), True))
        await asyncio.sleep(0.02)
        tb = asyncio.create_task(ns['room_session'](b, 2, (1, 0), True))
        await asyncio.sleep(0.05)
        a.q.put_nowait(None)                                # A виходить; broadcast «leave» виписує мертвого B
        await ta
        self.assertNotIn((1, 0), ns['rooms'])               # порожня кімната не лишається в реєстрі
        b.q.put_nowait(None)
        await tb

    async def test_waiting_joiner_keeps_room(self):
        ns = isolated()
        a = Live({'t': 'hello', 'pos': 1})
        ta = asyncio.create_task(ns['room_session'](a, 1, (1, 0), True))
        await asyncio.sleep(0.02)
        room = ns['rooms'][(1, 0)]
        room.pending += 1                                   # другий уже підключився, hello ще не прийшов
        a.q.put_nowait(None)
        await ta
        self.assertIs(ns['rooms'].get((1, 0)), room)
        room.pending -= 1


def throttle_ns(pause):
    source = Path(__file__).resolve().parents[1] / 'kinoweb.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    tree.body = [n for n in tree.body if (isinstance(n, ast.AsyncFunctionDef) and n.name == '_auto_pause_step')
                 or (isinstance(n, ast.Assign) and any(getattr(t, 'id', '') == 'PAUSE_RETRY' for t in n.targets))]
    meta = {}
    db = types.SimpleNamespace(meta=lambda k: meta.get(k), set_meta=lambda k, v: meta.__setitem__(k, v))
    log = Mock()
    ns = dict(time=time, dt=__import__('datetime'), core=types.SimpleNamespace(db=db, log=log, TZ=None),
              kino=types.SimpleNamespace(KinoError=type('KinoError', (Exception,), {})), httpx=types.SimpleNamespace(HTTPError=OSError),
              HOLD_KEY='hold', AUTO_KEY='auto', _dw={'run': 5}, pause_seeding=pause, resume_seeding=None)
    exec(compile(ast.fix_missing_locations(ast.Module(body=tree.body, type_ignores=[])), str(source), 'exec'), ns)
    return ns, log


class AutoPauseRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_failure_with_backoff(self):
        calls = []

        async def pause(downloads=False):
            calls.append(downloads)
            if len(calls) <= 3:
                raise OSError('qbit down')
            return 7
        ns, log = throttle_ns(pause)
        deep = {}
        step = ns['_auto_pause_step']
        await step(deep, True)
        self.assertFalse(deep.get('up'))                    # прапорець не ставиться до успіху
        self.assertEqual(deep['fails'], 1)
        self.assertEqual(len(calls), 1)
        await step(deep, True)                              # ще рано — спроби немає
        self.assertEqual(len(calls), 1)
        waits = []
        for _ in range(2):
            deep['retry_at'] = 0
            await step(deep, True)
            waits.append(round(deep['retry_at'] - time.monotonic()))
        self.assertEqual(waits, [60, 180])                  # 20 -> 60 -> 180
        deep['retry_at'] = 0
        await step(deep, True)
        self.assertTrue(deep['up'])
        self.assertEqual(deep['fails'], 0)
        self.assertEqual(log.warning.call_count, 4)         # одне попередження на спробу
        n = len(calls)
        await step(deep, True)                              # після успіху більше не пробуємо
        self.assertEqual(len(calls), n)

    async def test_third_failure_caps_at_180(self):
        async def pause(downloads=False):
            raise OSError('x')
        ns, _ = throttle_ns(pause)
        deep = {'fails': 9}
        await ns['_auto_pause_step'](deep, True)
        self.assertEqual(round(deep['retry_at'] - time.monotonic()), 180)


if __name__ == '__main__':
    unittest.main()
