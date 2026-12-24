"""«Разом»: перевірка швидкості всій кімнаті.

Хто завгодно в кімнаті починає; кожного питаємо (без «так» нічого не качаємо: мобільний трафік), а тести йдуть
по одному — канал віддачі вдома спільний. Сам вимір — той самий, що на /kino/speed (kinospeed.py): ті самі ліміти,
швидкість рахує сервер, а кімната бере її з kinospeed за номером тесту, а не зі слів клієнта.
Іншим у кімнаті видно лише Мбіт/с і чи вистачає на фільм — ні IP, ні місця.

Run — чиста черга (без мережі, перевіряється тестами). Session — зв'язка з кімнатою kinoweb.
"""
from __future__ import annotations

import asyncio
import itertools
import time

ANSWER_SEC = 45      # с на відповідь «Перевірити» / «Не зараз»
TURN_SEC = 45        # с на сам тест (вимір ~8 с; kinospeed сам знімає завислий за 40)
GONE_SEC = 10        # з'єднання того, хто міряється, зникло — чекаємо перепідключення
BUSY_SEC = 90        # чекаємо, поки сайт міряє когось іншого
BUSY_TRIES = 2       # скільки разів повертаємо в чергу після «зараз зайнято»
COOLDOWN = 30        # с між перевірками однієї кімнати: щоб не смикати людей запитаннями
KEEP_SEC = 900       # скільки показуємо результати тим, хто зайшов пізніше
ACTIVE = ("asked", "queued", "testing")
FAIL_WHY = ("limit", "busy", "net", "timeout")

_runs = itertools.count(1)


def verdict(mbps: float, need: float | None) -> str:
    """need — бітрейт фільму вже із запасом 20 %. ok — вистачає, edge — впритул, low — замало, unknown — невідомо."""
    if not need:
        return "unknown"
    if mbps >= need:
        return "ok"
    return "edge" if mbps >= need / 1.2 else "low"


class Run:
    def __init__(self, by: int, now: float) -> None:
        self.id = next(_runs)
        self.by = by
        self.asked_until = now + ANSWER_SEC
        self.rows: dict[int, dict] = {}        # uid → стан, у порядку появи
        self.turn: int | None = None
        self.turn_at = 0.0
        self.gone_at = 0.0
        self.ended_at = 0.0
        self.order = itertools.count(1)

    def active(self) -> bool:
        return any(r["st"] in ACTIVE for r in self.rows.values())

    def join(self, uid: int, supports: bool, now: float) -> bool:
        """Людина в кімнаті (на старті або зайшла/повернулась). True — щось змінилось."""
        if self.turn == uid:
            self.gone_at = 0.0                      # повернувся під час свого тесту — не списуємо його
        r = self.rows.get(uid)
        if r is None:
            if self.ended_at or now >= self.asked_until:
                return False
            self.rows[uid] = {"st": "asked" if supports else "unsupported", "conn": None, "need": None,
                              "mbps": None, "why": "", "tries": 0, "after": 0.0, "wait": None, "pos": 0}
            return True
        if supports and not self.ended_at and now < self.asked_until and r["st"] in ("left", "unsupported"):
            r["st"], r["why"] = "asked", ""
            return True
        return False

    def accept(self, uid: int, conn: int, need: float | None, now: float) -> bool:
        r = self.rows.get(uid)
        if not r or r["st"] != "asked" or now >= self.asked_until:
            return False
        r.update(st="queued", conn=conn, need=need, pos=next(self.order), wait=None, after=0.0)
        return True

    def decline(self, uid: int) -> str | None:
        """«Не зараз» (чи «Скасувати» в черзі). Повертає "release", якщо тест цієї людини треба спинити."""
        r = self.rows.get(uid)
        if not r or r["st"] not in ACTIVE:
            return None
        was = r["st"]
        r["st"] = "skip"
        if was == "testing":
            self.turn = None
            return "release"
        return ""

    def gone(self, uid: int, conn: int, connected: bool, supports: bool, now: float) -> bool:
        """З'єднання закрилось. connected/supports — чи лишились інші з'єднання цієї людини і чи вміють вони міряти."""
        r = self.rows.get(uid)
        if not r or r["st"] not in ACTIVE:
            return False
        if r["st"] == "testing":
            if r["conn"] == conn:
                self.gone_at = now                  # телефон міг лише перепідключатись — даємо GONE_SEC
            return False
        if r["st"] == "queued" and r["conn"] == conn:
            r["conn"] = None                        # згода діяла для того з'єднання: нова мережа — питаємо знову
            r["st"] = "asked" if now < self.asked_until else "left"
            return True
        if r["st"] == "asked" and not (connected and supports):
            r["st"] = "unsupported" if connected else "left"
            return True
        return False

    def result(self, uid: int, mbps: float) -> bool:
        if self.turn != uid:
            return False
        self.rows[uid].update(st="done", mbps=mbps)
        self.turn = None
        return True

    def fail(self, uid: int, why: str, now: float) -> bool:
        if self.turn != uid:
            return False
        r = self.rows[uid]
        why = why if why in FAIL_WHY else "net"
        if why == "busy" and r["tries"] < BUSY_TRIES:
            r["tries"] += 1
            r.update(st="queued", after=now + 5)
        else:
            r.update(st="fail", why=why)
        self.turn = None
        return True

    def tick(self, now: float, busy: bool) -> tuple[bool, list[tuple]]:
        """Час минув: → (чи змінився список, дії: ("release", uid, з_якого_часу) / ("go", uid, conn))."""
        changed, acts = False, []
        for r in self.rows.values():
            if r["st"] == "asked" and now >= self.asked_until:
                r["st"], changed = "silent", True
        if self.turn is not None:
            uid = self.turn
            gone = self.gone_at and now - self.gone_at > GONE_SEC
            if gone or now - self.turn_at > TURN_SEC:
                r = self.rows[uid]
                r.update(st="left") if gone else r.update(st="fail", why="timeout")
                acts.append(("release", uid, self.turn_at))
                self.turn, changed = None, True
        if self.turn is None:
            queue = sorted((r["pos"], uid) for uid, r in self.rows.items() if r["st"] == "queued" and r["after"] <= now)
            if queue:
                uid = queue[0][1]
                r = self.rows[uid]
                if busy:
                    r["wait"] = now if r["wait"] is None else r["wait"]
                    if now - r["wait"] > BUSY_SEC:
                        r.update(st="fail", why="busy")
                        changed = True
                else:
                    r.update(st="testing", wait=None)
                    self.turn, self.turn_at, self.gone_at = uid, now, 0.0
                    acts.append(("go", uid, r["conn"]))
                    changed = True
        if not self.ended_at and self.rows and not self.active():
            self.ended_at, changed = now, True
        return changed, acts

    def public(self, name) -> list[dict]:
        out = []
        for uid, r in self.rows.items():
            row = {"id": str(uid), "name": name(uid), "st": r["st"]}
            if r["st"] == "done":
                row.update(mbps=r["mbps"], need=r["need"], v=verdict(r["mbps"], r["need"]))
            if r["st"] == "fail":
                row["why"] = r["why"]
            out.append(row)
        return out


