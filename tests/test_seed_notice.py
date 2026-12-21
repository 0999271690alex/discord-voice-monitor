import ast
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kino_engine


class DB:
    def __init__(self):
        self.data = {}

    def meta(self, key):
        return self.data.get(key)

    def set_meta(self, key, value):
        self.data[key] = value

    def x(self, sql, params):
        if sql == "DELETE FROM meta WHERE key=?":
            self.data.pop(params[0], None)

    def q(self, sql, params=()):
        return []


class FakeQbit:
    def __init__(self, torrents):
        self.torrents = torrents

    async def all(self):
        return self.torrents

    async def call(self, *_args):
        return SimpleNamespace(json=lambda: {"server_state": {}})


class NoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 2_000_000
        self.db = DB()
        self.torrent = {"hash": "a" * 40, "tags": "autoseed", "added_on": self.now - 4 * kino_engine.DAY,
                        "completion_on": self.now - 3 * kino_engine.DAY, "progress": 1,
                        "num_incomplete": 0, "name": "Example", "uploaded": 0}
        self.qbit = FakeQbit([self.torrent])

    async def test_quiet_and_incomplete_need_notice_then_twelve_hours(self):
        for progress in (1, 0.5):
            with self.subTest(progress=progress):
                self.torrent["progress"] = progress
                self.db = DB()
                deleted = []
                async def unseed(db, torrent):
                    deleted.append(torrent["hash"])
                    return False
                with patch.object(kino_engine, "qbit", return_value=self.qbit), \
                     patch.object(kino_engine.kino, "configured", return_value=True), \
                     patch.object(kino_engine, "SEED_ON", True), patch.object(kino_engine, "SEED_COUNT", 0), \
                     patch.object(kino_engine, "snap_uploads"), patch.object(kino_engine, "seed_rate", return_value=0), \
                     patch.object(kino_engine, "_unseed", side_effect=unseed), \
                     patch.object(kino_engine.time, "time", return_value=self.now):
                    warnings = await kino_engine.seed_warnings(self.db)
                    self.assertEqual(len(warnings), 1)
                    await kino_engine.autoseed(self.db, 1)
                    self.assertEqual(deleted, [])
                    self.db.set_meta("seednotice:" + self.torrent["hash"], json.dumps(
                        {"added": self.torrent["added_on"], "until": self.now + 12 * 3600}))
                    await kino_engine.autoseed(self.db, 1)
                    self.assertEqual(deleted, [])
                with patch.object(kino_engine, "qbit", return_value=self.qbit), \
                     patch.object(kino_engine.kino, "configured", return_value=True), \
                     patch.object(kino_engine, "SEED_ON", True), patch.object(kino_engine, "SEED_COUNT", 0), \
                     patch.object(kino_engine, "snap_uploads"), patch.object(kino_engine, "seed_rate", return_value=0), \
                     patch.object(kino_engine, "_unseed", side_effect=unseed), \
                     patch.object(kino_engine.time, "time", return_value=self.now + 12 * 3600):
                    await kino_engine.autoseed(self.db, 1)
                    self.assertEqual(deleted, [self.torrent["hash"]])

    async def test_keep_clears_notice_and_prevents_deletion(self):
        h = self.torrent["hash"]
        self.db.set_meta("seednotice:" + h, json.dumps({"added": self.torrent["added_on"], "until": self.now}))
        with patch.object(kino_engine.time, "time", return_value=self.now):
            kino_engine.seed_keep(self.db, h, 3)
        self.assertIsNone(self.db.meta("seednotice:" + h))
        self.assertEqual(int(self.db.meta("seedkeep:" + h)), self.now + 3 * kino_engine.DAY)
        with patch.object(kino_engine, "qbit", return_value=self.qbit), \
             patch.object(kino_engine.time, "time", return_value=self.now):
            self.assertEqual(await kino_engine.seed_warnings(self.db), [])
        with patch.object(kino_engine, "qbit", return_value=self.qbit), \
             patch.object(kino_engine.kino, "configured", return_value=True), \
             patch.object(kino_engine, "SEED_ON", True), patch.object(kino_engine, "SEED_COUNT", 0), \
             patch.object(kino_engine, "snap_uploads"), patch.object(kino_engine, "seed_rate", return_value=0), \
             patch.object(kino_engine, "_unseed") as unseed, \
             patch.object(kino_engine.time, "time", return_value=self.now + 60):
            await kino_engine.autoseed(self.db, 1)
            unseed.assert_not_called()

    async def test_expired_and_active_and_unrelated_torrents(self):
        h = self.torrent["hash"]
        self.torrent.update(added_on=self.now - 11 * kino_engine.DAY, completion_on=self.now - 3600,
                            num_incomplete=8, progress=1)
        with patch.object(kino_engine, "qbit", return_value=self.qbit), \
             patch.object(kino_engine.time, "time", return_value=self.now), \
             patch.object(kino_engine, "seed_good", return_value=False):
            self.assertEqual(len(await kino_engine.seed_warnings(self.db)), 1)
            self.torrent["tags"] = "not-autoseed"
            self.assertEqual(await kino_engine.seed_warnings(self.db), [])
            self.torrent["tags"] = "autoseed"
            self.torrent["added_on"] = self.now - kino_engine.DAY
            self.assertEqual(await kino_engine.seed_warnings(self.db), [])

    async def test_failed_discord_send_does_not_record_notice(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "bot.py").read_text(encoding="utf-8"))
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "seed_warn_send")
        ns = {"kino_engine": kino_engine, "db": self.db,
              "discord": SimpleNamespace(utils=SimpleNamespace(escape_markdown=lambda s: s),
                                         ui=SimpleNamespace(View=lambda **kw: SimpleNamespace(add_item=lambda x: None)),
                                         AllowedMentions=SimpleNamespace(none=lambda: None)),
              "SEED_BTNS": {"keep3": None}, "SeedBtn": lambda *a: None,
              "kino": SimpleNamespace(gb=lambda x: "0"), "time": kino_engine.time, "json": json}
        async def no_film(w):
            return None
        ns["seed_film_embed"] = no_film
        class Channel:
            async def send(self, *args, **kwargs):
                raise RuntimeError("delivery failed")
        ns["bot"] = SimpleNamespace(get_guild=lambda gid: SimpleNamespace(get_channel=lambda cid: Channel()))
        self.db.settings = lambda gid: {"kino_channel": 7}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), "bot.py", "exec"), ns)
        with patch.object(kino_engine, "qbit", return_value=self.qbit), \
             patch.object(kino_engine.time, "time", return_value=self.now):
            with self.assertRaises(RuntimeError):
                await ns["seed_warn_send"](1)
        self.assertIsNone(self.db.meta("seednotice:" + self.torrent["hash"]))
        # Після збою повторний цикл успішно надсилає повідомлення й лише тоді заводить таймер.
        sent = []
        async def successful_send(_self, *args, **kwargs):
            sent.append(args)
        with patch.object(Channel, "send", successful_send), \
             patch.object(kino_engine, "qbit", return_value=self.qbit), \
             patch.object(kino_engine.time, "time", return_value=self.now):
            await ns["seed_warn_send"](1)
        self.assertEqual(len(sent), 1)
        self.assertGreaterEqual(json.loads(self.db.meta("seednotice:" + self.torrent["hash"]))["until"], self.now + 12 * 3600)
        # Стан зберігається в БД, а не в пам'яті фонової задачі після перезапуску.
        restarted = DB()
        restarted.data = self.db.data.copy()
        self.assertEqual(kino_engine.seed_notice_deadline(restarted, self.torrent["hash"], self.torrent["added_on"]),
                         json.loads(self.db.meta("seednotice:" + self.torrent["hash"]))["until"])

    async def test_readded_torrent_and_missing_date_never_inherit_old_notice(self):
        h = self.torrent["hash"]
        self.db.set_meta("seednotice:" + h, json.dumps({"added": self.torrent["added_on"], "until": self.now - 1}))
        self.torrent["added_on"] += 1
        with patch.object(kino_engine, "qbit", return_value=self.qbit), \
             patch.object(kino_engine.kino, "configured", return_value=True), \
             patch.object(kino_engine, "SEED_ON", True), patch.object(kino_engine, "SEED_COUNT", 0), \
             patch.object(kino_engine, "snap_uploads"), patch.object(kino_engine, "seed_rate", return_value=0), \
             patch.object(kino_engine, "_unseed") as unseed, \
             patch.object(kino_engine.time, "time", return_value=self.now):
            await kino_engine.autoseed(self.db, 1)
            unseed.assert_not_called()
            self.assertEqual(len(await kino_engine.seed_warnings(self.db)), 1)
            self.torrent["added_on"] = 0
            await kino_engine.autoseed(self.db, 1)
            unseed.assert_not_called()
            self.assertEqual(await kino_engine.seed_warnings(self.db), [])


