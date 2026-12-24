"""Мут, звук, стрім і камера тих, хто сидить у войсі, переживають рестарт бота й не рахуються двічі.
bot.py імпортується з тимчасовою базою; Discord підмінений."""
import asyncio
import os
import signal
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

GID, UID, CH = 10, 20, 30


def state(**on):
    base = dict(self_mute=False, mute=False, self_deaf=False, deaf=False, self_stream=False, self_video=False)
    return SimpleNamespace(**{**base, **on})


ON = state(self_mute=True, self_stream=True, self_video=True)


def row(rid):
    return dict(bot.db.q("SELECT * FROM sessions WHERE id=?", (rid,))[0])


class CounterTests(unittest.TestCase):
    def setUp(self):
        bot.db.x("DELETE FROM sessions")
        bot.db.x("DELETE FROM meta")
        patcher = patch.object(bot, "tracker", bot.Tracker())
        patcher.start()
        self.addCleanup(patcher.stop)

    def restart(self, down_at: int) -> int:
        """Як після рестарту: памʼять порожня, відкриті рядки закриті часом останнього пульсу (setup_hook)."""
        rid = bot.db.q("SELECT id FROM sessions WHERE end IS NULL")[0]["id"]
        bot.db.x("UPDATE sessions SET end = MAX(start, ?) WHERE end IS NULL", (down_at,))
        bot.tracker.open.clear()
        return rid

    def test_save_writes_running_totals_and_does_not_change_memory(self):
        bot.tracker.start(GID, UID, CH, ON, 1000)
        rid = bot.tracker.open[(GID, UID)].row
        bot.tracker.save(1100)
        r = row(rid)
        self.assertEqual((r["muted"], r["streaming"], r["video"], r["deafened"], r["end"]), (100, 100, 100, 0, None))
        bot.tracker.save(1160)
        self.assertEqual(row(rid)["muted"], 160)   # не 260: save() нічого не накопичує в памʼяті
        bot.tracker.stop((GID, UID), 1200)
        r = row(rid)
        self.assertEqual((r["muted"], r["streaming"], r["video"], r["end"]), (200, 200, 200, 1200))

    def test_counters_survive_restart(self):
        bot.tracker.start(GID, UID, CH, ON, 1000)
        bot.tracker.save(1060)
        rid = self.restart(1060)
        bot.tracker.resume(GID, UID, rid, CH, 1000, ON, 1090)
        bot.tracker.stop((GID, UID), 1150)
        r = row(rid)
        self.assertEqual((r["muted"], r["streaming"], r["video"]), (120, 120, 120))   # простій 1060–1090 не рахується

    def test_best_talk_is_saved(self):
        bot.tracker.start(GID, UID, CH, state(), 1000)
        rid = bot.tracker.open[(GID, UID)].row
        bot.tracker.save(1300)
        self.assertEqual(row(rid)["best_talk"], 300)
        self.restart(1300)
        bot.tracker.resume(GID, UID, rid, CH, 1000, state(self_mute=True), 1310)
        bot.tracker.stop((GID, UID), 1400)
        self.assertEqual(row(rid)["best_talk"], 300)

    def test_heartbeat_saves(self):
        now = bot.now_ts()
        bot.tracker.start(GID, UID, CH, ON, now - 500)
        rid = bot.tracker.open[(GID, UID)].row
        asyncio.run(bot.heartbeat.coro())
        self.assertAlmostEqual(row(rid)["muted"], 500, delta=5)
        self.assertAlmostEqual(int(bot.db.meta("last_alive")), now, delta=5)

    def test_close_saves(self):
        bot.tracker.start(GID, UID, CH, ON, 1000)
        rid = bot.tracker.open[(GID, UID)].row
        with patch.object(bot, "now_ts", return_value=1250), \
                patch.object(bot.commands.Bot, "close", new_callable=AsyncMock) as parent:
            asyncio.run(bot.bot.close())
        parent.assert_awaited_once()
        self.assertEqual(row(rid)["streaming"], 250)
        self.assertEqual(bot.db.meta("last_alive"), "1250")

    def _sigterm(self, booted=True):
        """on_sigterm з підміненими signal.* — повертає, що було в базі в момент «смерті»."""
        calls = []
        with patch.object(bot.bot, "booted", booted), \
                patch.object(bot.signal, "signal", side_effect=lambda *a: calls.append(("signal", a))), \
                patch.object(bot.signal, "raise_signal", side_effect=lambda s: calls.append(
                    ("raise", s, [dict(r) for r in bot.db.q("SELECT muted FROM sessions")]))):
            bot.bot.on_sigterm()
        return calls

    def test_sigterm_saves_before_dying(self):
        bot.tracker.start(GID, UID, CH, ON, 1000)
        with patch.object(bot, "now_ts", return_value=1200):
            calls = self._sigterm()
        self.assertEqual(calls, [("signal", (signal.SIGTERM, signal.SIG_DFL)),
                                 ("raise", signal.SIGTERM, [{"muted": 200}])])

    def test_sigterm_during_startup_keeps_last_alive(self):
        bot.db.set_meta("last_alive", 500)           # пульс попереднього запуску: з нього рахується простій
        calls = self._sigterm(booted=False)
        self.assertEqual([c[0] for c in calls], ["signal", "raise"])
        self.assertEqual(bot.db.meta("last_alive"), "500")

    def test_sigterm_still_dies_if_saving_fails(self):
        with patch.object(bot.bot, "save_state", side_effect=RuntimeError("database is locked")), \
                self.assertLogs(bot.log, "ERROR"):
            calls = self._sigterm()
        self.assertEqual([c[0] for c in calls], ["signal", "raise"])

    def test_live_session_is_counted_once(self):
        now = bot.now_ts()
        bot.tracker.start(GID, UID, CH, ON, now - 600)
        bot.tracker.save(now - 300)
        rid = self.restart(now - 300)
        bot.tracker.resume(GID, UID, rid, CH, now - 600, ON, now - 240)
        bot.tracker.save(now - 60)       # у базі — знімок, у памʼяті — поточні значення
        want = 300 + 240
        r = bot.session_rows(GID, 0, now)[0]
        self.assertEqual((r["muted"], r["streaming"], r["video"]), (want, want, want))
        self.assertEqual(bot.user_profile(GID, UID, now)["stream"], want)
        week = bot.week_data(SimpleNamespace(id=GID), now)[UID]
        self.assertEqual((week.muted, week.stream), (want, want))

    def test_reconnect_is_not_counted_twice(self):
        # обрив на кілька секунд: stop() записав лічильники в рядок, resume() узяв їх у памʼять
        now = bot.now_ts()
        bot.tracker.start(GID, UID, CH, ON, now - 600)
        rid = bot.tracker.open[(GID, UID)].row
        bot.tracker.stop((GID, UID), now - 300)
        bot.tracker.resume(GID, UID, rid, CH, now - 600, ON, now - 290)
        want = 300 + 290
        self.assertEqual(bot.user_profile(GID, UID, now)["stream"], want)
        week = bot.week_data(SimpleNamespace(id=GID), now)[UID]
        self.assertEqual((week.muted, week.stream), (want, want))

    def test_closed_and_untracked_rows_come_from_the_database(self):
        # процес сайту: трекер порожній, тож відкрита сесія показується зі знімком із бази
        bot.tracker.start(GID, UID, CH, ON, 1000)
        bot.tracker.save(1100)
        bot.tracker.open.clear()
        self.assertEqual(bot.session_rows(GID, 0, 2000)[0]["muted"], 100)

    def test_stats_command_shows_live_counters_once(self):
        now = bot.now_ts()
        bot.tracker.start(GID, UID, CH, ON, now - 600)
        bot.tracker.save(now)
        sent = AsyncMock()
        user = SimpleNamespace(id=UID, display_name="Тест", display_avatar=SimpleNamespace(url="https://x/a.png"))
        inter = SimpleNamespace(user=user, guild_id=GID, response=SimpleNamespace(send_message=sent))
        with patch.object(bot, "now_ts", return_value=now), \
                patch.object(bot, "render", new_callable=AsyncMock, return_value=None):
            asyncio.run(bot.stats_cmd.callback(inter, user, 0))
        fields = {f.name: f.value for f in sent.await_args.kwargs["embed"].fields}
        self.assertEqual(fields["📺 Стрімив"], bot.fmt_dur(600))
        self.assertEqual(fields["🎥 Камера"], bot.fmt_dur(600))
        self.assertEqual(fields["🔇 З вимкненим мікро"], f"{bot.fmt_dur(600)} (100%)")


if __name__ == "__main__":
    unittest.main()
