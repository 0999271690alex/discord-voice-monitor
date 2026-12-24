"""«Разом»: перевірка швидкості всім — черга (roomspeed.Run) і зв'язка з кімнатою (roomspeed.Session)."""
import asyncio
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import roomspeed as R  # noqa: E402


def make(uids=(1, 2, 3), now=0.0):
    run = R.Run(1, now)
    for u in uids:
        run.join(u, True, now)
    return run


class RunTests(unittest.TestCase):
    def test_one_at_a_time_in_order_of_consent(self):
        run = make()
        run.accept(2, 20, 10.0, 1)
        run.accept(1, 10, 10.0, 2)
        _, acts = run.tick(2, False)
        self.assertEqual(acts, [("go", 2, 20)])
        _, acts = run.tick(3, False)
        self.assertEqual(acts, [])                              # другий чекає, поки перший міряється
        self.assertTrue(run.result(2, 42.0))
        _, acts = run.tick(4, False)
        self.assertEqual(acts, [("go", 1, 10)])

    def test_nothing_starts_without_consent_and_silence_times_out(self):
        run = make()
        _, acts = run.tick(R.ANSWER_SEC - 1, False)
        self.assertEqual(acts, [])
        run.tick(R.ANSWER_SEC, False)
        self.assertEqual({r["st"] for r in run.rows.values()}, {"silent"})
        self.assertFalse(run.active())
        self.assertFalse(run.accept(1, 10, None, R.ANSWER_SEC + 1))
        self.assertFalse(run.join(9, True, R.ANSWER_SEC + 1))

    def test_decline_and_cancel_during_test(self):
        run = make((1, 2))
        self.assertEqual(run.decline(2), "")
        run.accept(1, 10, None, 1)
        run.tick(1, False)
        self.assertEqual(run.decline(1), "release")
        self.assertIsNone(run.turn)
        run.tick(2, False)
        self.assertFalse(run.active())

    def test_stuck_turn_released(self):
        run = make((1, 2))
        run.accept(1, 10, None, 0)
        run.accept(2, 20, None, 0)
        run.tick(0, False)
        _, acts = run.tick(R.TURN_SEC + 1, False)
        self.assertEqual(acts, [("release", 1, 0), ("go", 2, 20)])
        self.assertEqual(run.rows[1]["why"], "timeout")

    def test_leaves_mid_test(self):
        run = make((1, 2))
        run.accept(1, 10, None, 0)
        run.accept(2, 20, None, 0)
        run.tick(0, False)
        run.gone(1, 10, False, False, 5)
        _, acts = run.tick(5 + R.GONE_SEC - 1, False)
        self.assertEqual(acts, [])                              # ще чекаємо перепідключення
        _, acts = run.tick(5 + R.GONE_SEC + 1, False)
        self.assertEqual(acts, [("release", 1, 0), ("go", 2, 20)])
        self.assertEqual(run.rows[1]["st"], "left")

    def test_reconnect_during_own_test_keeps_turn(self):
        run = make((1,))
        run.accept(1, 10, None, 0)
        run.tick(0, False)
        run.gone(1, 10, False, False, 2)
        run.join(1, True, 4)
        self.assertEqual(run.tick(2 + R.GONE_SEC + 5, False)[1], [])
        self.assertTrue(run.result(1, 20.0))

    def test_reconnect_in_queue_asks_again(self):
        run = make((1, 2))
        run.accept(1, 10, None, 0)
        run.accept(2, 20, None, 0)
        run.tick(0, False)
        run.gone(2, 20, False, False, 1)
        self.assertEqual(run.rows[2]["st"], "asked")            # нова мережа — згоду питаємо знову
        run.gone(2, 20, False, False, 2)
        self.assertEqual(run.rows[2]["st"], "left")
        self.assertTrue(run.join(2, True, 3))
        self.assertEqual(run.rows[2]["st"], "asked")

    def test_busy_waits_then_gives_up_and_busy_reply_requeues(self):
        run = make((1,))
        run.accept(1, 10, None, 0)
        self.assertEqual(run.tick(0, True)[1], [])
        self.assertEqual(run.tick(10, False)[1], [("go", 1, 10)])
        for k in range(R.BUSY_TRIES):
            run.fail(1, "busy", 20 + k * 10)
            self.assertEqual(run.rows[1]["st"], "queued")
            self.assertEqual(run.tick(26 + k * 10, False)[1], [("go", 1, 10)])
        run.fail(1, "busy", 90)
        self.assertEqual(run.rows[1]["st"], "fail")
        run = make((1,))
        run.accept(1, 10, None, 0)
        run.tick(0, True)
        run.tick(R.BUSY_SEC + 1, True)
        self.assertEqual(run.rows[1]["why"], "busy")

    def test_fail_reason_is_whitelisted_and_row_is_private(self):
        run = make((1,))
        run.accept(1, 10, 12.0, 0)
        run.tick(0, False)
        run.fail(1, "<img src=x>", 1)
        self.assertEqual(run.public(str), [{"id": "1", "name": "1", "st": "fail", "why": "net"}])

    def test_verdict(self):
        self.assertEqual([R.verdict(12, 12), R.verdict(11, 12), R.verdict(5, 12), R.verdict(99, None)],
                         ["ok", "edge", "low", "unknown"])


