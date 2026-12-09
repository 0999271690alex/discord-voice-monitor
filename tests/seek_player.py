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


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="vm-seek-")
    import kinoweb as K
    K.LIB = os.path.join(tmp, "lib")
    R, ids, cookie, base, stop = D.start(1280, 720, None)
    F: list[str] = []
    try:
        iid = ids["Королівство"]
        make_hls(os.path.join(K.LIB, f"k{iid}", "0"))
        D.GL["core"].db.x("UPDATE kino_items SET meta=? WHERE id=?",
                          (json.dumps({"files": [{"n": 0, "src": "Film.mkv", "duration": DUR, "height": 180, "width": 320}]}), iid))
        R.set_cookie(D.OWNER)
        ev = R.c.ev

        R.c.call("Page.addScriptToEvaluateOnNewDocument", source=LAG)

        def scenario(name: str, solo: bool, playing: bool, moves: list, lag: int = 0) -> None:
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
            for label, delta in moves:
                before = ev("__v.currentTime")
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
        stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + ("✓ усе гаразд" if not F else f"✗ помилок: {len(F)}"))
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
