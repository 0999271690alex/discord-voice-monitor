"""Паралельні потоки резервують добовий ліміт до початку передачі."""
import asyncio
import importlib.util
import pathlib
import sys
import time
import types
import unittest
from unittest.mock import patch


class SpeedReservationTests(unittest.TestCase):
    def test_parallel_requests_reserve_and_release(self):
        fastapi = types.ModuleType('fastapi')
        fastapi.Request = object
        responses = types.ModuleType('fastapi.responses')
        class Response:
            def __init__(self, content=None, status_code=200, **kwargs):
                self.content, self.status_code = content, status_code
        class Stream(Response):
            def __init__(self, content, **kwargs):
                super().__init__(content, **kwargs)
        responses.HTMLResponse = responses.JSONResponse = Response
        responses.StreamingResponse = Stream
        web = types.ModuleType('web')
        web.app = types.SimpleNamespace(post=lambda *a, **k: lambda f: f,
                                        get=lambda *a, **k: lambda f: f)
        web.core = types.SimpleNamespace(db=types.SimpleNamespace(
            c=types.SimpleNamespace(executescript=lambda *_: None),
            q=lambda *_: [{'ts': time.time(), 'bytes': 120 * 1024 * 1024}]))
        web.esc = str
        modules = {'fastapi': fastapi, 'fastapi.responses': responses,
                   'web': web, 'kinonew': types.ModuleType('kinonew'),
                   'kinoweb': types.ModuleType('kinoweb')}
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location('speed_tested',
                pathlib.Path(__file__).resolve().parents[1] / 'kinospeed.py')
            speed = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(speed)
            speed._who = lambda request: 1
            speed.K.client_ip = lambda request: '127.0.0.1'
            speed._active['t'] = {'uid': 1, 'ip': '127.0.0.1', 'ts': time.time(),
                                  'done': False, 'dl': 0, 'promised': 0,
                                  'open': 0, 'bytes': 0, 't_first': None, 't_last': None}
            async def run():
                first = await speed.speed_dl(object(), 't', 20)
                second = await speed.speed_dl(object(), 't', 20)
                self.assertIsInstance(first, Stream)
                self.assertEqual(second.status_code, 429)
                await first.content.__anext__()
                await first.content.aclose()
                self.assertLessEqual(speed._used('127.0.0.1', time.time()), 121 * speed.MB)
            asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
