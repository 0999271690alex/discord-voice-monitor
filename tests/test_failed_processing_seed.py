"""Помилка підготовки не дозволяє автороздавачу стерти оригінал."""
import ast
import asyncio
import json
import logging
import sqlite3
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock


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

    def meta(self, key):
        row = self.connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self.connection.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (key, value))


def functions(namespace):
    tree = ast.parse((Path(__file__).resolve().parents[1] / "kino_engine.py").read_text(encoding="utf8"))
    tree.body = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and node.name in ("adopted_iid", "seed_claimed", "_unseed", "remove", "_cleanup",
                                                                              "_retag_existing", "adopt_seed", "_marker_fresh")]
    namespace.setdefault("watch_handover", lambda *_: None)    # перенесення прогресу версій тут не перевіряємо
    namespace.update(json=json, log=logging.getLogger("test"), now=lambda: int(time.time()), _ADD_LOCK=asyncio.Lock(),
                     CLEAN_KEY="kinoclean:", CLEAN_RETRY=300)
    exec(compile(ast.fix_missing_locations(tree), "<kino_engine>", "exec"), namespace)


class FailedProcessingSeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_any_failed_seed_is_protected_from_automatic_deletion(self):
        db = Database()
        db.x("UPDATE kino_items SET stage='network_error' WHERE id=1")
        qbit = SimpleNamespace(call=AsyncMock(), delete=AsyncMock())
        namespace = {"__builtins__": __builtins__, "qbit": lambda: qbit, "seedlog_gone": lambda *_: None,
                     "seed_tid": lambda _: 0, "SEED_TAG": "test", "time": time, "ADOPT_FRESH": 600}
        functions(namespace)
        self.assertTrue(await namespace['_unseed'](db, {'hash': 'hash'}))
        qbit.delete.assert_not_awaited()

    async def test_adopted_iid_counts_error_only_for_failed_processing(self):
        db = Database()
        ns = {"__builtins__": __builtins__}
        functions(ns)
        self.assertEqual(ns["adopted_iid"](db, "hash"), 1)
        db.x("UPDATE kino_items SET stage=NULL WHERE id=1")        # покинута спроба (kino_abandon) — не «забрана»
        self.assertIsNone(ns["adopted_iid"](db, "hash"))

    async def test_seedhold_protects_files_before_record_exists(self):
        db = Database()
        db.x("DELETE FROM kino_items")
        db.set_meta("seedadopting:hash", str(int(time.time())))    # adopt_seed вже почав, запису ще нема
        qbit = SimpleNamespace(call=AsyncMock(), delete=AsyncMock())
        ns = {"__builtins__": __builtins__, "qbit": lambda: qbit, "seedlog_gone": lambda *_: None,
              "seed_tid": lambda _: 0, "SEED_TAG": "autoseed", "time": time, "ADOPT_FRESH": 600}
        functions(ns)
        self.assertTrue(await ns["_unseed"](db, {"hash": "hash"}))
        qbit.delete.assert_not_awaited()
        qbit.call.assert_awaited()                                 # лише зняли теги
        self.assertIsNone(db.meta("seeddel:hash"))
        db.x("DELETE FROM kino_items")
        db.x("DELETE FROM meta")
        db.set_meta("seedhold:hash", "1")                          # застаріла мітка після видалення фільму нічого не тримає
        self.assertFalse(await ns["_unseed"](db, {"hash": "hash"}))  # ніхто не забрав — файли видаляємо
        qbit.delete.assert_awaited_once_with("hash", files=True)

    async def test_adopt_seed_writes_hold_before_any_await(self):
        db = Database()
        db.x("DELETE FROM kino_items")
        seen = {}

        async def inner(db_, gid, uid, h, t, q):
            seen["hold"] = db_.meta(f"seedadopting:{h}")
            raise RuntimeError("fail")

        qbit = SimpleNamespace(all=AsyncMock(return_value=[{"hash": "h", "tags": "autoseed"}]))
        ns = {"__builtins__": __builtins__, "qbit": lambda: qbit, "SEED_TAG": "autoseed", "_adopt_seed": inner,
              "kino": SimpleNamespace(KinoError=Exception), "time": time, "ADOPT_FRESH": 600}
        functions(ns)
        with self.assertRaises(RuntimeError):
            await ns["adopt_seed"](db, 1, 2, "h")
        self.assertTrue(seen["hold"])
        self.assertIsNone(db.meta("seedadopting:h"))               # мітку знято завжди (finally)
        db.set_meta("seeddel:h", str(int(time.time())))            # саме зараз прибирають — не переносимо
        with self.assertRaises(Exception) as ctx:
            await ns["adopt_seed"](db, 1, 2, "h")
        self.assertIn("прибирають", str(ctx.exception))
        db.x("DELETE FROM meta")
        db.set_meta("seedadopting:h", str(int(time.time())))       # уже переносять (подвійний клік)
        with self.assertRaises(Exception) as ctx:
            await ns["adopt_seed"](db, 1, 2, "h")
        self.assertIn("переносять", str(ctx.exception))

    async def test_retag_existing_torrent_after_abandoned_attempt(self):
        qbit = SimpleNamespace(all=AsyncMock(return_value=[{"hash": "h"}]), call=AsyncMock())
        db = SimpleNamespace(set_meta=Mock())
        ns = {"__builtins__": __builtins__, "qbit": lambda: qbit, "SEED_TAG": "autoseed"}
        functions(ns)
        self.assertTrue(await ns["_retag_existing"](db, "h", 7))
        db.set_meta.assert_not_called()
        qbit.all.return_value = [{"hash": "h", "tags": "autoseed, k3"}]         # роздача роздавача
        qbit.call.reset_mock()
        self.assertTrue(await ns["_retag_existing"](db, "h", 7))
        db.set_meta.assert_called_once_with("seedhold:h", "1")
        qbit.call.assert_awaited_once_with("POST", "/torrents/addTags", data={"hashes": "h", "tags": "k7"})
        qbit.call.reset_mock()
        self.assertFalse(await ns["_retag_existing"](db, "other", 7))
        qbit.call.assert_not_awaited()

    async def test_auto_unseed_preserves_original_but_explicit_remove_deletes(self):
        db = Database()
        qbit = SimpleNamespace(call=AsyncMock(), delete=AsyncMock())
        namespace = {"__builtins__": __builtins__, "qbit": lambda: qbit, "seedlog_gone": lambda *_: None,
                     "seed_tid": lambda _: 0, "SEED_TAG": "test", "torrent_shared": lambda *_: False, "time": time, "ADOPT_FRESH": 600,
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