class SeedFilmTests(unittest.TestCase):
    def test_tmdb_movie(self):
        meta = {"tmdb": {"id": 603, "kind": "movie", "title": "Матриця", "year": 1999,
                         "poster": "https://image.tmdb.org/t/p/w500/x.jpg"}, "toloka": {"title": "Інша"}}
        f = kino_engine.seed_film(meta, "123", "The.Matrix.1999.1080p")
        self.assertEqual((f["title"], f["year"], f["url"], f["poster"]),
                         ("Матриця", 1999, "https://www.themoviedb.org/movie/603", "https://image.tmdb.org/t/p/w500/x.jpg"))

    def test_tmdb_series(self):
        meta = {"tmdb": {"id": 1395, "kind": "series", "title": "Ласкаво просимо", "year": 2011, "poster": None}}
        f = kino_engine.seed_film(meta, "5", "Show.S01")
        self.assertEqual(f["url"], "https://www.themoviedb.org/tv/1395")
        self.assertEqual(f["poster"], "")

    def test_without_tmdb_uses_toloka_and_release_title(self):
        f = kino_engine.seed_film({"toloka": {"title": "Назва з Толоки", "poster": "/kino/seed/poster/9"}}, "777", "x")
        self.assertEqual((f["title"], f["url"], f["poster"]), ("Назва з Толоки", "https://toloka.to/t777", ""))
        g = kino_engine.seed_film({}, "777", "Some.Film.2020.1080p.WEB-DL")
        self.assertEqual(g["title"], "Some Film")
        self.assertEqual(g["year"], 2020)
        self.assertEqual(g["url"], "https://toloka.to/t777")

    def test_nothing_known(self):
        f = kino_engine.seed_film(None, None, "")
        self.assertEqual((f["url"], f["poster"]), ("", ""))
        bad = kino_engine.seed_film({"tmdb": {"id": "x", "kind": "movie", "title": "T", "poster": "http://evil/p.jpg"}}, "abc", "")
        self.assertEqual((bad["url"], bad["poster"]), ("", ""))


if __name__ == "__main__":
    unittest.main()
