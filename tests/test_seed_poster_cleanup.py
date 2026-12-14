import ast
import asyncio
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest


class PosterCleanupTest(unittest.TestCase):
    def test_unseed_preserves_only_posters_referenced_by_live_items(self):
        source = Path(__file__).resolve().parents[1] / 'kino_engine.py'
        tree = ast.parse(source.read_text(encoding='utf-8'))
        function = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_unseed')
        module = ast.Module(body=[function], type_ignores=[])

        class DB:
            def __init__(self):
                self.conn = sqlite3.connect(':memory:')
                self.conn.execute('CREATE TABLE kino_items (poster TEXT, state TEXT)')

            def q(self, sql, params=()):
                return self.conn.execute(sql, params).fetchall()

            def x(self, *_args):
                pass

            def set_meta(self, *_args):
                pass

        class Q:
            async def call(self, *args, **kwargs):
                pass

            async def delete(self, *args, **kwargs):
                pass

        for referenced, state in [(True, 'ready'), (True, 'removed'), (False, 'ready')]:
            with self.subTest(referenced=referenced, state=state), tempfile.TemporaryDirectory() as folder:
                db = DB()
                if referenced:
                    db.conn.execute('INSERT INTO kino_items VALUES (?, ?)', ('/kino/seed/poster/700709', state))
                for ext in ('.img', '.type'):
                    Path(folder, '700709' + ext).write_text('test')
                ns = {'os': os, 'SEED_POSTERS': folder, 'SEED_TAG': 'autoseed', 'qbit': Q,
                      'seed_tid': lambda t: '700709', 'seedlog_gone': lambda *_: None,
                      'adopted_iid': lambda *_: None, 'seed_claimed': lambda *_: False, 'time': __import__('time')}
                exec(compile(ast.fix_missing_locations(module), str(source), 'exec'), ns)
                asyncio.run(ns['_unseed'](db, {'hash': 'x'}))
                for ext in ('.img', '.type'):
                    self.assertEqual(Path(folder, '700709' + ext).exists(), referenced and state == 'ready')


if __name__ == '__main__':
    unittest.main()
