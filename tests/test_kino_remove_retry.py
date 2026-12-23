"""Видалення, коли qBittorrent чи воркер мовчить: з каталогу прибираємо одразу, файли — згодом."""
import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import httpx  # noqa: E402

import kino  # noqa: E402
import kino_engine as E  # noqa: E402
from tests.test_failed_processing_seed import Database  # noqa: E402

T = 1_000_000
DOWN = httpx.ConnectError("down")


class RemoveRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Database()
        self.db.x("DELETE FROM kino_items")
        self.add(1, "h", "ready", 1)
        self.clock = T
        self.torrents = [{"hash": "h", "tags": "k1", "added_on": T - 100}]
        self.qbit = SimpleNamespace(delete=AsyncMock(), all=AsyncMock(side_effect=lambda: self.torrents))
        self.worker = AsyncMock(return_value={"ok": True})
        for target, name, value in ((E, "qbit", lambda: self.qbit), (E, "now", lambda: self.clock),
                                    (E, "watch_handover", lambda *_: None), (E, "_ADD_LOCK", asyncio.Lock()),
                                    (kino, "worker", self.worker)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def add(self, iid, h, state, seeding):
        self.db.x("INSERT INTO kino_items(id, hash, state, seeding) VALUES(?,?,?,?)", (iid, h, state, seeding))

    def pending(self, iid=1):
        raw = self.db.meta(f"kinoclean:{iid}")
        return json.loads(raw) if raw else None

    def state(self, iid=1):
        return self.db.q("SELECT state, seeding FROM kino_items WHERE id=?", (iid,))[0]

    async def retry(self):
        self.clock += E.CLEAN_RETRY + 1
        await E.cleanup_pending(self.db)

    async def test_success_leaves_nothing_pending(self):
        await E.remove(self.db, 1)
        self.qbit.delete.assert_awaited_once_with("h", files=True)
        self.assertEqual(self.worker.await_args.kwargs["json"], {"id": "k1"})
        self.assertIsNone(self.pending())

    async def test_both_down_then_retried(self):
        self.qbit.delete.side_effect = DOWN
        self.worker.side_effect = DOWN
        await E.remove(self.db, 1)
        self.assertEqual((self.state()["state"], self.state()["seeding"]), ("removed", 0))
        self.assertTrue(self.pending()["torrent"] and self.pending()["worker"])
        await E.cleanup_pending(self.db)                    # ще не час
        self.assertEqual(self.qbit.delete.await_count, 1)
        self.qbit.delete.side_effect = self.worker.side_effect = None
        await self.retry()
        self.assertEqual((self.qbit.delete.await_count, self.worker.await_count), (2, 2))
        self.assertIsNone(self.pending())

    async def test_worker_error_reply_keeps_only_worker_part(self):
        self.worker.side_effect = kino.KinoError("ще перетворюється")
        await E.remove(self.db, 1)
        self.assertFalse(self.pending()["torrent"])
        self.assertTrue(self.pending()["worker"])
        self.worker.side_effect = ValueError("не JSON")
        await self.retry()
        self.assertTrue(self.pending()["worker"])
        self.worker.side_effect = None
        await self.retry()
        self.assertIsNone(self.pending())
        self.assertEqual(self.qbit.delete.await_count, 1)

    async def fail_torrent(self):
        self.qbit.delete.side_effect = DOWN
        await E.remove(self.db, 1)
        self.qbit.delete.reset_mock(side_effect=True)

    async def test_re_added_item_keeps_torrent(self):
        await self.fail_torrent()
        self.add(2, "h", "downloading", 0)
        await self.retry()
        self.qbit.delete.assert_not_awaited()
        self.assertIsNone(self.pending())

    async def test_shared_with_other_item_keeps_torrent(self):
        self.add(2, "h", "ready", 1)
        await E.remove(self.db, 1)
        self.qbit.delete.assert_not_awaited()
        self.assertIsNone(self.pending())

    async def test_newer_or_autoseed_torrent_is_not_deleted(self):
        for torrent in ({"hash": "h", "tags": "k1", "added_on": T + 200},
                        {"hash": "h", "tags": "autoseed, tl5", "added_on": T - 100}):
            with self.subTest(torrent=torrent):
                self.clock = T
                await self.fail_torrent()
                self.torrents = [torrent]
                await self.retry()
                self.qbit.delete.assert_not_awaited()
                self.assertIsNone(self.pending())

    async def test_torrent_already_gone(self):
        await self.fail_torrent()
        self.torrents = []
        await self.retry()
        self.qbit.delete.assert_not_awaited()
        self.assertIsNone(self.pending())

    async def test_live_item_is_never_cleaned(self):
        await self.fail_torrent()
        self.db.x("UPDATE kino_items SET state='ready' WHERE id=1")
        self.worker.reset_mock()
        await self.retry()
        self.qbit.delete.assert_not_awaited()
        self.worker.assert_not_awaited()
        self.assertIsNone(self.pending())

    async def test_failed_add_marked_error_is_still_cleaned(self):
        self.worker.side_effect = DOWN
        await E.remove(self.db, 1)                          # finish(): remove(), а потім _err()
        self.db.x("UPDATE kino_items SET state='error' WHERE id=1")
        self.worker.side_effect = None
        await self.retry()
        self.assertEqual(self.worker.await_count, 2)
        self.assertIsNone(self.pending())

    async def test_dead_worker_is_tried_once_per_pass(self):
        self.add(2, "g", "ready", 0)
        self.worker.side_effect = DOWN
        await E.remove(self.db, 1)
        await E.remove(self.db, 2)
        self.worker.reset_mock()
        await self.retry()
        self.assertEqual(self.worker.await_count, 1)
        self.assertTrue(self.pending(1) and self.pending(2))


if __name__ == "__main__":
    unittest.main()