class Sock:
    def __init__(self):
        self.sent = []

    async def send_json(self, m):
        self.sent.append(m)

    def last(self, t="speed"):
        return next(m for m in reversed(self.sent) if m["t"] == t)


class Speed:
    def __init__(self):
        self.released, self.results, self.other = [], {}, False

    def busy(self):
        return self.other

    def release(self, uid, since):
        self.released.append(uid)

    def result_for(self, tid, uid, since):
        r = self.results.get(tid)
        return r[1] if r and r[0] == uid else None


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.a, self.b, self.old = Sock(), Sock(), Sock()
        self.room = types.SimpleNamespace(peers={self.a: 1, self.b: 2, self.old: 3},
                                          speed_peers={self.a, self.b}, speed_cids={self.a: 10, self.b: 20})
        self.speed = Speed()

        async def need(iid=None):
            return 10.0
        self.s = R.Session(self.room, self.speed, lambda u: f"u{u}", need)
        self.addCleanup(self.s.close)

    async def msg(self, ws, **d):
        await R.handle(self.s, ws, self.room.peers[ws], self.room.speed_cids.get(ws, 0), d)

    async def test_full_round_uses_only_server_result(self):
        await self.msg(self.a, t="speed_start", me=True)
        self.assertEqual(self.a.last("speed_go")["run"], self.s.run.id)
        self.assertFalse([m for m in self.b.sent if m["t"] == "speed_go"])
        rows = {r["id"]: r["st"] for r in self.b.last()["rows"]}
        self.assertEqual(rows, {"1": "testing", "2": "asked", "3": "unsupported"})
        rid = self.s.run.id
        await self.msg(self.b, t="speed_start", me=True)        # другий старт, поки йде
        self.assertEqual(self.b.last("speed_err")["msg"], "Перевірка вже йде.")
        await self.msg(self.b, t="speed_ok", run=rid)
        await self.msg(self.b, t="speed_done", run=rid, tid="x")   # не його черга
        self.speed.results["t1"] = (1, 25.0)
        await self.msg(self.a, t="speed_done", run=rid, tid="t1", mbps=9999)
        first = next(r for r in self.b.last()["rows"] if r["id"] == "1")
        self.assertEqual((first["mbps"], first["v"]), (25.0, "ok"))
        self.assertEqual(self.b.last("speed_go")["run"], rid)
        await self.msg(self.b, t="speed_done", run=rid, tid="t1")   # чужий/вигаданий номер тесту
        self.assertFalse(self.s.run.active())
        self.assertEqual(self.s.run.rows[2]["st"], "fail")
        await self.msg(self.a, t="speed_start", me=True)
        self.assertIn("Щойно перевіряли", self.a.last("speed_err")["msg"])

    async def test_old_client_cannot_be_asked_or_start(self):
        await self.msg(self.old, t="speed_start", me=True)
        self.assertIsNone(self.s.run)

    async def test_start_without_me_and_room_emptied(self):
        await self.msg(self.a, t="speed_start", me=False)
        self.assertFalse([m for m in self.a.sent if m["t"] == "speed_go"])
        self.assertTrue(self.b.last()["active"])            # інші одразу бачать запрошення
        await self.msg(self.b, t="speed_ok", run=self.s.run.id)
        self.room.peers.clear()
        await self.s.left(self.b, 2, 20)
        self.assertIsNone(self.s.run)
        self.assertEqual(self.speed.released, [2])

    async def test_late_joiner_is_asked(self):
        await self.msg(self.a, t="speed_start", me=True)
        late = Sock()
        self.room.peers[late] = 4
        self.room.speed_peers.add(late)
        self.room.speed_cids[late] = 40
        await self.s.greet(late, 4)
        self.assertEqual(next(r for r in late.last()["rows"] if r["id"] == "4")["st"], "asked")


if __name__ == "__main__":
    unittest.main()
