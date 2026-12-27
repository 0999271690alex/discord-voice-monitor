"""Підготовка фільму: загальний відсоток і «скільки лишилось» — воркер, картка Діскорду, сторінка сайту.
bot.py імпортується з тимчасовою базою; ffmpeg, ffprobe, воркер і Discord підмінені."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
with patch.dict(os.environ, {"DB_PATH": os.path.join(_TMP.name, "t.db")}):
    import bot
    import kinoweb
import kino_worker as W  # noqa: E402

SUB = {"text": True, "index": 2, "lang": "ukr", "title": ""}


def info(vcodec="h264", duration=2700, subs=2):
    return {"width": 1920, "height": 1080, "audio": [], "subs": [SUB] * subs, "vcodec": vcodec,
            "duration": duration, "hdr": False}


class Clock:
    """Замість модуля time у воркері: час іде лише тоді, коли його посунув тест."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now


class Arithmetic(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        p = patch.object(W, "time", self.clock)
        p.start()
        self.addCleanup(p.stop)

    def view(self, st):
        out = W.status_view(st)
        json.dumps(out)                                  # відповідь /status мусить серіалізуватись
        self.assertFalse({"t0", "timed"} & set(out))
        return out

    def test_weights(self):
        self.assertEqual(W.weights(info()), (2700, 0.4 * 2700))
        video, sub = W.weights(info("mpeg4"))            # перекодування — у рази важче, субтитри — ні
        self.assertEqual((video, sub), (W.TRANSCODE_W * 2700, 0.4 * 2700))
        self.assertEqual(W.weights(info(duration=0))[0], W.NO_DUR)

    def test_steps_cover_0_to_99_in_order(self):
        infos = [info(), info()]
        st = {}
        o = W.Overall(st, infos)
        end = 0.0
        for w in [2700, 1080, 1080, 2700, 1080, 1080, o.search * W.INTRO_W, o.search * W.OUTRO_W]:
            base, share = o.step(w)
            self.assertAlmostEqual(base, end)
            self.assertEqual(st["pct"], round(base, 1))
            end = base + share
        self.assertAlmostEqual(end, 99)

    def test_eta_unknown_in_first_minute(self):
        st = {"state": "converting"}
        o = W.Overall(st, [info(subs=0)])
        o.step(2700)
        st["pct"] = 20
        self.clock.now += 59
        self.assertEqual(self.view(st)["eta"], 0)
        self.clock.now += 1
        self.assertEqual(self.view(st)["eta"], 240)      # 20% за хвилину → ще 4 хв

    def test_blocking_step_keeps_moving_and_never_passes_its_share(self):
        st = {"state": "converting"}
        o = W.Overall(st, [info()])                      # відео 2700, дві доріжки по 1080
        o.step(2700)
        self.clock.now += 420                            # прохід відео зайняв 7 хв
        o.step(1080, timed=True)
        base, share, _, expect = st["timed"]
        self.assertAlmostEqual(expect, 168, delta=1)     # 0,4 проходу відео
        seen = [self.view(st)]
        self.assertEqual(seen[0]["pct"], round(base, 1))
        for _ in range(20):                              # удвічі й утричі довше, ніж чекали
            self.clock.now += 30
            seen.append(self.view(st))
        pcts = [v["pct"] for v in seen]
        self.assertEqual(pcts, sorted(pcts))
        self.assertLess(pcts[1], pcts[2])
        self.assertLess(pcts[5], pcts[10])               # і після очікуваного часу теж рухається
        self.assertLess(pcts[-1], base + share)
        self.assertTrue(all(v["eta"] > 0 for v in seen[1:]))
        nxt, _ = o.step(1080, timed=True)                # наступний крок — не нижче за вже показане
        self.assertGreaterEqual(self.view(st)["pct"], pcts[-1])
        self.assertAlmostEqual(nxt, base + share)

    def test_not_running_states(self):
        for state in ({"state": "unknown"}, {"state": "queued", "pct": 0}, {"state": "probing", "pct": 0},
                      {"state": "error", "pct": 40, "t0": 1.0, "timed": [40, 10, 1.0, 5]},
                      {"state": "done", "pct": 100, "t0": 1.0}, {}):
            before = dict(state)
            out = self.view(state)
            self.assertEqual(out["eta"], 0)
            self.assertEqual(out.get("pct"), before.get("pct"))
            self.assertEqual(state, before)              # сам стан не чіпаємо


class ConvertProgress(unittest.TestCase):
    """convert() з тривалостями, виміряними на двох 4K-серіях (по дві доріжки субтитрів)."""

    def test_two_episodes(self):
        clock, seen = Clock(), []
        video, subs = iter([420, 360]), iter([167, 110, 210, 140])
        with tempfile.TemporaryDirectory() as root:
            downloads = os.path.join(root, "downloads")
            os.makedirs(downloads)
            for name in ("1.mkv", "2.mkv"):
                open(os.path.join(downloads, name), "wb").close()
            st = {"state": "queued", "phase": "queued", "pct": 0}

            def look():
                seen.append((clock.now - 1000, W.status_view(st)))

            def wait(seconds):                           # «блокуючий» крок: сайт опитує щоп'ять секунд
                for _ in range(int(seconds // 5)):
                    clock.now += 5
                    look()
                clock.now += seconds % 5

            def ffmpeg(cmd, dur, s, base, share, transcode=False):
                total = next(video)
                for t in range(5, total + 1, 5):
                    clock.now += 5
                    s["pct"] = round(base + share * t / total, 1)
                    look()

            def subtitle(*_):
                look()
                wait(next(subs))
                return SimpleNamespace(returncode=0)

            def search(*_):
                look()
                wait(25)

            with patch.object(W, "time", clock), patch.object(W, "DOWNLOADS", downloads), \
                 patch.object(W, "LIBRARY", os.path.join(root, "library")), patch.object(W, "probe", lambda _: info()), \
                 patch.object(W, "run_ffmpeg", ffmpeg), patch.object(W, "extract_subtitle", subtitle), \
                 patch.object(W, "fix_master"), patch("kino_fmp4.fix_dir", return_value=0), \
                 patch.object(W, "find_intros", search), patch.object(W, "find_outros", search):
                W.convert("k1", ["1.mkv", "2.mkv"], st)
                end = clock.now - 1000
                last = W.status_view(st)
        pcts = [v["pct"] for _, v in seen]
        self.assertEqual(pcts, sorted(pcts))             # відсоток ніколи не меншає
        self.assertLess(pcts[-1], 100)
        self.assertEqual((last["state"], last["pct"], last["eta"]), ("done", 100, 0))
        for t, v in seen:
            if t < 60:
                self.assertEqual(v["eta"], 0)
            elif end - t > 240:                          # поки лишається понад 4 хв — похибка не більша за чверть
                self.assertAlmostEqual(v["eta"], end - t, delta=(end - t) / 4, msg=f"на {t:.0f} с: {v}")


class Card(unittest.TestCase):
    def row(self, **kw):
        base = dict(title="T", year=None, kind="movie", state="processing", poster=None, added_by=1, size=1,
                    pct=0.45, eta=0, speed=0, release=None, overview=None, error=None, stage="subtitles", hash="h")
        base.update(kw)
        return base

    def test_processing_card(self):
        text = bot.kino_embed(self.row(eta=6 * 60 + 40)).description
        self.assertEqual(text, f"🔧 **Обробляю субтитри** · додав(-ла) <@1>\n`{bot.kino_bar(.45)}` **45%**\n"
                               "-# лишилось приблизно 6 хв")
        self.assertIn("приблизно 1 год 20 хв", bot.kino_embed(self.row(eta=80 * 60)).description)
        self.assertIn("приблизно 1 хв", bot.kino_embed(self.row(eta=12)).description)
        for unknown in (0, None):
            text = bot.kino_embed(self.row(eta=unknown)).description
            self.assertNotIn("лишилось", text)
            self.assertIn("**45%**", text)

    def test_site_status(self):
        row = self.row(eta=6 * 60)
        self.assertEqual(kinoweb.item_status(row), ("Обробляю субтитри 45% · ще ~6 хв", 45, True))
        self.assertEqual(kinoweb.item_status(self.row(eta=80 * 60))[0], "Обробляю субтитри 45% · ще ~1 год 20 хв")
        self.assertEqual(kinoweb.item_status(self.row(eta=0))[0], "Обробляю субтитри 45%")


class BotLoop(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # власна база: під discover bot міг імпортувати інший тест — у справжню не пишемо ніколи
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        db = bot.DB(os.path.join(tmp.name, "loop.db"))
        db.c.executescript(bot.KINO_SCHEMA)
        db.c.execute("ALTER TABLE kino_items ADD COLUMN stage TEXT")
        self.addCleanup(db.c.close)
        self.answer: dict = {}
        self.torrents: list = []

        async def worker(method, path, client, **kw):
            return self.answer

        async def all_torrents():
            return self.torrents

        self.edit = AsyncMock()
        for target, name, value in ((bot, "db", db), (bot.kino, "configured", lambda: True), (bot.kino, "worker", worker),
                                    (bot, "qbit", lambda: SimpleNamespace(all=all_torrents)),
                                    (bot, "kino_refresh_msg", self.edit), (bot, "kino_clean_run", AsyncMock())):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def add(self, **kw):
        row = dict(id=5, guild_id=1, hash="h", title="T", state="processing", pct=0, speed=0, eta=0, stage="queued",
                   files=json.dumps([{"name": "a.mkv"}]), seeding=1, ts=bot.now_ts(), added_by=1, channel_id=1, msg_id=1)
        row.update(kw)
        bot.db.x(f"INSERT INTO kino_items({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))

    async def poll(self, **status) -> tuple[int, float, int, str]:
        self.answer = status
        self.edit.reset_mock()
        await bot.kino_loop.coro()
        it = bot.kino_item(5)
        return self.edit.await_count, round(it["pct"], 3), it["eta"], it["stage"]

    async def test_switch_to_processing_drops_download_speed_and_eta(self):
        self.add(state="downloading", pct=0.99, speed=5_000_000, eta=100, stage=None)
        self.torrents = [{"hash": "h", "progress": 1, "state": "uploading", "save_path": "/x/k5"}]
        await self.poll()
        it = bot.kino_item(5)
        self.assertEqual((it["state"], it["pct"], it["speed"], it["eta"], it["stage"]), ("processing", 0, 0, 0, "queued"))
        self.assertEqual(self.edit.await_count, 1)

    async def test_card_edits_only_on_noticeable_change(self):
        self.add()
        run = dict(state="converting", phase="video")
        self.assertEqual(await self.poll(**run, pct=10, eta=600), (1, .1, 600, "video"))
        self.assertEqual(await self.poll(**run, pct=11, eta=585), (0, .1, 600, "video"))     # дрібниці
        self.assertEqual(await self.poll(**run, pct=11, eta=400), (1, .11, 400, "video"))    # оцінка стрибнула
        self.assertEqual(await self.poll(**run, pct=14.5, eta=390), (1, .145, 390, "video"))  # +3%
        self.assertEqual(await self.poll(**run, pct=14.5, eta=0), (1, .145, 0, "video"))     # оцінка зникла
        self.assertEqual(await self.poll(**run, pct=14.5, eta=90), (1, .145, 90, "video"))   # зʼявилась
        self.assertEqual(await self.poll(**run, pct=14.5, eta=45), (0, .145, 90, "video"))   # менше хвилини різниці

    async def test_old_worker_without_eta(self):
        self.add()
        self.assertEqual(await self.poll(state="converting", phase="video", pct=10), (1, .1, 0, "video"))
        self.assertEqual(await self.poll(state="converting", phase="video", pct=11), (0, .1, 0, "video"))
        self.assertEqual(await self.poll(state="converting", phase="subtitles", pct=11), (1, .11, 0, "subtitles"))


if __name__ == "__main__":
    unittest.main()
