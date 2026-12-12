import asyncio
import importlib.util
import os
import sqlite3
import sys
import types
import unittest
from unittest import mock
from pathlib import Path


class Database:
    def __init__(self):
        self.c = sqlite3.connect(':memory:')
        self.c.row_factory = sqlite3.Row

    def q(self, sql, params=()):
        return self.c.execute(sql, params).fetchall()

    def x(self, sql, params=()):
        self.c.execute(sql, params)
        self.c.commit()


class Response:
    status_code = 200

    async def aread(self):
        return b'{"Response":"True","imdbRating":"8.7"}'

    async def aclose(self):
        pass


class Transport:
    calls = 0

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def handle_async_request(self, request):
        type(self).calls += 1
        return Response()


class OMDbTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = Database()
        modules = {'kino': types.ModuleType('kino'), 'kinorecs': types.ModuleType('kinorecs'),
                   'web': types.ModuleType('web')}
        modules['web'].core = types.SimpleNamespace(db=self.db)
        modules['web'].esc = str
        self.module_patch = mock.patch.dict(sys.modules, modules)
        self.module_patch.start()
        spec = importlib.util.spec_from_file_location('omdb_test_kinotmdb', Path(__file__).resolve().parents[1] / 'kinotmdb.py')
        self.tm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tm)
        self.addCleanup(self.module_patch.stop)
        Transport.calls = 0

    async def test_no_key_makes_no_request(self):
        with mock.patch.dict(os.environ, {'OMDB_API_KEY': ''}), mock.patch.object(self.tm.httpx, 'AsyncHTTPTransport', Transport):
            info = {'imdb': 'tt1234567'}
            self.assertEqual(await self.tm.with_imdb_rating(info), info)
            self.assertEqual(Transport.calls, 0)

    async def test_rating_cached_and_facts_labeled(self):
        with mock.patch.dict(os.environ, {'OMDB_API_KEY': 'test-key'}), mock.patch.object(self.tm.httpx, 'AsyncHTTPTransport', Transport):
            info = {'imdb': 'tt1234567', 'kind': 'movie', 'id': 2}
            one = await self.tm.with_imdb_rating(info)
            two = await self.tm.with_imdb_rating(info)
            self.assertEqual(one['imdb_rating'], 8.7)
            self.assertEqual(two['imdb_rating'], 8.7)
            self.assertEqual(Transport.calls, 1)
            self.assertIn('8,7 IMDb', self.tm.facts(one))

    async def test_daily_limit_and_bad_id(self):
        with mock.patch.dict(os.environ, {'OMDB_API_KEY': 'test-key'}), mock.patch.object(self.tm.httpx, 'AsyncHTTPTransport', Transport):
            self.tm.OMDB_DAILY_LIMIT = 0
            self.assertIsNone((await self.tm.with_imdb_rating({'imdb': 'tt1234567'}))['imdb_rating'])
            self.assertEqual(await self.tm.with_imdb_rating({'imdb': '../secret'}), {'imdb': '../secret'})
            self.assertEqual(Transport.calls, 0)

    async def test_slow_service_does_not_hold_page(self):
        async def slow(info):
            await asyncio.sleep(0.8)
            return {**info, 'imdb_rating': 8.7}

        with mock.patch.dict(os.environ, {'OMDB_API_KEY': 'test-key'}), mock.patch.object(self.tm, '_load_imdb_rating', slow):
            info = {'imdb': 'tt1234567'}
            start = asyncio.get_running_loop().time()
            result = await self.tm.with_imdb_rating(info)
            self.assertTrue(result['imdb_pending'])
            self.assertIn('data-imdb-rating="tt1234567"', self.tm.imdb_placeholder(result))
            self.assertLess(asyncio.get_running_loop().time() - start, 0.7)
            await self.tm._omdb_tasks['tt1234567']

    async def test_two_movies_wait_for_turn(self):
        class SlowTransport(Transport):
            calls = 0
            active = 0
            max_active = 0
            async def handle_async_request(self, request):
                type(self).active += 1
                type(self).max_active = max(type(self).max_active, type(self).active)
                await asyncio.sleep(0.1)
                result = await super().handle_async_request(request)
                type(self).active -= 1
                return result

        with mock.patch.dict(os.environ, {'OMDB_API_KEY': 'test-key'}), mock.patch.object(self.tm.httpx, 'AsyncHTTPTransport', SlowTransport):
            results = await asyncio.gather(self.tm.with_imdb_rating({'imdb': 'tt1234567'}),
                                           self.tm.with_imdb_rating({'imdb': 'tt7654321'}))
            self.assertEqual([r['imdb_rating'] for r in results], [8.7, 8.7])
            self.assertEqual(SlowTransport.calls, 2)
            self.assertEqual(SlowTransport.max_active, 2)
            budget = self.db.q("SELECT data FROM kino_tmdb WHERE key LIKE 'omdb-budget:%'")
            self.assertEqual(__import__('json').loads(budget[0]['data'])['n'], 2)


if __name__ == '__main__':
    unittest.main()
