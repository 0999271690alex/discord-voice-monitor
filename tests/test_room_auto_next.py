"""Ізольовані перевірки переходу кімнати без мережі та живої бази."""
import ast
import asyncio
import itertools
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock


class Disconnect(Exception):
    code = 1000


class Socket:
    def __init__(self, *messages):
        self.messages, self.sent, self.headers = list(messages), [], {}

    async def receive_json(self):
        if not self.messages:
            raise Disconnect()
        return self.messages.pop(0)

    async def send_json(self, msg):
        self.sent.append(msg)


def isolated():
    source = Path(__file__).resolve().parents[1] / 'kinoweb.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    tree.body = [node for node in tree.body if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name in ('Room', 'room_session', 'room_away', 'clamp')]
    namespace = dict(asyncio=asyncio, time=time, itertools=itertools, WebSocket=Socket,
                     WebSocketDisconnect=Disconnect, rooms={}, _auto_next_starts={}, _cids=itertools.count(1),
                     rooms_restore=lambda key: None, rooms_save=lambda **kw: None,
                     roomlog=lambda *args: None, kinofun=types.SimpleNamespace(live_update=lambda *a, **k: None),
                     W=types.SimpleNamespace(dirs=types.SimpleNamespace(name=lambda uid: str(uid), avatar=lambda *a: '')),
                     primary_id=lambda iid, n: iid,
                     item=lambda iid: {'id': iid, 'state': 'ready', 'kind': 'series', 'files': [{'n': 0, 'duration': 100}, {'n': 1, 'duration': 100}]},
                     meta_of=lambda item: item, all_episodes=lambda item: [{'iid': 1, 'n': 0}, {'iid': 1, 'n': 1}],
                     pick_episode=lambda uid, iid, files, n: (None, files[n], 37 if uid == 1 else 92),
                     next_episode=lambda item, n: (1, 1) if n == 0 else None,
                     _away={}, _away_tasks=set(), LEAVE_QUIT=10, LEAVE_LOST=60, QUIT_CODES=(1000, 1001),
                     STALE_ACT=2, SEEK_HOLD=10)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0)] + tree.body, type_ignores=[])), str(source), 'exec'), namespace)
    return namespace


class RoomTransitionTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_transition_reserves_initiator_resume(self):
        ns = isolated()
        initiator = Socket({'t': 'hello', 'auto_next_v1': True, 'follow_episodes': True},
                           {'t': 'episode_change', 'iid': 1, 'n': 1})
        await ns['room_session'](initiator, 1, (1, 0), True)
        self.assertEqual(ns['_auto_next_starts'][(1, 1)][1], 37)
        follower = Socket({'t': 'hello', 'pos': 92, 'playing': True})
        await ns['room_session'](follower, 2, (1, 1), True)
        state = next(m for m in follower.sent if m.get('t') == 'state')
        self.assertEqual(state['pos'], 37)

    async def test_manual_transition_does_not_override_existing_room(self):
        ns = isolated()
        target = ns['Room']()
        target.peers[Socket()] = 2
        target.pos = 93
        ns['rooms'][(1, 1)] = target
        await ns['room_session'](Socket({'t': 'hello', 'auto_next_v1': True},
                                        {'t': 'episode_change', 'iid': 1, 'n': 1}), 1, (1, 0), True)
        self.assertEqual(target.pos, 93)
        self.assertNotIn((1, 1), ns['_auto_next_starts'])

    async def test_automatic_transition_starts_playing(self):
        ns = isolated()
        source = Socket({'t': 'hello', 'pos': 100, 'playing': True, 'auto_next_v1': True, 'follow_episodes': True},
                        {'t': 'auto_next'})
        await ns['room_session'](source, 1, (1, 0), True)
        self.assertTrue(ns['_auto_next_starts'][(1, 1)][2])
        target = Socket({'t': 'hello', 'pos': 80, 'playing': False})
        await ns['room_session'](target, 2, (1, 1), True)
        state = next(m for m in target.sent if m.get('t') == 'state')
        self.assertTrue(state['playing'])
        self.assertLess(state['pos'], 1)
