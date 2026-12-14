"""Попередження є доказом доставки і не зникає при збої qBittorrent."""
import ast
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


class DB:
    def __init__(self, meta=None):
        self.data = meta or {}

    def meta(self, key):
        return self.data.get(key)

    def x(self, sql, params=()):
        self.data.pop(params[0], None)

    def set_meta(self, key, value):
        self.data[key] = value


def load_functions(names, namespace):
    tree = ast.parse((Path(__file__).resolve().parents[1] / 'kino_engine.py').read_text(encoding='utf8'))
    tree.body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    exec(compile(ast.fix_missing_locations(tree), '<kino_engine>', 'exec'), namespace)


class PendingTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_delivered_notice_for_matching_torrent_instance(self):
        qbit = SimpleNamespace(all=AsyncMock(return_value=[
            {'hash': 'a', 'tags': 'autoseed', 'added_on': 100, 'name': 'Фільм'},
            {'hash': 'b', 'tags': 'autoseed', 'added_on': 200, 'name': 'Застаріле'},
            {'hash': 'c', 'tags': 'autoseed', 'added_on': 300, 'name': 'Без повідомлення'},
        ]))
        db = DB({'seednotice:a': json.dumps({'added': 100, 'until': 500, 'reason': 'мало глядачів'}),
                 'seednotice:b': json.dumps({'added': 199, 'until': 500})})
        ns = {'__builtins__': __builtins__, 'json': json, 'time': time, 'qbit': lambda: qbit,
              'SEED_TAG': 'autoseed', 'seed_tid': lambda _: None, 'adopted_iid': lambda *_: None}
        load_functions({'seed_notice_deadline', 'seed_pending'}, ns)
        result = await ns['seed_pending'](db)
        self.assertEqual([(x['hash'], x['until'], x['reason']) for x in result], [('a', 500, 'мало глядачів')])

    async def test_failed_qbit_delete_retains_notice_and_seedhold(self):
        qbit = SimpleNamespace(delete=AsyncMock(side_effect=RuntimeError('offline')))
        db = DB({'seednotice:a': 'delivered', 'seedhold:a': '1'})
        ns = {'__builtins__': __builtins__, 'qbit': lambda: qbit, 'seed_tid': lambda _: None,
              'adopted_iid': lambda *_: None, 'seed_claimed': lambda *_: False, 'time': __import__('time'), 'seedlog_gone': lambda *_: self.fail('logged failed deletion')}
        load_functions({'_unseed'}, ns)
        with self.assertRaises(RuntimeError):
            await ns['_unseed'](db, {'hash': 'a'})
        self.assertEqual(db.meta('seednotice:a'), 'delivered')
        self.assertEqual(db.meta('seedhold:a'), '1')


if __name__ == '__main__':
    unittest.main()
