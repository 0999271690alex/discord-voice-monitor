"""«Разом»: обрив і швидке повернення — ні «вийшов», ні «зайшов»; справжній вихід і вхід оголошуються.
Справжній uvicorn і справжні WebSocket на ТИМЧАСОВІЙ базі.
Запуск: python tests/room_reconnect.py            (--chrome — ще й прихована вкладка в headless Chrome)"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dpad_tv as D  # noqa: E402

import websockets  # noqa: E402

D.STUB = ""                                # звичайний сайт у браузері, не ТВ
D.TV_UA = D.DESK_UA

F: list[str] = []
QUIT, LOST = 0.8, 2.0                      # с: у тесті замість 10 і 75


def check(ok: bool, what: str) -> None:
    print(("OK  " if ok else "✗   ") + what)
    if not ok:
        F.append(what)


class Client:
    """Рахує сповіщення так само, як kino.js і програма: порівнює списки who двох станів."""
    def __init__(self, base: str, path: str, uid: int) -> None:
        self.url, self.uid, self.who, self.toasts, self.viewers, self.last = base.replace("http", "ws") + path, uid, None, [], 0, {}
        self.base = base

    async def open(self) -> "Client":
        self.ws = await websockets.connect(self.url, origin=self.base, additional_headers={"Cookie": "vm_session=" + D.COOKIE(self.uid)})
        await self.ws.send(json.dumps({"t": "hello", "pos": 5, "playing": True, "auto_next_v1": True, "rate_v1": True}))
        self.task = asyncio.create_task(self.read(self.ws))
        await asyncio.sleep(0.25)
        return self

    async def read(self, ws) -> None:
        try:
            async for m in ws:
                d = json.loads(m)
                if d.get("t") != "state":
                    continue
                now = {int(p["id"]) for p in d["who"]}
                if self.who is not None:
                    self.toasts += [("+", u) for u in now - self.who if u != self.uid] + [("-", u) for u in self.who - now]
                self.who, self.viewers, self.last = now, d["viewers"], d
        except websockets.ConnectionClosed:
            pass

    async def cut(self) -> None:           # обрив мережі: TCP зникає без прощання
        self.ws.transport.abort()
        await asyncio.sleep(0.25)

    async def quit(self, code: int = 1000) -> None:
        await self.ws.close(code)
        await asyncio.sleep(0.25)


async def room_checks(K, core, base: str, iid: int) -> None:
    A, B, C = D.OWNER, D.OLYA, D.MAKS
    path, key = f"/kino/ws/{iid}/0", (iid, 0)
    W = sys.modules["web"]
    W.dirs.ts = time.time() + 10 ** 6          # довідник «свіжий» — до Discord не ходимо
    W.dirs.role_names[776] = W.KINOLOH_ROLE    # кінозал бачать лише кіноклуб і Кінолохи
    for u in (B, C):
        W.dirs.members[u]["roles"] = [776]

    def log() -> list:
        return [(r["uid"], r["t"]) for r in core.db.q("SELECT uid, t FROM kino_roomlog WHERE iid=? ORDER BY id", (iid,))]

    a = await Client(base, path, A).open()
    b = await Client(base, path, B).open()
    check(a.toasts == [("+", B)], f"справжній вхід оголошено: {a.toasts}")
    a.toasts.clear()

    await b.cut()
    check(a.viewers == 1 and B in a.who, "обрив: з'єднань 1, людина ще в списку")
    check([p.get("away") for p in a.last["who"]] == [None, True], "у списку її позначено away")
    await b.open()
    await asyncio.sleep(LOST + 0.4)
    check(a.toasts == [] and b.toasts == [], f"обрив і повернення — тихо в обох: {a.toasts} {b.toasts}")
    check(a.viewers == 2, "після повернення з'єднань 2")
    check(log() == [(A, "join"), (B, "join")], f"у журналі зайвих рядків нема: {log()}")

    await b.quit(1001)
    await b.open()
    await asyncio.sleep(QUIT + 0.4)
    check(a.toasts == [], f"перезавантаження сторінки — тихо: {a.toasts}")

    b2 = await Client(base, path, B).open()    # другий пристрій тієї самої людини
    await b.quit()
    await asyncio.sleep(QUIT + 0.4)
    check(a.toasts == [] and log()[-1] == (B, "join"), "вийшов один із двох пристроїв — людина ще тут")
    await b2.quit()
    check(a.toasts == [], "вихід оголошується не миттєво")
    await asyncio.sleep(QUIT + 0.3)
    check(a.toasts == [("-", B)] and a.who == {A}, f"справжній вихід оголошено один раз: {a.toasts}")
    check(log()[-1] == (B, "leave") and log().count((B, "leave")) == 1, "у журналі один вихід")
    a.toasts.clear()

    await b.open()
    await b.cut()
    await asyncio.sleep(LOST + 0.4)
    check(a.toasts == [("+", B), ("-", B)], f"зник і не повернувся — «вийшов» після паузи: {a.toasts}")
    a.toasts.clear()

    b.who = None
    await b.open()
    a.toasts.clear()
    await asyncio.gather(a.cut(), b.cut())     # обірвались усі разом (Funnel): кімната порожня, а люди — ні
    check(key not in K.rooms, "порожню кімнату прибрано одразу")
    await a.open()
    await b.open()
    check(a.toasts == [] and b.toasts == [], f"обрив в усіх одразу — тихо: {a.toasts} {b.toasts}")

    # перезапуск сайту: сокети закриваються з 1012, у памʼяті нічого, лишився файл кімнат
    K.rooms_save(force=True)
    snap = open(K.ROOMS_FILE, encoding="utf-8").read()
    await a.cut()
    await b.cut()
    K.rooms.clear()
    for d in K._away.values():
        d.clear()
    K._away.clear()
    open(K.ROOMS_FILE, "w", encoding="utf-8").write(snap)
    n = len(log())
    await a.open()
    await b.open()
    check(a.toasts == [] and b.toasts == [], f"після перезапуску сайту — тихо: {a.toasts} {b.toasts}")
    check(len(log()) == n, "і журнал без нових «зайшов»")
    c = await Client(base, path, C).open()
    check(a.toasts == [("+", C)], f"нова людина — оголошено: {a.toasts}")

    for x in (a, b, c):
        await x.quit()
    check(key not in K.rooms, "усі вийшли — кімнати нема")
    await asyncio.sleep(QUIT + 0.4)
    check(key not in K._away and not K._away_tasks, "службові записи прибрано")
    check(log()[-3:] == [(A, "leave"), (B, "leave"), (C, "leave")], f"виходи в журналі є й без кімнати: {log()[-3:]}")


HIDDEN = r"""
(function () {                                        // прихована вкладка Chrome: таймер 10 с спрацьовує раз на хвилину
  var si = window.setInterval, now = performance.now.bind(performance), WS = window.WebSocket;
  window.__skew = 0; window.__ticks = []; window.__open = 0; window.__mute = false;
  performance.now = function () { return now() + window.__skew; };
  window.setInterval = function (f, ms) { if (ms === 10000) { window.__ticks.push(f); return 1e6 + window.__ticks.length; } return si.apply(window, arguments); };
  window.WebSocket = function (u) { window.__open++; var s = new WS(u);
    s.addEventListener('message', function (e) { if (window.__mute) e.stopImmediatePropagation(); }); return s; };
  window.WebSocket.prototype = WS.prototype;
  window.__minute = function () { window.__skew += 60000; window.__ticks.slice(-1)[0](); };
})();
"""


def chrome_checks(R, iid: int) -> None:
    R.set_cookie(D.OWNER)
    R.c.call("Page.addScriptToEvaluateOnNewDocument", source=HIDDEN)
    R.load(f"/kino/{iid}?n=0")
    time.sleep(2)
    first = R.c.ev("window.__open")
    for _ in range(4):
        R.c.ev("window.__minute()")
        time.sleep(0.5)
    n = R.c.ev("window.__open")
    check(first == 1 and n == 1, f"прихована вкладка 4 хв: з'єднання те саме (відкрито {first} → {n})")
    R.c.ev("window.__mute = true")
    for _ in range(2):
        R.c.ev("window.__minute()")
        time.sleep(0.7)
    n2 = R.c.ev("window.__open")
    check(n2 == n + 1, f"справді мертве з'єднання все одно міняється ({n} → {n2})")


def main() -> int:
    R, ids, cookie, base, stop = D.start(1280, 720, None)
    try:
        import kinoweb as K
        core = D.GL["core"]
        K.LEAVE_QUIT, K.LEAVE_LOST = QUIT, LOST
        iid = ids["Королівство"]
        K.rooms.clear()
        if "--chrome" in sys.argv:
            chrome_checks(R, iid)
            R.c.call("Page.navigate", url="about:blank")
            time.sleep(LOST + 0.5)
            core.db.x("DELETE FROM kino_roomlog")
        asyncio.run(room_checks(K, core, base, iid))
    finally:
        stop()
        shutil.rmtree(D.TMP, ignore_errors=True)
    print("УСЕ ГАРАЗД" if not F else f"ПОМИЛОК: {len(F)}")
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
