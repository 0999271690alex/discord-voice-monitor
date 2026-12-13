"""Помилка підготовки не дозволяє автороздавачу стерти оригінал."""
import ast
import asyncio
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            CREATE TABLE kino_items(id INTEGER PRIMARY KEY, hash TEXT, state TEXT, stage TEXT, seeding INTEGER, poster TEXT);
            CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO kino_items VALUES(1, 'hash', 'error', 'failed_processing', 1, NULL);
        """)

    def q(self, sql, params=()):
        return self.connection.execute(sql, params).fetchall()

    def x(self, sql, params=()):
        return self.connection.execute(sql, params).rowcount


def functions(namespace):
    tree = ast.parse((Path(__file__).resolve().parents[1] / "kino_engine.py").read_text(encoding="utf8"))
    tree.body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name in ("adopted_iid", "_unseed", "remove")]
    exec(compile(ast.fix_missing_locations(tree), "<kino_engine>", "exec"), namespace)


class FailedProcessingSeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_unseed_preserves_original_but_explicit_remove_deletes(self):
        db = Database()
        qbit = SimpleNamespace(call=AsyncMock(), delete=AsyncMock())
        namespace = {"__builtins__": __builtins__, "qbit": lambda: qbit, "seedlog_gone": lambda *_: None,
                     "seed_tid": lambda _: 0, "SEED_TAG": "test", "torrent_shared": lambda *_: False,
                     "kino": SimpleNamespace(worker=AsyncMock(), KinoError=Exception),
                     "httpx": SimpleNamespace(AsyncClient=lambda: FakeClient(), HTTPError=Exception)}
        functions(namespace)
        self.assertTrue(await namespace["_unseed"](db, {"hash": "hash"}))
        qbit.delete.assert_not_awaited()
        await namespace["remove"](db, 1)
        qbit.delete.assert_awaited_once_with("hash", files=True)
        self.assertEqual(db.q("SELECT state FROM kino_items WHERE id=1")[0]["state"], "removed")


class FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


if __name__ == "__main__":
    unittest.main()
