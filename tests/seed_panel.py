"""Своя панель плеєра роздачі (/kino/seed/…): та сама, що у фільму. Справжній headless Chrome, сайт на тимчасовій базі;
роздача — два тимчасові mkv (H.264 + дві доріжки AAC) із ffmpeg, тож /seek, /live.mp4 і кімната — справжні.
Перевіряє: панель до/після старту; пуск/пауза (і що це йде в кімнату); клік і подвійний клік; стрілки й смугу (одна
перемотка); гучність; озвучку й серії; ховання за 3 с; дотик; 320/390/768/1440 без гортання вбік; ТВ — як було.
Запуск: python tests/seed_panel.py [--shots DIR]"""
from __future__ import annotations

import base64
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
for _n in ("ffmpeg", "ffprobe"):                        # seedweb за замовчуванням шукає /usr/bin
    os.environ.setdefault(_n.upper(), shutil.which(_n) or _n)
D.TV_UA = D.DESK_UA
SHOTS = sys.argv[sys.argv.index("--shots") + 1] if "--shots" in sys.argv else None
DUR = 180

PRE = r"""window.__errs=[];window.addEventListener('error',function(e){__errs.push(String(e.message)+' @'+e.lineno)});
window.__fs=[];(function(){var f=Element.prototype.requestFullscreen;Element.prototype.requestFullscreen=function(){
__fs.push(this.className);return f.apply(this,arguments)}})();
window.__out=[];(function(){var s=WebSocket.prototype.send;WebSocket.prototype.send=function(d){
try{var o=JSON.parse(d);if(o.t!=='ping'&&o.t!=='diag')__out.push(o.t)}catch(e){}return s.call(this,d)}})();"""

STATE = r"""(function(){function r(s){var e=document.querySelector(s);if(!e)return null;var c=getComputedStyle(e);
if(c.display==='none'||c.visibility==='hidden')return null;var b=e.getBoundingClientRect();if(!b.width||!b.height)return null;
return [Math.round(b.left),Math.round(b.top),Math.round(b.right),Math.round(b.bottom)]}
var box=document.querySelector('.k-swbox'),k=box.getBoundingClientRect();
var o={box:r('.k-swbox'),bar:r('.kp-bar'),big:r('.kp-big'),menu:r('.kp-menu'),old:r('#kswctl'),ui:r('.kp-ui'),cls:box.className,
over:document.documentElement.scrollWidth-innerWidth,vw:innerWidth,time:(document.querySelector('.kp-time')||{}).textContent};
o.outside=[].filter.call(document.querySelectorAll('.kp-ui button,.kp-ui .kp-tl,.kp-ui .kp-time,.kp-ui input'),function(e){
var b=e.getBoundingClientRect();return b.width&&(b.left<k.left-1||b.right>k.right+1||b.top<k.top-1||b.bottom>k.bottom+1)})
.map(function(e){return e.className});
o.small=[].filter.call(document.querySelectorAll('.kp-ui button'),function(e){var b=e.getBoundingClientRect();
return b.width&&(b.width<43.5||b.height<39.5)}).map(function(e){return e.className});
return o})()"""


