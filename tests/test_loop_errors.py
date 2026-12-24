"""Фонова задача після несподіваної помилки не зупиняється до рестарту бота, а перезапускається з паузою.
Справжні tasks.Loop і discord.py; довгі паузи обробника помилок лише записуються."""
import asyncio
import datetime as dt
import gc
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from discord.ext import tasks

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
with patch.dict(os.environ, {"DB_PATH": os.path.join(_TMP.name, "t.db")}):
    import bot

REAL_SLEEP = asyncio.sleep


class LoopErrorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []      # "run" — крок задачі, число — пауза перед перезапуском
        self.unhandled = []
        asyncio.get_running_loop().set_exception_handler(lambda lp, ctx: self.unhandled.append(ctx["message"]))

        async def sleep(delay, result=None):
            if delay >= 30:
                self.events.append(delay)
                delay = 0
            return await REAL_SLEEP(delay, result)

        patcher = patch.object(asyncio, "sleep", sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, fail_on, **every):
        """Задача, що падає на кроках fail_on; done — після першого вдалого кроку за останнім збоєм."""
        done, calls = asyncio.Event(), []

        @tasks.loop(**every)
        async def job():
            calls.append(1)
            self.events.append("run")
            if len(calls) in fail_on:
                raise RuntimeError(f"boom {len(calls)}")
            if len(calls) > max(fail_on):
                done.set()

        bot.keep_running(job)
        return job, done

    async def finish(self, job):
        task = job.get_task()
        job.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_restarts_with_growing_pause_and_logs_traceback(self):
        job, done = self.make({1, 2, 3, 6}, seconds=0.01)
        with self.assertLogs(bot.log, "ERROR") as logs:
            job.start()
            await asyncio.wait_for(done.wait(), 5)
        self.assertEqual(self.events, ["run", 30, "run", 60, "run", 120, "run", "run", "run", 30, "run"])
        self.assertEqual([str(r.exc_info[1]) for r in logs.records], ["boom 1", "boom 2", "boom 3", "boom 6"])
        self.assertTrue(job.is_running())
        self.assertFalse(job.failed())
        await self.finish(job)
        gc.collect()
        self.assertEqual(self.unhandled, [])   # жодних «Task exception was never retrieved»

    async def test_pause_is_capped(self):
        job, done = self.make(set(range(1, 9)), seconds=0.01)
        with self.assertLogs(bot.log, "ERROR"):
            job.start()
            await asyncio.wait_for(done.wait(), 5)
        self.assertEqual([e for e in self.events if e != "run"], [30, 60, 120, 240, 480, 900, 900, 900])
        await self.finish(job)

    async def test_slow_loop_waits_at_least_its_own_step(self):
        job, done = self.make({1, 2}, minutes=10)
        with self.assertLogs(bot.log, "ERROR"):
            job.start()
            await asyncio.wait_for(done.wait(), 5)
        self.assertEqual(self.events, ["run", 600, "run", 600, "run"])
        await self.finish(job)

    async def test_daily_loop_waits_for_its_next_time(self):
        at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=1)).timetz()
        job, _ = self.make({1}, time=at)
        with self.assertLogs(bot.log, "ERROR"):
            job.start()
            for _i in range(300):
                await REAL_SLEEP(0.02)
                if 30 in self.events and job.is_running() and job.next_iteration:
                    break
        await REAL_SLEEP(0.1)
        self.assertEqual(self.events, ["run", 30])
        self.assertGreater(job.next_iteration - dt.datetime.now(dt.timezone.utc), dt.timedelta(hours=23))
        await self.finish(job)

    async def test_shutdown_during_pause_does_not_restart(self):
        job, _ = self.make({1}, seconds=0.01)
        with patch.object(asyncio, "sleep", REAL_SLEEP), self.assertLogs(bot.log, "ERROR"):
            job.start()
            await REAL_SLEEP(0.1)          # обробник чекає 30 с
            await self.finish(job)
            await REAL_SLEEP(0.05)
        self.assertFalse(job.is_running())
        self.assertEqual(self.events, ["run"])


class CoverageTests(unittest.TestCase):
    def test_every_loop_has_the_handler(self):
        loops = [o for m in (bot, bot.srvmon) for o in vars(m).values() if isinstance(o, tasks.Loop)]
        declared = sum(len(re.findall(r"^\s*@tasks\.loop\(", p.read_text(encoding="utf-8"), re.M))
                       for p in ROOT.glob("*.py"))
        self.assertEqual(len(loops), declared)     # нова задача в іншому модулі теж має потрапити сюди
        for loop in loops:
            self.assertEqual(loop._error.__name__, "restart_later", loop.coro.__name__)


if __name__ == "__main__":
    unittest.main()
