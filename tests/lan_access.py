"""«Локалка»: доступ до кінозалу з домашньої мережі лише за токеном і роллю «Бох». Тимчасова база, без Chrome.
Запуск: python tests/lan_access.py"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dpad_tv as D                                   # тимчасова база, тестові дані й користувачі

import itsdangerous  # noqa: E402
import httpx  # noqa: E402

import bot as core  # noqa: E402
import kino_engine  # noqa: E402
import kinoweb as K  # noqa: E402
import web as W  # noqa: E402

F: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("OK  " if ok else "✗   ") + what)
    if not ok:
        F.append(what)


def main_cookie(uid: int) -> str:
    return itsdangerous.TimestampSigner(W._secret_key()).sign(base64.b64encode(json.dumps({"uid": uid}).encode())).decode()


async def run() -> None:
    kino_engine.SEED_ON = False
    K.via_tailnet = lambda r: True
    K.LAN_URL = "http://192.168.1.198:8080"
    ids = D.seed(W, K, core)
    D.seed2(W, K, core, ids)
    K.rooms.clear()                                    # у тестових даних є підроблена «жива» кімната для Афіші — вона заважає rooms_save
    gid = W.guild_id()
    W.dirs.ts = time.time() + 10 ** 6                  # довідник «свіжий» — до Discord не ходимо
    BOH, OLYA, OWNER = D.MAKS, D.OLYA, D.OWNER
    W.dirs.role_names[777] = "🔥 Бох"
    W.dirs.role_names[776] = W.KINOLOH_ROLE            # кінозал бачать лише кіноклуб або Кінолохи
    for u in (BOH, OLYA):
        W.dirs.members[u]["roles"] = [776]
    W.dirs.members[BOH]["roles"].append(777)
    check(W.dirs.has_lan_role(BOH) and not W.dirs.has_lan_role(OLYA) and not W.dirs.has_lan_role(OWNER),
          "роль: «🔥 Бох» є лише у Макса (власник/адмін без ролі — ні)")
    for nm, want in (("Бог", True), ("🙏 БОХ ", True), ("Богдан", False), ("Кінолох", False)):
        W.dirs.role_names[778] = nm
        W.dirs.members[OLYA]["roles"] = [776, 778]
        check(W.dirs.has_lan_role(OLYA) == want, f"роль за назвою «{nm}» → {want}")
    W.dirs.members[OLYA]["roles"] = [776]

    lan = httpx.AsyncClient(transport=httpx.ASGITransport(app=W.app, client=("192.168.1.50", 5555)), base_url="http://192.168.1.198:8080")
    web = httpx.AsyncClient(transport=httpx.ASGITransport(app=W.app, client=("127.0.0.1", 5555)), base_url="http://testserver")

    async def lan_token_for(uid: int) -> str | None:
        r = await web.get("/kino/lan-go", cookies={"vm_session": main_cookie(uid)})
        if r.status_code != 303:
            print("   lan-go", uid, r.status_code, r.headers.get("location"), r.text[:80].replace(chr(10), " "))
            return None
        loc = r.headers["location"]
        assert loc.startswith(K.LAN_URL + "/kino/lan-in?t="), loc
        return loc.split("t=", 1)[1]

    r = await lan.get("/kino")
    check(r.status_code == 403, f"LAN без сесії: /kino → 403 (було {r.status_code})")
    for p in ("/", "/login", "/callback", "/logout", "/static/kino2.css"):
        r = await lan.get(p)
        check(r.status_code in (403, 404, 405) and r.status_code != 200, f"LAN без сесії: {p} → {r.status_code}")
    r = await lan.get("/kino/lanping")
    check(r.status_code == 200, "LAN: /kino/lanping → 200 (як раніше)")
    check((await lan.get("/kino/lan-in")).status_code == 403, "lan-in без токена → 403")
    check((await lan.get("/kino/lan-in?t=abc.def")).status_code == 403, "lan-in зі сміттям → 403")

    check(await lan_token_for(OLYA) is None, "lan-go для не-«Бох» → відмова (403)")
    check(await lan_token_for(OWNER) is None, "lan-go для власника без ролі → відмова")
    r = await web.get("/kino/lan-go")
    check(r.status_code in (302, 303, 307) and "lan-in" not in r.headers.get("location", ""), "lan-go без сесії → на вхід, не на LAN")

    tok = await lan_token_for(BOH)
    check(bool(tok), "lan-go для «Бох» → редірект на LAN_URL з токеном")
    r = await web.get("/kino/lan-in?t=" + (tok or ""))
    check(r.status_code == 403, "lan-in на ОСНОВНОМУ сайті (не з LAN) → 403")
    r = await lan.get("/kino/lan-in?t=" + tok[:-2] + "xx")
    check(r.status_code == 403, "підроблений підпис → 403")
    r = await lan.get("/kino/lan-in?t=" + tok)
    sc = r.headers.get("set-cookie", "")
    check(r.status_code == 303 and r.headers["location"] == "/kino", "валідний токен → 303 на /kino")
    check("vm_lan=" in sc and "secure" not in sc.lower() and "httponly" in sc.lower() and "samesite=lax" in sc.lower(),
          f"кукі vm_lan: без Secure, HttpOnly, SameSite=Lax ({sc[:60]}…)")
    check("vm_session" not in sc, "кукі основного сайту не ставиться")
    r = await lan.get("/kino/lan-in?t=" + tok)
    check(r.status_code == 403, "повторний токен → 403")
    r = await lan.get("/kino")
    check(r.status_code == 200 and "Кінозал" in r.text, f"LAN із сесією й роллю: /kino → 200 (було {r.status_code})")
    r = await lan.get("/kino/catalog")
    check(r.status_code == 200, "LAN: /kino/catalog → 200")
    r = await lan.get("/static/kino2.css")
    check(r.status_code == 200, "LAN: статика → 200")
    check("Повернутись на звичайний сайт" in r.text or "Повернутись на звичайний сайт" in (await lan.get("/kino")).text,
          "LAN-сторінка має «Повернутись на звичайний сайт»")
    for p in ("/", "/login", "/logout", "/callback", "/leaderboard", "/u/1001"):
        r = await lan.get(p)
        check(r.status_code == 403, f"LAN із сесією: {p} → 403 (було {r.status_code})")
    page = (await web.get("/kino", cookies={"vm_session": main_cookie(BOH)})).text
    check("/kino/lan-go" in page and "Локалка" in page, "основний сайт для «Бох»: є пункт «Локалка»")
    page = (await web.get("/kino", cookies={"vm_session": main_cookie(OLYA)})).text
    check("Локалка" not in page, "основний сайт для не-«Бох»: пункту нема")

    # кукі основного сайту, підкладене як vm_lan, не діє (інший ключ)
    lan2 = httpx.AsyncClient(transport=httpx.ASGITransport(app=W.app, client=("192.168.1.51", 1)), base_url="http://192.168.1.198:8080")
    r = await lan2.get("/kino", cookies={"vm_lan": main_cookie(BOH)})
    check(r.status_code == 403, "основне кукі як vm_lan → 403")

    # токен, прострочений або для чужого uid без ролі
    p = f"t.{BOH}.{int(time.time()) - 5}.nonceold"
    r = await lan2.get(f"/kino/lan-in?t={p}.{W._lan_sig(p)}")
    check(r.status_code == 403, "прострочений токен → 403")
    t2 = W.lan_token(OLYA)
    r = await lan2.get("/kino/lan-in?t=" + t2)
    check(r.status_code == 403, "валідний підпис, але uid без ролі → 403")

    # роль забрали — доступ зникає на наступному ж запиті
    W.dirs.members[BOH]["roles"] = [x for x in W.dirs.members[BOH]["roles"] if x != 777]
    r = await lan.get("/kino")
    check(r.status_code == 403, "роль забрали → /kino з LAN-сесією → 403")
    W.dirs.members[BOH]["roles"].append(777)

    # через проксі (x-forwarded-for) — усе як раніше: без LAN-логіки
    r = await lan2.get("/kino", headers={"x-forwarded-for": "1.2.3.4"})
    check(r.status_code in (302, 303, 307) and "login" in r.headers.get("location", ""), f"x-forwarded-for: /kino → на вхід, як раніше ({r.status_code})")
    r = await web.get("/kino", cookies={"vm_session": main_cookie(BOH)})
    check(r.status_code == 200, "основний сайт із основною сесією працює")
    # WebSocket «Разом» з LAN: без сесії — закрито, із сесією й роллю — приймається
    async def ws_probe(cookie: str | None) -> list[str]:
        out: list[str] = []
        sent = [{"type": "websocket.connect"}]

        async def receive():
            if sent:
                return sent.pop(0)
            await asyncio.sleep(0.2)
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(m):
            out.append(m["type"] + (":" + str(m.get("code")) if "code" in m else ""))
        hdrs = [(b"host", b"192.168.1.198:8080"), (b"origin", b"http://192.168.1.198:8080")]
        if cookie:
            hdrs.append((b"cookie", cookie.encode()))
        iid = ids["Шерлок"]
        scope = {"type": "websocket", "path": f"/kino/ws/{iid}/1", "raw_path": b"", "query_string": b"", "headers": hdrs,
                 "client": ("192.168.1.60", 9), "server": ("192.168.1.198", 8080), "scheme": "ws", "subprotocols": [], "root_path": ""}
        try:
            await asyncio.wait_for(W.app(scope, receive, send), 3)
        except Exception:  # noqa: BLE001 — нас цікавить лише перший вихідний кадр
            pass
        return out
    check((await ws_probe(None))[:1] == ["websocket.close:4403"], "WebSocket з LAN без сесії → закрито 4403")
    tok3 = await lan_token_for(BOH)
    r = await lan2.get("/kino/lan-in?t=" + tok3)
    ck = "; ".join(f"{k}={v}" for k, v in lan2.cookies.items())
    res = await ws_probe(ck)
    check(bool(res) and res[0] == "websocket.accept", f"WebSocket з LAN із сесією й роллю → приймається ({res[:2]})")
    W.dirs.members[BOH]["roles"] = [x for x in W.dirs.members[BOH]["roles"] if x != 777]
    res = await ws_probe(ck)
    check(res[:1] == ["websocket.close:4403"], "WebSocket з LAN після зняття ролі → закрито")
    W.dirs.members[BOH]["roles"].append(777)
    # ── «Разом»: один із LAN-сесією, другий «через Tailscale» (x-forwarded-for + основна сесія) — в одній кімнаті ──
    class Peer:
        def __init__(self, name: str, client: tuple, cookie: str, extra: list):
            self.name, self.inbox, self.q = name, [], asyncio.Queue()
            iid = ids["Інтерстеллар"]          # кімната, якої нема в тестових даних (там підроблена «жива» для Афіші)
            hdrs = [(b"host", b"192.168.1.198:8080"), (b"origin", b"http://192.168.1.198:8080"), (b"cookie", cookie.encode())] + extra
            self.scope = {"type": "websocket", "path": f"/kino/ws/{iid}/1", "raw_path": b"", "query_string": b"", "headers": hdrs,
                          "client": client, "server": ("192.168.1.198", 8080), "scheme": "ws", "subprotocols": [], "root_path": ""}
            self.q.put_nowait({"type": "websocket.connect"})
            self.task = asyncio.ensure_future(self._run())

        async def _run(self):
            async def receive():
                return await self.q.get()

            async def send(m):
                if m["type"] == "websocket.send" and m.get("text"):
                    self.inbox.append(json.loads(m["text"]))
                elif m["type"] in ("websocket.accept", "websocket.close"):
                    self.inbox.append({"t": m["type"]})
            try:
                await W.app(self.scope, receive, send)
            except Exception as e:  # noqa: BLE001
                self.inbox.append({"t": "error", "e": repr(e)})

        def say(self, **o):
            self.q.put_nowait({"type": "websocket.receive", "text": json.dumps(o)})

        async def state(self, pred, t=3.0):
            end = time.time() + t
            while time.time() < end:
                for m in list(self.inbox):
                    if m.get("t") == "state" and pred(m):
                        self.inbox.remove(m)
                        return m
                await asyncio.sleep(0.05)
            return None

        def stop(self):
            self.q.put_nowait({"type": "websocket.disconnect", "code": 1000})

    tok4 = await lan_token_for(BOH)
    lan3 = httpx.AsyncClient(transport=httpx.ASGITransport(app=W.app, client=("192.168.1.70", 3)), base_url="http://192.168.1.198:8080")
    await lan3.get("/kino/lan-in?t=" + tok4)
    A = Peer("LAN", ("192.168.1.70", 3), "; ".join(f"{k}={v}" for k, v in lan3.cookies.items()), [])
    B = Peer("друг", ("127.0.0.1", 4), "vm_session=" + main_cookie(OLYA), [(b"x-forwarded-for", b"100.64.0.9")])
    await asyncio.sleep(0.3)
    A.say(t="hello", pos=0, playing=False)
    B.say(t="hello", pos=0, playing=False)
    sa = await A.state(lambda m: len(m["who"]) == 2)
    sb = await B.state(lambda m: len(m["who"]) == 2)
    check(bool(sa and sb), "обидва в одній кімнаті: кожен бачить двох глядачів")
    if not (sa and sb):
        print("   A:", A.inbox[:4])
        print("   B:", B.inbox[:4])
    if sa:
        ids_in = {w["id"] for w in sa["who"]}
        check(ids_in == {str(BOH), str(OLYA)}, f"у кімнаті uid і LAN-гостя, і друга: {sorted(ids_in)}")
        me = next(w for w in sa["who"] if w["id"] == str(BOH))
        check(me["ava"] == W.dirs.avatar(BOH, 32) and me["name"] == W.dirs.name(BOH), "LAN-гість — під тим самим іменем/аватаркою, що й через https")
    A.say(t="seek", pos=10)                              # play/pause, що розходяться з кімнатою >2 с, сервер гасить — тож спершу seek
    m = await B.state(lambda m: m.get("why") == "seek")
    check(bool(m) and abs(m["pos"] - 10) < 1 and m["by"] == str(BOH), "seek від LAN → доходить до друга (by = LAN-гість)")
    A.say(t="play", pos=10)
    m = await B.state(lambda m: m["playing"] and m.get("why") == "play")
    check(bool(m) and abs(m["pos"] - 10) < 3 and m["by"] == str(BOH), "play від LAN → доходить до друга")
    await asyncio.sleep(0.5)
    B.say(t="pause", pos=11)
    m = await A.state(lambda m: not m["playing"] and m.get("why") == "pause")
    check(bool(m) and abs(m["pos"] - 11) < 2 and m["by"] == str(OLYA), "pause від друга → доходить до LAN")
    B.say(t="seek", pos=3)
    m = await A.state(lambda m: m.get("why") == "seek" and abs(m["pos"] - 3) < 1)
    check(bool(m), "seek назад від друга → LAN бачить позицію 3")
    A.say(t="seek", pos=1)
    m = await B.state(lambda m: m.get("why") == "seek" and abs(m["pos"] - 1) < 1)
    check(bool(m), "seek назад від LAN → друг бачить позицію 1")
    A.inbox.clear(); B.inbox.clear()
    await asyncio.sleep(1.2)
    A.say(t="ping", c=1)
    await asyncio.sleep(0.3)
    stale = [x for x in B.inbox + A.inbox if x.get("t") == "state" and x.get("playing") is False and abs(x["pos"] - 1) > 1]
    check(not stale, "на паузі позиція кімнати лишається там, куди перемотали (сервер не повертає назад)")
    A.stop(); B.stop()
    await asyncio.sleep(0.2)
    await lan3.aclose()
    await lan.aclose(); await lan2.aclose(); await web.aclose()


try:
    asyncio.run(run())
finally:
    import shutil
    shutil.rmtree(D.TMP, ignore_errors=True)
    if not D.DATA_EXISTED:
        shutil.rmtree(D.DATA_DIR, ignore_errors=True)
print("\n" + ("✓ усе гаразд" if not F else f"✗ помилок: {len(F)}"))
sys.exit(1 if F else 0)
