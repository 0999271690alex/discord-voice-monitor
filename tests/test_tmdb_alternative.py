"""Точні альтернативні назви не повинні приводити до чужого фільму."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


class AlternativeTests(unittest.TestCase):
    def test_exact_alias_and_year(self):
        kino = types.ModuleType('kino')
        kino.TMDB_TOKEN = 'test'
        kino.KinoError = type('KinoError', (Exception,), {})
        async def search(title, client):
            return [{'id': 1058424, 'kind': 'movie', 'title': 'Надія', 'original': '호프', 'year': 2026}]
        kino.tmdb_search = search
        httpx = types.ModuleType('httpx')
        httpx.HTTPError = type('HTTPError', (Exception,), {})
        class Response:
            status_code = 200
            def json(self):
                return {'titles': [{'title': 'Hopeu'}]}
        class Client:
            async def get(self, *args, **kwargs):
                return Response()
        with patch.dict(sys.modules, {'kino': kino, 'httpx': httpx}):
            spec = importlib.util.spec_from_file_location('kino_engine_alt_test', Path(__file__).resolve().parents[1] / 'kino_engine.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertEqual(asyncio.run(module.find_tmdb('Hopeu (2026) WEB-DL', Client()))['id'], 1058424)
            self.assertIsNone(asyncio.run(module.find_tmdb('Hopeu (2025) WEB-DL', Client())))
            self.assertIsNone(asyncio.run(module.find_tmdb('Hope (2026) WEB-DL', Client())))


if __name__ == '__main__':
    unittest.main()