def make(path: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size=640x360:rate=15:duration={DUR}",
                    "-f", "lavfi", "-i", f"sine=frequency=300:duration={DUR}", "-f", "lavfi", "-i", f"sine=frequency=600:duration={DUR}",
                    "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-g", "30", "-keyint_min", "30", "-sc_threshold", "0",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-metadata:s:a:0", "language=ukr",
                    "-metadata:s:a:1", "language=eng", path], check=True)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="vm-seed-")
    R, _ids, _cookie, base, stop = D.start(1440, 900, None)
    F: list[str] = []
    try:
        files = [os.path.join(tmp, f"Show.S01E0{n}.mkv") for n in (1, 2)]
        for p in files:
            make(p)
        K = D.GL["K"]

        async def seed_videos(h):
            return [{"i": i, "name": os.path.basename(p), "path": p, "size": os.path.getsize(p)} for i, p in enumerate(files)]
        K.seed_videos = seed_videos

        R.set_cookie(D.OWNER)
        c = R.c
        ev = c.ev
        c.call("Page.addScriptToEvaluateOnNewDocument", source=PRE)
        page = base + f"/kino/seed/{D.SEED_H[0]}"

        def ok(tag: str, cond, detail="") -> None:
            print(("OK  " if cond else "FAIL ") + tag + (f": {detail}" if detail != "" else ""), flush=True)
            if not cond:
                F.append(tag)

        def size(w: int, h: int, touch: bool = False) -> None:
            c.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=touch)
            c.call("Emulation.setTouchEmulationEnabled", enabled=touch, maxTouchPoints=5 if touch else 1)
            time.sleep(0.5)

        def wait(js: str, sec: float = 15) -> bool:
            for _ in range(int(sec / 0.2)):
                try:
                    if ev(js):
                        return True
                except RuntimeError:
                    pass
                time.sleep(0.2)
            return False

        def center(sel: str):
            return ev(f"(function(){{var b=document.querySelector({json.dumps(sel)}).getBoundingClientRect();"
                      "return [b.left+b.width/2,b.top+b.height/2,b.left,b.width]})()")

        def mouse(kind: str, x: float, y: float, **kw) -> None:
            c.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, **kw)

        def click(sel: str) -> None:
            mouse("mouseMoved", *center(sel)[:2])
            time.sleep(0.3)
            x, y = center(sel)[:2]
            mouse("mouseMoved", x, y)
            mouse("mousePressed", x, y, button="left", clickCount=1)
            mouse("mouseReleased", x, y, button="left", clickCount=1)
            time.sleep(0.45)

        def key(k: str, code: str, vk: int, text: str = "") -> None:
            c.call("Input.dispatchKeyEvent", type="keyDown", key=k, code=code, windowsVirtualKeyCode=vk, **({"text": text} if text else {}))
            c.call("Input.dispatchKeyEvent", type="keyUp", key=k, code=code, windowsVirtualKeyCode=vk)
            time.sleep(0.5)

        def shot(name: str) -> None:
            if not SHOTS:
                return
            os.makedirs(SHOTS, exist_ok=True)
            png = c.call("Page.captureScreenshot", format="png")["data"]
            with open(os.path.join(SHOTS, name + ".png"), "wb") as f:
                f.write(base64.b64decode(png))

        def playing() -> bool:                            # і вже не «вантажиться» (домотування від ключового кадру)
            return wait("__v.readyState>=3 && !__v.paused && __v.currentTime>0.3 && "
                        "!document.querySelector('.k-swbox').classList.contains('kp-busy')")

        def open_page(start: bool = True) -> None:
            c.call("Page.navigate", url=page)
            wait("document.readyState==='complete' && !!document.querySelector('#kswv')")
            time.sleep(0.4)
            ev("window.__v=document.getElementById('kswv');var s=document.getElementById('knstage');if(s)s.classList.add('playing');"
               "document.querySelector('.k-swbox').scrollIntoView({block:'center'});0")
            if start:
                c.call("Runtime.evaluate", expression="document.getElementById('kswgo').click();0", userGesture=True)
                playing()
                time.sleep(1.0)

        def at() -> float:                                # місце в фільмі за панеллю, с
            t = ev("document.querySelector('.kp-tl').getAttribute('aria-valuenow')")
            return float(t)

        outs = lambda t: ev(f"__out.filter(function(x){{return x==={json.dumps(t)}}}).length")  # noqa: E731

        size(1440, 900)
        c.call("Page.navigate", url=base + "/kino")
        time.sleep(0.6)
        ev("localStorage.clear();0")
        open_page(start=False)
        st = ev(STATE)
        ok("до старту: панелі не видно, старих кнопок теж, є «Дивитись тут»", st["ui"] is None and st["old"] is None
           and ev("!document.getElementById('kswgo').hidden"), st)
        shot("seed-1440-start")
        open_page()
        st = ev(STATE)
        ok("після старту: панель є, старих кнопок нема", st["bar"] and st["old"] is None and not ev("__v.controls"), st)
        ok("панель усередині відео, відео на всю ширину", st["box"][2] - st["box"][0] > 900 and st["bar"][3] <= st["box"][3], st["box"])

        ev("__v.muted=true;__out.length=0;0")
        click(".kp-play")
        ok("кнопка пауза — і в кімнату", ev("__v.paused") and outs("pause") == 1, ev("__out"))
        ok("на паузі — великі кнопки посередині", ev(STATE)["big"] is not None)
        shot("seed-1440-paused")
        click(".kp-big")
        ok("велика кнопка — далі", not ev("__v.paused") and outs("play") == 1, ev("__out"))
        x, y = center("#kswv")[:2]
        ev("__out.length=0;0")
        click("#kswv")
        time.sleep(0.5)
        ok("клік по відео — одна пауза", ev("__v.paused") and outs("pause") == 1, ev("__out"))
        click("#kswv")
        time.sleep(0.5)
        ok("ще клік — далі", not ev("__v.paused"))
        ev("__fs.length=0;__out.length=0;0")
        mouse("mouseMoved", x, y)
        for n in (1, 2):
            mouse("mousePressed", x, y, button="left", clickCount=n)
            mouse("mouseReleased", x, y, button="left", clickCount=n)
            time.sleep(0.05)
        time.sleep(0.9)
        ok("подвійний клік — повний екран на .k-swbox, без паузи", ev("__fs.length===1 && /k-swbox/.test(__fs[0]) && !__v.paused")
           and outs("pause") == 0, ev("[__fs,__out]"))
        if ev("!!document.fullscreenElement"):
            st = ev(STATE)
            ok("на весь екран: відео на весь екран, панель у ньому", st["box"][3] - st["box"][1] > 800 and st["outside"] == [], st)
            shot("seed-1440-fullscreen")
            ev("document.exitFullscreen();0")
            time.sleep(0.6)
        ev("__fs.length=0;0")
        key("f", "KeyF", 70, "f")
        ok("клавіша f — повний екран", ev("__fs.length===1"), ev("__fs"))
        if ev("!!document.fullscreenElement"):
            ev("document.exitFullscreen();0")
            time.sleep(0.6)

        time.sleep(1.0)
        t0 = at()
        ev("__out.length=0;0")
        key("ArrowRight", "ArrowRight", 39)
        playing()
        time.sleep(1.5)
        ok("стрілка: +15 с, seek у кімнату", 12 < at() - t0 < 26 and outs("seek") >= 1, [t0, at(), ev("__out")])
        ev("__out.length=0;0")
        mouse("mouseMoved", *center(".kp-tl")[:2])
        time.sleep(0.3)
        _x, y, left, w = center(".kp-tl")
        mouse("mousePressed", left + w * 0.2, y, button="left", clickCount=1)
        for k in (0.3, 0.4, 0.5, 0.6):
            mouse("mouseMoved", left + w * k, y, button="left", buttons=1)
        ok("поки тягнуть — без перемоток", outs("seek") == 0 and abs(at() - DUR * 0.6) < 4, [ev("__out"), at()])
        mouse("mouseReleased", left + w * 0.6, y, button="left", clickCount=1)
        time.sleep(0.3)
        ok("одразу після відпускання смуга на новому місці", abs(at() - DUR * 0.6) < 6, at())
        playing()
        time.sleep(1.5)
        ok("відпустили: один seek, грає з 60%", outs("seek") == 1 and abs(at() - DUR * 0.6) < 8 and not ev("__v.paused"), [ev("__out"), at()])

        click(".kp-mute")
        muted = ev("__v.muted")
        ev("__out.length=0;0")
        key(" ", "Space", 32, " ")
        ok("після кліку мишкою пробіл — пауза, а не повтор кнопки", ev("__v.paused") and ev("__v.muted") == muted, ev("__out"))
        key(" ", "Space", 32, " ")
        ok("і знову пуск", not ev("__v.paused"))
        ev("__v.muted=false;0")
        time.sleep(0.3)
        ev("(function(){var r=document.querySelector('.kp-vol');r.value='35';r.dispatchEvent(new Event('input'))})()")
        time.sleep(0.3)
        ok("повзунок гучності — і в старому, і в памʼяті", ev("Math.abs(__v.volume-0.35)<0.01 && document.getElementById('kswvol').value==='35' && localStorage.getItem('kino-vol')==='0.35'"))
        click(".kp-mute")
        ok("кнопка звуку вимикає", ev("__v.muted && document.querySelector('.kp-vol').value==='0'"))

        click(".kp-ear")
        ok("меню озвучки: дві доріжки", ev("document.querySelectorAll('.kp-item').length===2"), ev("document.querySelector('.kp-menu').textContent"))
        shot("seed-1440-audio")
        src = ev("__v.src")
        click(".kp-item[aria-checked=true]")
        ok("та сама доріжка — потік не перезапускаємо", ev("__v.src") == src)
        click(".kp-ear")
        click(".kp-item[aria-checked=false]")
        ok("друга озвучка — новий потік з тим місцем", wait("__v.src.indexOf('&a=2')>0") and playing(), ev("__v.src"))
        time.sleep(1.0)
        ev("__v.pause();0")
        ev("void __v.play();0")

        ev("document.querySelector('.kp-ear').focus();0")
        key(" ", "Space", 32, " ")
        ok("пробіл на кнопці панелі відкриває меню", ev("!document.querySelector('.kp-menu').hidden"))
        key("Escape", "Escape", 27)
        ok("Esc закриває, фокус назад", ev("document.querySelector('.kp-menu').hidden && document.activeElement.classList.contains('kp-ear')"))
        ev("document.activeElement.blur();0")

        mouse("mouseMoved", 600, 400)
        time.sleep(4.2)
        st = ev(STATE)
        ok("3 с спокою: панель сховалась", st["bar"] is None and "kp-hide" in st["cls"], st["cls"])
        mouse("mouseMoved", 610, 420)
        time.sleep(0.5)
        ok("рух миші повертає", ev(STATE)["bar"] is not None)
        click(".kp-ear")
        time.sleep(4.0)
        ok("з відкритим меню не ховається", ev(STATE)["menu"] is not None)
        click(".kp-ear")
        click(".kp-play")
        time.sleep(4.0)
        ok("на паузі не ховається", ev("__v.paused") and ev(STATE)["bar"] is not None)

        click(".kp-eps")
        ok("меню серій", ev("document.querySelectorAll('.kp-item').length===2 && document.querySelector('.kp-mh').textContent==='Серія'"))
        click(".kp-item[aria-checked=false]")
        ok("друга серія заграла", wait("__v.src.indexOf('/1/live.mp4')>0") and playing(), ev("__v.src"))
        time.sleep(0.8)
        ok("назва серії у панелі", "S01E02" in ev("document.querySelector('.kp-title').textContent").upper()
           or "2" in ev("document.querySelector('.kp-title').textContent"), ev("document.querySelector('.kp-title').textContent"))

        for w_, h_, touch in ((1440, 900, False), (768, 1024, True), (390, 844, True), (320, 700, True)):
            size(w_, h_, touch)
            open_page()
            ev("__v.muted=true;0")
            click(".kp-play")
            time.sleep(0.6)
            st = ev(STATE)
            ok(f"{w_}px: на паузі панель і великі кнопки у відео, без гортання вбік", st["bar"] and st["big"] and st["over"] <= 0 and not st["outside"]
               and st["box"][2] <= st["vw"], st)
            if touch:
                ok(f"{w_}px: кнопки під палець", not st["small"], st["small"])
            shot(f"seed-{w_}-paused")
            click(".kp-eps")
            st = ev(STATE)
            m, k = st["menu"], st["box"]
            ok(f"{w_}px: меню серій у межах відео", m and m[0] >= k[0] and m[1] >= k[1] and m[2] <= k[2] + 1
               and m[3] <= st["bar"][1] + 1 and st["over"] <= 0, [m, k])
            shot(f"seed-{w_}-menu")
            click(".kp-eps")
            ev("void __v.play();0")
            time.sleep(1.0)
            shot(f"seed-{w_}-playing")

        size(390, 844, True)
        open_page()
        ev("__v.muted=true;0")
        time.sleep(4.2)
        ok("телефон: панель сховалась", ev(STATE)["bar"] is None)
        x, y = center("#kswv")[:2]

        def tap() -> None:
            c.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y - 20}])
            c.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
            time.sleep(0.8)

        tap()
        ok("телефон: дотик показує, не ставить паузу", ev(STATE)["bar"] is not None and not ev("__v.paused"))
        tap()
        ok("телефон: другий дотик ховає", ev(STATE)["bar"] is None and not ev("__v.paused"))
        ok("без помилок JS", ev("__errs") == [], ev("__errs"))

        # ТВ (html.tv): сайт сам плеєр роздачі там не віддає (програма грає своїм), тож клас ставимо самі — перевіряємо запобіжник
        c.call("Page.addScriptToEvaluateOnNewDocument", source="new MutationObserver(function(m,o){var h=document.documentElement;"
               "if(h){h.classList.add('tv')}if(document.body){o.disconnect()}}).observe(document,{childList:true,subtree:true});")
        size(960, 540)
        open_page()
        st = ev("({tv:document.documentElement.classList.contains('tv'),ui:!!document.querySelector('.kp-ui'),"
                "on:document.getElementById('ksw').classList.contains('kp-on'),errs:__errs})")
        ok("ТВ: без панелі, розмітка як була", st == {"tv": True, "ui": False, "on": False, "errs": []}, st)
    finally:
        stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("FAIL" if F else "OK", *F, sep="\n  ")
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
