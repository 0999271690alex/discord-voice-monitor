"""Плеєр кінозалу: перемотка вперед/назад не «відскакує» — соло й у «Разом», на паузі й під час відтворення.
Справжній headless Chrome (десктоп), HLS із ffmpeg (потрібен ffmpeg), сайт на тимчасовій базі.
Запуск: python tests/seek_player.py [--log]   (--log друкує послідовність подій seeking/seeked/timeupdate)"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dpad_tv as D  # noqa: E402

D.STUB = ""
D.TV_UA = D.DESK_UA
LOG = "--log" in sys.argv
DUR = 240


def make_hls(root: str) -> None:
    os.makedirs(root, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=15:duration={DUR}",
                    "-f", "lavfi", "-i", f"sine=frequency=300:duration={DUR}", "-c:v", "libx264", "-g", "30", "-keyint_min", "30",
                    "-sc_threshold", "0", "-preset", "veryfast", "-c:a", "aac", "-f", "hls", "-hls_time", "2",
                    "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
                    "-hls_segment_filename", "s%d.m4s", "master.m3u8"], check=True, cwd=root)


HOOK = r"""
(function () {
  var v = document.querySelector('#kp video'); window.__v = v; window.__ev = [];
  var t0 = performance.now();
  window.__out = [];                                   // що плеєр шле в кімнату
  var _send = WebSocket.prototype.send;
  WebSocket.prototype.send = function (d) { try { window.__out.push(JSON.parse(d).t); } catch (e) {} return _send.call(this, d); };
  ['seeking', 'seeked', 'play', 'pause', 'waiting', 'playing'].forEach(function (e) {
    v.addEventListener(e, function () { window.__ev.push([Math.round(performance.now() - t0), e, +v.currentTime.toFixed(1)]); });
  });
  var ws0 = WebSocket.prototype.send;
  WebSocket.prototype.send = function (x) { try { var o = JSON.parse(x); if (o.t !== 'ping' && o.t !== 'diag') window.__ev.push([Math.round(performance.now() - t0), 'WS', o.t, o.pos && +o.pos.toFixed(1)]); } catch (e) {} return ws0.call(this, x); };
  var d = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
  Object.defineProperty(v, 'currentTime', { get: function () { return d.get.call(v); },
    set: function (x) { window.__ev.push([Math.round(performance.now() - t0), 'SET', +(+x).toFixed(1), (new Error().stack || '').split('\n')[2].trim().split('/').pop()]); d.set.call(v, x); } });
})();
"""


LAG = r"""
(function () {
  var D = window.__lag || 0;
  var d = Object.getOwnPropertyDescriptor(WebSocket.prototype, 'onmessage');
  Object.defineProperty(WebSocket.prototype, 'onmessage', { configurable: true,
    get: function () { return d.get.call(this); },
    set: function (f) { d.set.call(this, f && function (e) { setTimeout(function () { f(e); }, window.__lag || 0); }); } });
})();
"""


class Twin(D.WS):
    """Другий клієнт ТОГО Ж акаунта (імітація ТВ чи другої вкладки): свій WebSocket у кімнату, шле pause/play/seek."""

    def __init__(self, base: str, iid: int, cookie: str) -> None:
        import base64
        import socket
        host = base.split("//", 1)[1]
        h, p = host.split(":")
        self.s = socket.create_connection((h, int(p)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET /kino/ws/{iid}/0 HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Origin: {base}\r\nCookie: vm_session={cookie}\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.s.recv(4096)
        if b" 101 " not in buf.split(b"\r\n")[0]:
            raise RuntimeError("Twin WebSocket: " + buf[:80].decode(errors="replace"))
        self.extra = buf.split(b"\r\n\r\n", 1)[1]
        self.got: list[dict] = []
        import threading

        def pump():
            try:
                while True:
                    self.got.append(json.loads(self.recv()))
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=pump, daemon=True).start()

    def recv(self) -> str:                            # як WS.recv, але відповідає на ping сервера (інакше він закриє через ~20 с)
        import struct
        msg = b""
        while True:
            b1, b2 = self._read(2)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(ln)
            op = b1 & 0x0F
            if op == 8:
                raise ConnectionError("close")
            if op == 9:
                mask = os.urandom(4)
                self.s.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
            if op in (1, 0, 2):
                msg += payload
                if b1 & 0x80:
                    return msg.decode()

    def say(self, **o) -> None:
        self.send(json.dumps(o))

    def room_pos(self) -> float | None:
        st = [m for m in self.got if m.get("t") == "state"]
        return st[-1]["pos"] if st else None


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="vm-seek-")
    import kinoweb as K
    K.LIB = os.path.join(tmp, "lib")
    if "--legacy" in sys.argv:                          # як було ДО виправлення: сервер не шле cid → клієнт упізнає відлуння за автором
        _st = K.Room.state
        K.Room.state = lambda self, why="": {k: v for k, v in _st(self, why).items() if k != "cid"}
    R, ids, cookie, base, stop = D.start(1280, 720, None)
    F: list[str] = []
    android_cleanup = None
    try:
        iid = ids["Королівство"]
        make_hls(os.path.join(K.LIB, f"k{iid}", "0"))
        D.GL["core"].db.x("UPDATE kino_items SET meta=? WHERE id=?",
                          (json.dumps({"files": [{"n": 0, "src": "Film.mkv", "duration": DUR, "height": 180, "width": 320}]}), iid))
        if "--android" in sys.argv:
            # справжній мобільний Chrome в ЕМУЛЯТОРІ Android (AVD уже запущено, Chrome відкрито; adb — з ADB, PATH або Android SDK)
            import urllib.request
            adb = os.environ.get("ADB") or shutil.which("adb") or os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk", "platform-tools", "adb.exe")
            devs = [l.split()[0] for l in subprocess.run([adb, "devices"], capture_output=True, text=True, check=True).stdout.splitlines()[1:]
                    if l.strip().endswith("device") and l.startswith("emulator-")]
            if not devs:
                raise SystemExit("✗ --android: емулятор не знайдено (adb devices); справжні телефони тест не чіпає")
            A = [adb, "-s", devs[0]]
            port = base.rsplit(":", 1)[1]
            subprocess.run(A + ["reverse", f"tcp:{port}", f"tcp:{port}"], check=True)
            subprocess.run(A + ["forward", "tcp:9333", "localabstract:chrome_devtools_remote"], check=True)

            def android_cleanup() -> None:
                subprocess.run(A + ["reverse", "--remove", f"tcp:{port}"], capture_output=True)
                subprocess.run(A + ["forward", "--remove", "tcp:9333"], capture_output=True)
            tab = [t for t in json.load(urllib.request.urlopen("http://127.0.0.1:9333/json", timeout=5)) if t.get("type") == "page"][0]
            R.c = D.CDP(D.WS(tab["webSocketDebuggerUrl"]))
            R.c.call("Page.enable")
            R.c.call("Page.bringToFront")
            ua = R.c.ev("navigator.userAgent")
            print("Android:", ua)
            if "Android" not in ua or "Mobile" not in ua:
                raise SystemExit("✗ --android: це не мобільний Chrome Android")

            def _set_cookie(uid):               # лише наша кука, решту (входи в Chrome емулятора) не чіпаємо
                R.c.call("Network.deleteCookies", name="vm_session", url=base + "/")
                R.c.call("Network.setCookie", name="vm_session", value=D.COOKIE(uid), url=base + "/")
            R.set_cookie = _set_cookie
        R.set_cookie(D.OWNER)
        ev = R.c.ev

        R.c.call("Page.addScriptToEvaluateOnNewDocument", source=LAG)

        def scenario(name: str, solo: bool, playing: bool, moves: list, lag: int = 0, twin=False) -> None:
            print("→", name, flush=True)
            R.c.call("Page.navigate", url=base + "/kino")
            time.sleep(0.5)
            ev(f"localStorage.setItem('kino-solo', '{1 if solo else 0}')")
            R.c.call("Page.navigate", url=base + f"/kino/{iid}")
            for _ in range(60):
                time.sleep(0.25)
                try:
                    if ev("!!document.querySelector('#kp video')"):
                        break
                except RuntimeError:
                    pass
            ev("(function(){var b=document.getElementById('knplay'); if(b) b.click();})()")
            time.sleep(1.0)
            ev(HOOK)
            ev(f"window.__lag = {lag}")
            ev("__v.muted = true; void __v.play().catch(function(){}); 0" if playing else "__v.muted = true")
            for _ in range(40):
                time.sleep(0.25)
                if ev("__v.readyState >= 3 && __v.currentTime > 1.5") if playing else ev("__v.readyState >= 2"):
                    break
            if not playing:
                ev("__v.pause()")
            if ev("__v.readyState") < 2 or (playing and ev("__v.currentTime") < 1):
                print("✗   " + name + ": відео не завантажилось (readyState", ev("__v.readyState"), ") — перевірка неможлива")
                F.append(name + ": не завантажилось")
                return
            time.sleep(1.2)
            tv = Twin(base, iid, D.COOKIE(twin if isinstance(twin, int) and twin is not True else D.OWNER)) if twin else None
            if tv:
                tv.say(t="hello", pos=ev("__v.currentTime"), playing=playing)
                time.sleep(0.6)
            for label, delta in moves:
                before = ev("__v.currentTime")
                if isinstance(delta, dict) and delta.get("slow"):   # плеєр відстає 2–4 с (не перемотка), людина тисне паузу
                    p0 = ev("__v.currentTime")
                    ev("(function(){Object.defineProperty(__v,'playbackRate',{configurable:true,get:function(){return 0.5;},set:function(){}});"
                       "var d=Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype,'playbackRate');d.set.call(__v,0.5);})()")
                    time.sleep(5.5)
                    lagv = tv.room_pos() is not None and ev("__v.currentTime") < p0 + 4.5
                    ev("__out.length = 0; __v.pause()")
                    time.sleep(1.5)
                    sent = ev("JSON.stringify(__out)")
                    rp = tv.room_pos()
                    ok = '"seek"' not in sent and rp is not None and rp >= p0 + 4.5
                    print(("OK  " if ok else "✗   ") + f"{name}: {label}: надіслано {sent}, кімната {rp} (була {p0:.1f})")
                    if not ok:
                        F.append(f"{name}: {label}")
                    ev("__ev.length = 0")
                    break
                if isinstance(delta, dict):                   # ПК крутить смугу, а ТВ того ж акаунта в цей час шле пауза/плей
                    target = max(1.0, min(DUR - 20, before + delta["d"]))
                    gap = delta.get("tv_ms", 0)               # на скільки мс ТВ раніше (−) чи пізніше (+) за ПК
                    tv_play_in_paused = delta["tv"] == "play" and not playing      # ТВ запустила паузу — усі поїхали, це не відскок
                    tv_pos = ev("__v.currentTime")            # ТВ «застарів»: шле позицію, на якій ПК був ДО перемотки
                    # як у справжній смузі Chrome: pointerdown → пауза на СТАРОМУ місці, за мить перемотка, відпустив → ▶
                    js = (f"(function(){{var p=!__v.paused; if(p) __v.pause(); "
                          f"setTimeout(function(){{ __v.currentTime={target}; }}, 150);"
                          f"setTimeout(function(){{ if(p) __v.play().catch(function(){{}}); }}, 300);}})()")
                    if delta.get("order") == "same":         # пауза й перемотка в одному тіку (pause-подія вже бачить НОВУ позицію)
                        js = (f"(function(){{var p=!__v.paused; if(p) __v.pause(); __v.currentTime={target}; "
                              f"setTimeout(function(){{ if(p) __v.play().catch(function(){{}}); }}, 300);}})()")
                    if delta["tv"] is None:                  # глядач з іншого акаунта просто сидить у кімнаті
                        ev(js)
                    elif gap < 0:
                        tv.say(t=delta["tv"], pos=tv_pos); time.sleep(-gap / 1000); ev(js)
                    else:
                        ev(js); time.sleep(gap / 1000); tv.say(t=delta["tv"], pos=tv_pos)
                    time.sleep(5.5)
                    after = ev("__v.currentTime")
                    rp = tv.room_pos()
                    # відскок: плеєр сам (kino.js) на мить кидався на ЧУЖУ застарілу позицію ТВ — навіть якщо потім виправився
                    bounced = ev(f"__ev.some(function(e){{return e[1]==='SET' && /kino\\.js/.test(e[3]||'') && Math.abs(e[2]-{tv_pos})<4;}})")
                    ok = abs(after - target) < (9 if playing else 2) and not (bounced and delta["tv"] is not None)   # без «ТВ» позиція ПК-а до перемотки — не чужа
                    if bounced and delta["tv"] is not None:
                        label += " [ВІДСКОК на позицію ТВ]"
                    if tv_play_in_paused:
                        ok = abs(after - target) < 9 and not bounced
                    print(("OK  " if ok else "✗   ") + f"{name}: {label} {before:.0f}→{target:.0f}, через 5 с {after:.1f} (кімната {rp})")
                    if not ok:
                        F.append(f"{name}: {label}")
                        print("    події:", ev("JSON.stringify(__ev.slice(-18))"))
                    continue
                if isinstance(delta, tuple):               # серія швидких перемоток із паузою між ними (мс)
                    gap, steps = delta
                    target = max(1.0, min(DUR - 20, before + steps[-1]))
                    for st_ in steps:
                        ev(f"__v.currentTime = {max(1.0, min(DUR - 20, before + st_))}")
                        time.sleep(gap / 1000)
                    time.sleep(5.5)
                    after = ev("__v.currentTime")
                    ok = abs(after - target) < (9 if playing else 2)
                    print(("OK  " if ok else "✗   ") + f"{name}: {label} {before:.0f}→{target:.0f}, через 5 с {after:.1f}")
                    if not ok:
                        F.append(f"{name}: {label}")
                        print("    події:", ev("JSON.stringify(__ev.slice(-16))"))
                    continue
                if isinstance(delta, list):                    # смуга Chrome: pointerdown — пауза, відпустив — місце й ▶ (якщо грало)
                    target = max(1.0, min(DUR - 20, before + delta[0]))
                    ev(f"(function(){{var p=!__v.paused; if(p) __v.pause(); __v.currentTime={target}; "
                       f"setTimeout(function(){{ if(p) __v.play().catch(function(){{}}); }}, {delta[1]});}})()")
                else:
                    target = max(1.0, min(DUR - 20, before + delta)) if isinstance(delta, (int, float)) and abs(delta) < 1000 else delta
                    ev(f"__v.currentTime = {target}")
                time.sleep(5.5)                               # довантаження, тики підгонки (1 с), відповіді кімнати
                after = ev("__v.currentTime")
                ok = abs(after - target) < (9 if playing else 2)
                print(("OK  " if ok else "✗   ") + f"{name}: {label} {before:.0f}→{target:.0f}, через 5 с {after:.1f}")
                if not ok:
                    F.append(f"{name}: {label}")
                    print("    події:", ev("JSON.stringify(__ev.slice(-14))"))
                elif LOG:
                    print("    події:", ev("JSON.stringify(__ev.slice(-8))"))
            ev("__ev.length = 0")
            if tv:
                tv.s.close()

        if "--resume" in sys.argv:
            # Свіжа кімната (після рестарту сайту) + збережена позиція «продовжити» (як у друга 88 хв): де стоять плеєр і кімната?
            import web as _W
            _W.dirs.role_names[776] = _W.KINOLOH_ROLE
            _W.dirs.members[D.OLYA]["roles"] = [776]
            core = D.GL["core"]
            RES = 150
            core.db.x("INSERT OR REPLACE INTO kino_watch(uid, item_id, n, pos, dur, ts) VALUES(?,?,?,?,?,?)",
                      (D.OWNER, iid, 0, RES, DUR, int(time.time())))
            K.rooms.clear()
            R.c.call("Page.navigate", url=base + "/kino")
            time.sleep(0.5)
            ev("localStorage.setItem('kino-solo', '0')")
            R.c.call("Page.navigate", url=base + f"/kino/{iid}")
            for _ in range(60):
                time.sleep(0.25)
                try:
                    if ev("!!document.querySelector('#kp video')"):
                        break
                except RuntimeError:
                    pass
            ev("(function(){var b=document.getElementById('knplay'); if(b) b.click();})()")
            time.sleep(1.0)
            ev(HOOK)
            ev("__v.muted = true; void __v.play().catch(function(){}); 0")
            time.sleep(7)
            pc = ev("__v.currentTime")
            tv = Twin(base, iid, D.COOKIE(D.OLYA))
            tv.say(t="hello", pos=0, playing=False)
            time.sleep(1.5)
            rp = tv.room_pos()
            ok = pc > RES - 5 and rp is not None and rp > RES - 5
            print(("OK  " if ok else "✗   ") + f"свіжа кімната + resume {RES} с: плеєр {pc:.1f}, кімната {rp}")
            if LOG or not ok:
                print("    події:", ev("JSON.stringify(__ev.slice(0,14))"), "| надіслано:", ev("JSON.stringify(__out)"))
            if not ok:
                F.append("resume")
            print("\n" + ("✓ усе гаразд" if not F else f"✗ помилок: {len(F)}"))
            return 1 if F else 0
        if "--join" in sys.argv:
            # Кімната вже є (друг стоїть на ROOM с, пауза), а в мене збережене «продовжити» з RES с. Заходжу в «Разом»:
            # hls.js сам ставить плеєр на startPosition=RES (після loadedmetadata) — це НЕ перемотка людини. Раніше плеєр
            # слав seek на RES і тягнув усю кімнату на мою особисту позицію (журнал 20.12 19:59:58: «Fluffy seek 330»
            # через 1 с після join, у coco «jump -330 (seek) на 0с»).
            import web as _W
            _W.dirs.role_names[776] = _W.KINOLOH_ROLE
            _W.dirs.members[D.OLYA]["roles"] = [776]
            core = D.GL["core"]
            ROOM, RES = 0.0, 150
            R.c.call("Page.addScriptToEvaluateOnNewDocument", source=
                     "window.__out=[];var _s=WebSocket.prototype.send;WebSocket.prototype.send=function(d){"
                     "try{var o=JSON.parse(d);if(o.t!=='ping')window.__out.push(o.t+(o.pos!=null?'@'+Math.round(o.pos):''));}catch(e){}"
                     "return _s.call(this,d);};var _t0=performance.now();"
                     "['loadedmetadata','seeking','seeked','playing','canplay'].forEach(function(e){document.addEventListener(e,function(x){"
                     "if(x.target&&x.target.tagName==='VIDEO')window.__out.push(e+'@'+x.target.currentTime.toFixed(1)+'/'+Math.round(performance.now()-_t0));},true);});"
                     "var _m=Object.getOwnPropertyDescriptor(WebSocket.prototype,'onmessage');Object.defineProperty(WebSocket.prototype,'onmessage',{configurable:true,"
                     "get:function(){return _m.get.call(this);},set:function(f){_m.set.call(this,f&&function(e){try{var o=JSON.parse(e.data);"
                     "if(o.t==='state')window.__out.push('ST:'+o.why+'@'+Math.round(o.pos)+'/'+Math.round(performance.now()-_t0));}catch(x){}return f(e);});}});")
            fails = 0
            for playing in (False, True):
                core.db.x("INSERT OR REPLACE INTO kino_watch(uid, item_id, n, pos, dur, ts) VALUES(?,?,?,?,?,?)",
                          (D.OWNER, iid, 0, RES, DUR, int(time.time())))
                K.rooms.clear()
                try:
                    os.remove(K.ROOMS_FILE)
                except OSError:
                    pass
                R.c.call("Page.navigate", url=base + "/kino")
                time.sleep(0.5)
                ev("localStorage.setItem('kino-solo', '0')")
                friend = Twin(base, iid, D.COOKIE(D.OLYA))           # друг уже в кімнаті
                friend.say(t="hello", pos=ROOM, playing=playing)
                t0 = time.time()
                time.sleep(0.6)
                R.c.call("Page.navigate", url=base + f"/kino/{iid}")
                for _ in range(60):
                    time.sleep(0.25)
                    try:
                        if ev("!!document.querySelector('#kp video')"):
                            break
                    except RuntimeError:
                        pass
                ev("(function(){var b=document.getElementById('knplay'); if(b) b.click();})()")
                ev("document.querySelector('#kp video').muted = true")
                time.sleep(8)
                pc = ev("document.querySelector('#kp video').currentTime")
                sent = ev("JSON.stringify(window.__out||[])")
                seeks = [m for m in friend.got if m.get("t") == "state" and m.get("why") == "seek"]
                rp = friend.room_pos()
                exp_room = ROOM + ((time.time() - t0) if playing else 0)
                ok = not seeks and rp is not None and rp < ROOM + 10 and pc < exp_room + 6   # headless може не дати автостарт — тоді плеєр стоїть на місці кімнати
                print(("OK  " if ok else "✗   ") + f"захід у кімнату ({'грає' if playing else 'пауза'}) з resume {RES} с, кімната {ROOM:.0f} с: "
                      f"плеєр {pc:.1f}, кімната {rp}, seek у кімнату: {len(seeks)}, надіслано {sent}")
                fails += not ok
                friend.s.close()
                time.sleep(0.5)
            if fails:
                F.append("join")
            print("\n" + ("✓ усе гаразд" if not F else f"✗ помилок: {len(F)}"))
            return 1 if F else 0
        if "--peer" in sys.argv or "--android" in sys.argv:
            # Другий ГЛЯДАЧ З ІНШОГО АКАУНТА (телефон) сидить у кімнаті; ПК перемотує смугою. Раніше «Разом» тестувалось наодинці
            # (peers==1), а сервер гасить play/pause з розбіжною позицією лише коли в кімнаті є інші.
            import kinoweb as _K
            import web as _W
            _W.dirs.role_names[776] = _W.KINOLOH_ROLE
            _W.dirs.members[D.OLYA]["roles"] = [776]
            mv0 = [("пауза при відставанні плеєра (не перемотка)", {"slow": True})]
            scenario("Два акаунти, ПК відстає й тисне паузу", False, True, mv0, 0, twin=D.OLYA)
            mv = [(f"ПК смуга {d:+d}, порядок {o}", {"d": d, "tv": None, "order": o}) for o in ("pause→seek", "same") for d in (-100, 70)]
            for lag in (0, 400):
                for playing in (True, False):
                    scenario(f"Два акаунти, ПК+телефон(глядач), канал +{lag} мс, " + ("грає" if playing else "пауза"), False, playing, mv, lag, twin=D.OLYA)
            print("\n" + ("✓ усе гаразд" if not F else f"✗ помилок: {len(F)}"))
            return 1 if F else 0
        if "--twin" in sys.argv:
            twin_moves = [(f"ТВ того ж акаунта шле {k} за {g:+d} мс від смуги ПК {'+100' if i % 2 == 0 else '−60'}",
                           {"d": 100 if i % 2 == 0 else -60, "tv": k, "tv_ms": g})
                          for i, (k, g) in enumerate((k, g) for k in ("pause", "play") for g in (-300, -60, 0, 60, 300))]
            for lag in (400,):
                for playing in (True, False):
                    scenario(f"Один акаунт, ПК+ТВ, канал +{lag} мс, " + ("грає" if playing else "пауза"), False, playing, twin_moves, lag, twin=True)
            print("\n" + ("✓ усе гаразд" if not F else f"✗ помилок: {len(F)}"))
            return 1 if F else 0
        moves = [("вперед +60", 60), ("назад −40", -40), ("вперед +80", 80), ("назад −120", -120)]
        for solo in (() if "--fast" in sys.argv or "--scrub" in sys.argv else (True, False)):
            for playing in (True, False):
                scenario(("соло" if solo else "Разом") + (" грає" if playing else " пауза"), solo, playing, moves)
        fast = [("швидко +20,+40,+60", (80, [20, 40, 60])), ("швидко −10,−20,−30", (80, [-10, -20, -30])), ("двічі +60,+90", (150, [60, 90]))]
        scrub = [("смуга назад −100", [-100, 120]), ("смуга вперед +70", [70, 120]), ("смуга тягну −50", [-50, 1500])]
        for lag in (0, 400):
            for playing in (True, False):
                scenario(f"Разом, смуга Chrome, канал +{lag} мс, " + ("грає" if playing else "пауза"), False, playing, scrub, lag)
        if "--scrub" in sys.argv:
            return 1 if F else 0
        for lag in (0, 400):
            for playing in (True, False):
                scenario(f"Разом, канал +{lag} мс, " + ("грає" if playing else "пауза"), False, playing, [("вперед +50", 50)] + fast, lag)
    finally:
        if android_cleanup:
            android_cleanup()
        stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + ("✓ усе гаразд" if not F else f"✗ помилок: {len(F)}"))
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