class Session:
    """Перевірки однієї кімнати. room — kinoweb.Room (peers, speed_peers, speed_cids); speed — модуль kinospeed;
    name(uid) → ім'я; need(iid) → корутина з бітрейтом фільму (Мбіт/с із запасом) або None."""

    def __init__(self, room, speed, name, need) -> None:
        self.room, self.speed, self.name, self.need = room, speed, name, need
        self.run: Run | None = None
        self.task = None

    def _conns(self, uid: int) -> list:
        return [ws for ws, u in self.room.peers.items() if u == uid]

    def _supports(self, uid: int) -> bool:
        return any(ws in self.room.speed_peers for ws in self._conns(uid))

    async def _send(self, ws, msg: dict) -> None:
        try:
            await ws.send_json(msg)
        except Exception:  # noqa: BLE001 — з'єднання вже закрите, вихід обробить його власний цикл
            pass

    def state(self, note: str = "") -> dict:
        run = self.run
        now = time.monotonic()
        msg = {"t": "speed", "run": run.id, "by": str(run.by), "byName": self.name(run.by), "active": run.active(),
               "left": max(0, int(run.asked_until - now)), "rows": run.public(self.name)}
        if note:
            msg["note"] = note              # готовий рядок: програма на ТВ показує його як є
        return msg

    async def publish(self, note: str = "") -> None:
        if self.run:
            msg = self.state(note)
            for ws in list(self.room.peers):
                await self._send(ws, msg)

    async def greet(self, ws, uid: int) -> None:
        """Нове з'єднання в кімнаті: показуємо поточну (чи недавню) перевірку й, поки можна, питаємо."""
        run = self.run
        if not run or (run.ended_at and time.monotonic() - run.ended_at > KEEP_SEC):
            return
        if run.join(uid, ws in self.room.speed_peers, time.monotonic()):
            await self.publish()
        else:
            await self._send(ws, self.state())

    async def start(self, ws, uid: int, cid: int, me: bool, iid) -> None:
        now = time.monotonic()
        if ws not in self.room.speed_peers:
            return
        if self.run and self.run.active():
            await self._send(ws, {"t": "speed_err", "msg": "Перевірка вже йде."})
            await self._send(ws, self.state())
            return
        if self.run and now - self.run.ended_at < COOLDOWN:
            wait = int(COOLDOWN - (now - self.run.ended_at)) + 1
            await self._send(ws, {"t": "speed_err", "msg": f"Щойно перевіряли. Спробуй за {wait} с."})
            return
        need = await self.need(iid) if me else None
        now = time.monotonic()
        if self.run and self.run.active():                  # поки рахували бітрейт, почав хтось інший
            return
        run = self.run = Run(uid, now)
        for u in dict.fromkeys(self.room.peers.values()):
            run.join(u, self._supports(u), now)
        if me:
            run.accept(uid, cid, need, now)
        else:
            run.decline(uid)
        await self.step(force=True)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._loop())

    async def accept(self, ws, uid: int, cid: int, run_id, iid) -> None:
        run = self.run
        if not run or run.id != run_id or ws not in self.room.speed_peers:
            return
        need = await self.need(iid)
        if self.run is run and run.accept(uid, cid, need, time.monotonic()):
            await self.step(force=True)

    async def decline(self, uid: int, run_id) -> None:
        run = self.run
        if not run or run.id != run_id:
            return
        since = run.turn_at
        r = run.decline(uid)
        if r is None:
            return
        if r == "release":
            self.speed.release(uid, since)
        await self.step(force=True)

    async def done(self, uid: int, run_id, tid) -> None:
        run = self.run
        if not run or run.id != run_id or run.turn != uid or not isinstance(tid, str):
            return
        mbps = self.speed.result_for(tid, uid, run.turn_at)     # лише серверний вимір, зроблений у цю чергу
        note = ""
        if mbps is None:
            run.fail(uid, "net", time.monotonic())
        else:
            run.result(uid, mbps)
            words = {"ok": "вистачає на фільм", "edge": "впритул для фільму", "low": "замало для фільму", "unknown": ""}
            word = words[verdict(mbps, run.rows[uid]["need"])]
            note = f"📶 {self.name(uid)}: {mbps:.0f} Мбіт/с" + (f" — {word}" if word else "")
        await self.step(force=True, note=note)

    async def fail(self, uid: int, run_id, why) -> None:
        run = self.run
        if not run or run.id != run_id or run.turn != uid:
            return
        self.speed.release(uid, run.turn_at)
        run.fail(uid, why if isinstance(why, str) else "net", time.monotonic())
        await self.step(force=True)

    async def left(self, ws, uid: int, cid: int) -> None:
        """З'єднання вже прибране з room.peers."""
        if not self.run:
            return
        if not self.room.peers:                             # кімната спорожніла — черги більше нема
            self.close()
            return
        conns = self._conns(uid)
        changed = self.run.gone(uid, cid, bool(conns), self._supports(uid), time.monotonic())
        await self.step(force=changed)

    def close(self) -> None:
        run, self.run = self.run, None
        if run and run.turn is not None:
            self.speed.release(run.turn, run.turn_at)
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = None

    async def step(self, force: bool = False, note: str = "") -> None:
        run = self.run
        if not run:
            return
        now = time.monotonic()
        changed, acts = run.tick(now, self.speed.busy())
        go = None
        for a in acts:
            if a[0] == "release":
                self.speed.release(a[1], a[2])
            else:
                go = a
        if changed or force:
            await self.publish(note)
        if go and self.run is run and run.turn == go[1]:
            ws = next((w for w in self._conns(go[1]) if self.room.speed_cids.get(w) == go[2]), None)
            if ws is not None:
                await self._send(ws, {"t": "speed_go", "run": run.id})
            else:
                run.gone_at = now

    async def _loop(self) -> None:
        while self.run and self.run.active():
            await asyncio.sleep(1)
            if not self.room.peers:
                self.close()
                return
            await self.step()


async def handle(session: Session, ws, uid: int, cid: int, d: dict) -> None:
    """Повідомлення speed_* від клієнта."""
    t, run_id = d.get("t"), d.get("run")
    if t == "speed_start":
        await session.start(ws, uid, cid, d.get("me") is True, d.get("iid"))
    elif t == "speed_ok":
        await session.accept(ws, uid, cid, run_id, d.get("iid"))
    elif t == "speed_skip":
        await session.decline(uid, run_id)
    elif t == "speed_done":
        await session.done(uid, run_id, d.get("tid"))
    elif t == "speed_fail":
        await session.fail(uid, run_id, d.get("why"))
