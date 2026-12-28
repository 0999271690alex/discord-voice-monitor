"""Своя панель плеєра фільму/серії (#kp): замість рідних кнопок браузера. Справжній headless Chrome, HLS із ffmpeg
(потрібен ffmpeg), сайт на тимчасовій базі. Мишка й клавіші — справжні події (CDP).
Перевіряє: панель на ПК і рідні кнопки на ТВ; пуск/пауза; перемотка по смузі (тягнути = одна перемотка, і в «Разом»);
гучність між серіями; озвучка й субтитри з панелі; «Разом / Сам(-а)»; «Переходити разом» у шестерні; ховання за 3 с;
«Пропустити заставку» й «Наступна серія» видні й не накривають панель на 320/390/768/1440; нема гортання вбік.
Запуск: python tests/panel_player.py [--shots DIR]
Повний екран headless Chrome не дає («not granted») — перевіряється лише виклик kp.requestFullscreen()."""
from __future__ import annotations

import base64
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dpad_tv as D  # noqa: E402
import seek_player as S  # noqa: E402
import subs_player as P  # noqa: E402

D.STUB = ""
D.TV_UA = D.DESK_UA
SHOTS = sys.argv[sys.argv.index("--shots") + 1] if "--shots" in sys.argv else None

PRE = r"""window.__errs=[];window.addEventListener('error',function(e){__errs.push(String(e.message)+' @'+e.lineno)});
window.__fs=[];(function(){var f=Element.prototype.requestFullscreen;Element.prototype.requestFullscreen=function(){
__fs.push(this.id);return f.apply(this,arguments)}})();
window.__out=[];(function(){var s=WebSocket.prototype.send;WebSocket.prototype.send=function(d){
try{var o=JSON.parse(d);if(o.t!=='ping'&&o.t!=='diag')__out.push(o.t)}catch(e){}return s.call(this,d)}})();"""

# що видно з панелі й плаваючих кнопок: прямокутники відносно вікна
BOXES = r"""(function(){function r(s){var e=document.querySelector(s);if(!e||e.hidden)return null;var c=getComputedStyle(e);
if(c.display==='none'||c.visibility==='hidden')return null;var b=e.getBoundingClientRect();if(!b.width||!b.height)return null;
return [Math.round(b.left),Math.round(b.top),Math.round(b.right),Math.round(b.bottom)]}
var o={kp:r('#kp'),bar:r('.kp-bar'),skip:r('#kskip'),next:r('#knext'),pip:r('.kp-pip'),mute:r('.kp-mute'),
back:r('.kp-mid .kp-skip'),big:r('.kp-big'),fwd:r('.kp-mid .kp-skip:last-child'),menu:r('.kp-menu'),
over:document.documentElement.scrollWidth-innerWidth,vw:innerWidth,cls:document.getElementById('kp').className};
o.outside=[].filter.call(document.querySelectorAll('.kp-bar button,.kp-bar .kp-tl,.kp-bar .kp-time,.kp-bar input'),function(e){
var b=e.getBoundingClientRect(),k=document.getElementById('kp').getBoundingClientRect();
return b.width&&(b.left<k.left-1||b.right>k.right+1||b.top<k.top-1||b.bottom>k.bottom+1)}).map(function(e){return e.className});
o.small=[].filter.call(document.querySelectorAll('.kp-ui button'),function(e){var b=e.getBoundingClientRect();
return b.width&&(b.width<43.5||b.height<39.5)}).map(function(e){return e.className+' '+e.getAttribute('aria-label')});
return o})()"""


def hit(a, b) -> bool:
    return bool(a and b and a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3])


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="vm-panel-")
    import kinoweb as K
    K.LIB = os.path.join(tmp, "lib")
    R, ids, _cookie, base, stop = D.start(1440, 900, None)
    F: list[str] = []
    try:
        iid = ids["Королівство"]
        files = []
        for n in (0, 1, 2):
            d = os.path.join(K.LIB, f"k{iid}", str(n))
            P.make_hls2(d)
            subs = []
            for j, (label, lang, word) in enumerate([("Українська · Full", "ukr", "ПОВНІ"), ("English · Full", "eng", "ENG")]):
                P.vtt(os.path.join(d, f"sub{j}.vtt"), word, n)
                subs.append({"file": f"sub{j}.vtt", "lang": lang, "label": label})
            files.append({"n": n, "src": f"S01E0{n + 1}.mkv", "duration": S.DUR, "height": 180, "width": 320, "subs": subs,
                          "intro": [2, 100], "outro": 200,
                          "audio": [{"i": j, "label": lb, "lang": lg} for j, (lb, lg) in enumerate(P.AUD[0])]})
        D.GL["core"].db.x("UPDATE kino_items SET kind='series', meta=? WHERE id=?", (json.dumps({"files": files}), iid))
        R.set_cookie(D.OWNER)
        c = R.c
        ev = c.ev
        c.call("Page.addScriptToEvaluateOnNewDocument", source=PRE)

        def ok(tag: str, cond, detail="") -> None:
            print(("OK  " if cond else "✗   ") + tag + (f": {detail}" if detail != "" else ""), flush=True)
            if not cond:
                F.append(tag)

        def size(w: int, h: int, touch: bool = False) -> None:
            c.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=touch)
            c.call("Emulation.setTouchEmulationEnabled", enabled=touch, maxTouchPoints=5 if touch else 1)
            time.sleep(0.5)

        def wait(js: str, sec: float = 10) -> bool:
            for _ in range(int(sec / 0.2)):
                try:
                    if ev(js):
                        return True
                except RuntimeError:
                    pass
                time.sleep(0.2)
            return False

        def open_ep(n: int, play: bool = True) -> None:
            c.call("Page.navigate", url=base + f"/kino/{iid}?n={n}")
            wait(f"document.readyState==='complete' && !!document.querySelector('#kv') && location.search==='?n={n}'")
            time.sleep(0.4)
            ev("window.__v=document.getElementById('kv');var s=document.getElementById('knstage');if(s)s.classList.add('playing');"
               "document.getElementById('kp').scrollIntoView({block:'center'});0")
            wait("__v.readyState>=2")
            if play:
                c.call("Runtime.evaluate", expression="void __v.play().catch(function(){});0", userGesture=True)
                wait("__v.currentTime>0.5 && !__v.paused")
            time.sleep(0.3)

        def center(sel: str):
            return ev(f"(function(){{var b=document.querySelector({json.dumps(sel)}).getBoundingClientRect();"
                      "return [b.left+b.width/2,b.top+b.height/2,b.left,b.width]})()")

        def mouse(kind: str, x: float, y: float, **kw) -> None:
            c.call("Input.dispatchMouseEvent", type=kind, x=x, y=y, **kw)

        def click(sel: str, count: int = 1) -> None:
            mouse("mouseMoved", *center(sel)[:2])            # спершу миша — панель прокидається
            time.sleep(0.25)
            x, y = center(sel)[:2]
            mouse("mouseMoved", x, y)
            mouse("mousePressed", x, y, button="left", clickCount=count)
            mouse("mouseReleased", x, y, button="left", clickCount=count)
            time.sleep(0.45)

        def key(k: str, code: str, vk: int, text: str = "") -> None:
            c.call("Input.dispatchKeyEvent", type="keyDown", key=k, code=code, windowsVirtualKeyCode=vk, **({"text": text} if text else {}))
            c.call("Input.dispatchKeyEvent", type="keyUp", key=k, code=code, windowsVirtualKeyCode=vk)
            time.sleep(0.45)

        def choose(text: str) -> None:                    # пункт відкритого меню за назвою
            ev("(function(){var b=[].filter.call(document.querySelectorAll('.kp-item'),function(x){return x.querySelector('.kp-lb')"
               ".textContent===%s})[0];b.scrollIntoView({block:'nearest'});b.setAttribute('data-t','1')})()" % json.dumps(text))
            click(".kp-item[data-t]")

        def close_menu() -> None:
            ev("if(!document.querySelector('.kp-menu').hidden) document.querySelector('.kp-b[aria-expanded=true]').click();0")
            time.sleep(0.3)

        def pick(opener: str, text: str) -> None:
            close_menu()
            click(opener)
            choose(text)

        def gear(row: str, text: str) -> None:            # шестерня → рядок → значення
            close_menu()
            click(".kp-gear")
            row_click(row)
            choose(text)

        def row_click(key: str) -> None:
            ev(f"document.querySelector('.kp-item[data-k={key}]').scrollIntoView({{block:'nearest'}});0")
            click(f".kp-item[data-k={key}]")

        def rows() -> list:
            return ev("[].map.call(document.querySelectorAll('.kp-item'),function(x){var v=x.querySelector('.kp-val');"
                      "return [x.getAttribute('data-k'),v?v.textContent:'']})")

        def space() -> None:
            key(" ", "Space", 32, " ")

        def double(x: float, y: float, gap: float) -> None:    # два кліки мишкою з паузою між ними
            mouse("mouseMoved", x, y)
            for n in (1, 2):
                mouse("mousePressed", x, y, button="left", clickCount=n)
                mouse("mouseReleased", x, y, button="left", clickCount=n)
                if n == 1:
                    time.sleep(gap)
            time.sleep(0.9)

        def leave_fs() -> None:
            if ev("!!document.fullscreenElement"):
                ev("document.exitFullscreen();0")
                time.sleep(0.6)

        def shot(name: str) -> None:
            if not SHOTS:
                return
            os.makedirs(SHOTS, exist_ok=True)
            b = ev(BOXES)["kp"]
            y = ev("window.pageYOffset")
            png = c.call("Page.captureScreenshot", clip={"x": b[0], "y": b[1] + y, "width": b[2] - b[0], "height": b[3] - b[1], "scale": 1},
                         captureBeyondViewport=True)["data"]
            with open(os.path.join(SHOTS, name + ".png"), "wb") as f:
                f.write(base64.b64decode(png))

        # ── ПК, сам ──
        size(1440, 900)
        c.call("Page.navigate", url=base + "/kino")
        time.sleep(0.6)
        ev("localStorage.clear();localStorage.setItem('kino-solo','1');0")
        open_ep(0)
        st = ev("({ui:!!document.querySelector('#kp.k-ui .kp-ui'),controls:__v.controls,"
                "dup:['#kroom','#kfollow','#kaudio','#ksubs','#kspeed'].filter(function(s){var e=document.querySelector(s);"
                "return e&&e.getClientRects().length}),vlc:!!document.querySelector('.k-ctl a[href*=vlc]').getClientRects().length,"
                "title:document.querySelector('.kp-title').textContent,errs:__errs})")
        ok("панель є, рідні кнопки вимкнені", st["ui"] and not st["controls"], st)
        ok("дублі під плеєром сховані, VLC лишився", not st["dup"] and st["vlc"], st["dup"])

        w = ev("[document.getElementById('kp').clientWidth, document.querySelector('.kn-main').clientWidth]")
        ok("плеєр на всю ширину", w[0] > w[1] - 130, w)
        click(".kp-play")
        ok("кнопка пауза", ev("__v.paused"))
        click(".kp-big")
        ok("велика ▶ посередині", not ev("__v.paused"))
        click("#kv")
        time.sleep(0.3)
        ok("клік по відео — пауза (одна)", ev("__v.paused"))
        click("#kv")
        time.sleep(0.3)
        ok("клік по відео — далі", not ev("__v.paused"))
        t0 = ev("__v.currentTime")
        key("ArrowRight", "ArrowRight", 39)
        ok("стрілка → +15 с", 12 < ev("__v.currentTime") - t0 < 19, ev("__v.currentTime") - t0)
        key("k", "KeyK", 75, "k")
        ok("клавіша k — пауза", ev("__v.paused"))
        ev("document.querySelector('.kp-gear').focus();0")
        key(" ", "Space", 32, " ")
        ok("пробіл на кнопці панелі тисне кнопку, а не плеєр", ev("!document.querySelector('.kp-menu').hidden && __v.paused"))
        key("Escape", "Escape", 27)
        ok("Esc закриває меню, фокус на кнопці", ev("document.querySelector('.kp-menu').hidden && document.activeElement.classList.contains('kp-gear')"))
        click(".kp-mid .kp-skip:last-child")
        click(".kp-mid .kp-skip")
        ev("document.activeElement.blur();0")

        # мишка не лишає фокуса: пробіл — це пауза, а не повтор останньої кнопки
        ev("void __v.play();0")
        time.sleep(0.4)
        click(".kp-mute")
        muted = ev("__v.muted")
        space()
        ok("після кліку мишкою пробіл ставить паузу, кнопку не повторює", ev("__v.paused") and ev("__v.muted") == muted
           and ev("!document.querySelector('.kp-ui').contains(document.activeElement)"))
        space()
        ok("і пробіл знову пускає", not ev("__v.paused"))
        click(".kp-mute")
        click(".kp-gear")
        ok("меню мишкою не забирає фокус", ev("!document.querySelector('.kp-menu').hidden && !document.querySelector('.kp-menu').contains(document.activeElement)"))
        click(".kp-gear")
        ok("та сама кнопка закриває меню", ev("document.querySelector('.kp-menu').hidden"))
        x_, y, left, w = center(".kp-vol")
        mouse("mousePressed", left + w * 0.9, y, button="left", clickCount=1)
        mouse("mouseMoved", left + w * 0.5, y, button="left", buttons=1)
        mouse("mouseReleased", left + w * 0.5, y, button="left", clickCount=1)
        time.sleep(0.4)
        vol0, t0 = ev("__v.volume"), ev("__v.currentTime")
        key("ArrowRight", "ArrowRight", 39)
        ok("після повзунка гучності стрілка перемотує, а не крутить гучність", ev("document.activeElement!==document.querySelector('.kp-vol')")
           and ev("__v.volume") == vol0 and 0.2 < vol0 < 0.8 and ev("__v.currentTime") - t0 > 12, [vol0, ev("__v.currentTime") - t0])
        space()
        ok("після повзунка пробіл ставить паузу", ev("__v.paused"))
        ev("__v.volume=1;0")
        busy = "document.getElementById('kp').classList.contains('kp-busy')"
        ev("__v.dispatchEvent(new Event('waiting'));0")
        time.sleep(0.6)
        ok("вантажиться — кружечок", ev(busy) and ev("getComputedStyle(document.querySelector('.kp-spin')).display==='block'"))
        ev("__v.dispatchEvent(new Event('playing'));0")
        ok("заграло — кружечка нема", not ev(busy))
        ev("__v.currentTime=30;0")
        time.sleep(1.5)
        ok("на паузі дані прийшли — кружечка нема", not ev(busy))

        # смуга перемотки: тягнемо — одна перемотка після відпускання
        ev("window.__seeks=0;__v.addEventListener('seeking',function(){__seeks++});__v.pause();0")
        mouse("mouseMoved", *center(".kp-tl")[:2])
        time.sleep(0.3)
        _x, y, left, w = center(".kp-tl")
        mouse("mousePressed", left + w * 0.2, y, button="left", clickCount=1)
        for k in (0.3, 0.4, 0.5, 0.6):
            mouse("mouseMoved", left + w * k, y, button="left", buttons=1)
        mid_state = ev("({s:__seeks,tip:document.querySelector('.kp-tip').textContent,now:+document.querySelector('.kp-tl').getAttribute('aria-valuenow')})")
        ok("поки тягнуть — без перемоток, є час над смугою", mid_state["s"] == 0 and abs(mid_state["now"] - S.DUR * 0.6) < 5 and ":" in mid_state["tip"], mid_state)
        mouse("mouseReleased", left + w * 0.6, y, button="left", clickCount=1)
        time.sleep(0.8)
        ok("відпустили — одна перемотка на 60%", ev("__seeks") == 1 and abs(ev("__v.currentTime") - S.DUR * 0.6) < 5, [ev("__seeks"), ev("__v.currentTime")])

        # озвучка й субтитри з панелі
        pick(".kp-cc", "English · Full")
        st = ev("({sel:document.getElementById('ksubs').value,on:[].filter.call(__v.textTracks,function(t){return t.mode==='showing'}).map(function(t){return t.label}),"
                f"saved:localStorage.getItem('kino-s4-{iid}'),line:document.querySelector('.kp-cc').getAttribute('data-on')}})")
        ok("субтитри з панелі", st["on"] == ["English · Full"] and st["saved"] == "English · Full" and st["line"] == "1", st)
        close_menu()
        click(".kp-cc")
        ok("вимкнення субтитрів зветься «Без субтитрів»", ev("document.querySelector('.kp-item .kp-lb').textContent==='Без субтитрів'"))
        click(".kp-cc")
        pick(".kp-ear", "English")
        st = ev(f"({{sel:document.getElementById('kaudio').selectedOptions[0].textContent,saved:localStorage.getItem('kino-a2-{iid}')}})")
        ok("озвучка з панелі", st == {"sel": "English", "saved": "English"}, st)

        # гучність
        ev("(function(){var r=document.querySelector('.kp-vol');r.value='35';r.dispatchEvent(new Event('input'))})()")
        time.sleep(0.3)
        click(".kp-mute")
        ok("🔇 вимикає звук", ev("__v.muted && localStorage.getItem('kino-muted')==='1' && document.querySelector('.kp-vol').value==='0'"))
        open_ep(1)
        st = ev(f"({{vol:__v.volume,muted:__v.muted,a:document.getElementById('kaudio').selectedOptions[0].textContent,s:document.getElementById('ksubs').selectedOptions[0].textContent}})")
        ok("наступна серія: гучність, озвучка й субтитри ті самі", st == {"vol": 0.35, "muted": True, "a": "English", "s": "English · Full"}, st)
        click(".kp-mute")
        ok("🔊 повертає 35%", ev("!__v.muted && Math.abs(__v.volume-0.35)<0.01"))
        ev("(function(){var r=document.querySelector('.kp-vol');r.value='0';r.dispatchEvent(new Event('input'))})()")
        time.sleep(0.3)
        click(".kp-mute")
        ok("повзунок у нулі → кнопка повертає звук", ev("!__v.muted && __v.volume===1"))

        # шестерня: список рядків «назва — значення ›»
        close_menu()
        click(".kp-gear")
        ok("шестерня — рядки зі значеннями, «Переходити разом» є і сам", rows() == [["nav-speed", "×1 ›"], ["nav-zoom", "100% ›"], ["follow", "Увімкнено"]]
           and ev("document.querySelector('[data-k=nav-speed] .kp-lb').textContent==='Швидкість'")
           and ev("document.querySelector('[data-k=follow]').textContent.indexOf('Діє в режимі «Разом»')>0"), rows())
        ok("меню відкрите — «Пропустити» не заважає", ev("getComputedStyle(document.getElementById('kskip')).visibility==='hidden'"))
        gear("nav-speed", "×1,5")
        ok("швидкість з панелі", ev("__v.playbackRate===1.5 && document.getElementById('kspeed').value==='1.5'")
           and ["nav-speed", "×1,5 ›"] in rows(), rows())
        gear("nav-zoom", "115%")
        ok("масштаб 115% памʼятається", ev("__v.style.transform==='scale(1.15)' && localStorage.getItem('kino-zoom')==='1.15'")
           and ["nav-zoom", "115% ›"] in rows())
        row_click("nav-zoom")
        row_click("back")
        ok("«‹ назад» повертає до списку", [r[0] for r in rows()] == ["nav-speed", "nav-zoom", "follow"], rows())
        key("Escape", "Escape", 27)
        ok("Esc закриває меню", ev("document.querySelector('.kp-menu').hidden"))
        # клавіатурою: фокус іде в підменю й назад
        ev("document.querySelector('.kp-gear').focus();0")
        space()
        key("ArrowDown", "ArrowDown", 40)
        key("Enter", "Enter", 13, "\r")
        ok("клавіатура: підменю, фокус на вибраному", ev("document.activeElement.getAttribute('data-k')==='z1.15'"), ev("document.activeElement.textContent"))
        key("Escape", "Escape", 27)
        ok("клавіатура: Esc — фокус назад на шестерню", ev("document.activeElement.classList.contains('kp-gear')"))
        ev("localStorage.removeItem('kino-zoom');document.activeElement.blur();0")

        # ховання
        open_ep(0)
        mouse("mouseMoved", 700, 300)
        ev("__v.currentTime=10;0")
        time.sleep(3.8)
        st = ev(BOXES)
        ok("3 с спокою: панель сховалась, «Пропустити заставку» видно", st["bar"] is None and st["skip"] and "kp-hide" in st["cls"], st["cls"])
        mouse("mouseMoved", 710, 320)
        time.sleep(0.5)
        st = ev(BOXES)
        ok("миша — панель знову є, кнопка над нею", st["bar"] and st["skip"] and not hit(st["bar"], st["skip"]), [st["bar"], st["skip"]])
        ev("__v.pause();0")
        time.sleep(3.6)
        ok("на паузі не ховається", ev(BOXES)["bar"] is not None)
        ok("«Пропустити заставку» — лаймова", ev("getComputedStyle(document.getElementById('kskip')).backgroundColor")=="rgb(198, 239, 95)")
        click("#kskip") if ev("!document.getElementById('kskip').hidden") else None
        ok("«Пропустити заставку» працює", ev("__v.currentTime>=99"), ev("__v.currentTime"))

        # повний екран: headless не дає, перевіряємо, що просимо саме #kp
        key("f", "KeyF", 70, "f")
        click(".kp-fs")
        ok("f і кнопка — повний екран на #kp", ev("__fs.length>=1 && __fs.every(function(x){return x==='kp'})"), ev("__fs"))
        if ev("!!document.fullscreenElement"):
            print("    (повний екран у цьому Chrome дали)")
            ev("document.exitFullscreen();0")
            time.sleep(0.5)

        # подвійний клік — повний екран, а пауза/пуск не змінюються, навіть повільний (і коли другий клік — по великій ▶)
        for gap, tag in ((0.05, "швидкий"), (0.3, "повільний, 300 мс")):
            open_ep(0)
            ev("__fs.length=0;0")
            x, y = center("#kv")[:2]
            double(x, y, gap)
            ok(f"подвійний клік ({tag}) посередині: повний екран, грає далі", ev("__fs.length===1 && !__v.paused"), ev("[__fs,__v.paused]"))
            leave_fs()
        open_ep(0)
        ev("__v.pause();__fs.length=0;0")
        time.sleep(0.4)
        x, y = center("#kv")[:2]
        double(x - 300, y, 0.3)
        ok("подвійний клік на паузі: лишається пауза", ev("__fs.length===1 && __v.paused"), ev("[__fs,__v.paused]"))
        leave_fs()

        # ── «Разом» ──
        click(".kp-mode button[aria-label='Разом']")
        time.sleep(1.2)
        st = ev("({solo:localStorage.getItem('kino-solo'),a:document.querySelector('.kp-mode button').getAttribute('aria-pressed'),"
                "real:document.querySelector('#kroom button[data-room=\"1\"]').getAttribute('aria-pressed')})")
        ok("перемикач «Разом»", st == {"solo": "0", "a": "true", "real": "true"}, st)
        ev("__v.muted=true;__out.length=0;if(__v.paused)void __v.play();0")
        time.sleep(1.0)
        ok("пуск із плеєра пішов у кімнату", ev("__out.indexOf('play')>=0"), ev("__out"))
        ev("__out.length=0;0")
        click(".kp-play")
        time.sleep(0.6)
        ok("пауза з панелі пішла в кімнату", ev("__out.filter(function(x){return x==='pause'}).length===1"), ev("__out"))
        ev("__out.length=0;0")
        mouse("mouseMoved", *center(".kp-tl")[:2])
        _x, y, left, w = center(".kp-tl")
        mouse("mousePressed", left + w * 0.7, y, button="left", clickCount=1)
        for k in (0.6, 0.5, 0.4, 0.3):
            mouse("mouseMoved", left + w * k, y, button="left", buttons=1)
        mouse("mouseReleased", left + w * 0.3, y, button="left", clickCount=1)
        time.sleep(1.2)
        ok("перетягування в «Разом» — один seek", ev("__out.filter(function(x){return x==='seek'}).length===1"), ev("__out"))
        close_menu()
        click(".kp-gear")
        ok("у «Разом»: «Швидкість (для всіх)»", ev("document.querySelector('[data-k=nav-speed] .kp-lb').textContent==='Швидкість (для всіх)'")
           and ev("document.querySelector('[data-k=follow]').textContent.indexOf('Діє в режимі')<0"))
        row_click("follow")
        st = ev("({s:localStorage.getItem('kino-follow-episodes'),p:document.getElementById('kfollow').getAttribute('aria-pressed'),"
                "m:document.querySelector('[data-k=follow]').getAttribute('aria-checked'),v:document.querySelector('[data-k=follow] .kp-val').textContent,"
                "out:__out.indexOf('follow_episodes')>=0})")
        ok("вимкнули «Переходити разом» (на місці)", st == {"s": "0", "p": "false", "m": "false", "v": "Вимкнено", "out": True}, st)
        key("Escape", "Escape", 27)
        ev("localStorage.setItem('kino-follow-episodes','1');document.activeElement.blur();0")
        time.sleep(0.5)
        ev("if(__v.paused)void __v.play();0")
        time.sleep(1.5)
        ev("__out.length=0;__fs.length=0;0")
        x, y = center("#kv")[:2]
        double(x, y, 0.3)
        ok("«Разом»: повільний подвійний клік не шле паузу/пуск", ev("__fs.length===1 && !__v.paused && __out.indexOf('pause')<0 && __out.indexOf('play')<0"),
           ev("[__fs,__v.paused,__out]"))
        leave_fs()
        # зміна з іншого боку (кнопка під плеєром / кімната) — панель показує те саме
        ev("document.querySelector('#kroom button[data-room=\"0\"]').click();0")
        time.sleep(0.4)
        ok("панель стежить за кнопками під плеєром", ev("document.querySelectorAll('.kp-mode button')[1].getAttribute('aria-pressed')==='true'"))

        # ── кнопка «Наступна серія» на титрах: і коли панель схована, і після зміни серії в плеєрі (на весь екран) ──
        def credits(n: int, tag: str) -> None:
            ev("__v.muted=true;__v.currentTime=20;void __v.play();0")
            time.sleep(1.0)
            ok(f"{tag}: посеред серії кнопки «наступна» нема", ev("!document.querySelector('#knext') || document.querySelector('#knext').hidden"))
            ev("__v.currentTime=215;0")
            mouse("mouseMoved", 5, 5)
            time.sleep(4.2)
            st = ev(BOXES)
            href = ev("var k=document.querySelector('#kp > #knext'); k ? k.getAttribute('href') : null")
            ok(f"{tag}: на титрах кнопка в #kp і видна при схованій панелі", st["bar"] is None and st["next"]
               and href == f"/kino/{iid}?n={n + 1}" and st["next"][3] <= st["kp"][3], [st["cls"], st["next"], href])
            mouse("mouseMoved", 700, 300)
            time.sleep(0.5)
            st = ev(BOXES)
            ok(f"{tag}: з панеллю кнопка над нею", st["bar"] and st["next"] and not hit(st["bar"], st["next"]), [st["bar"], st["next"]])

        size(1440, 900)
        ev("localStorage.setItem('kino-solo','1');0")
        open_ep(0)
        # headless не дає повного екрана — вдаємо, що #kp на весь екран: тоді серія міняється в тому самому плеєрі
        ev("window.__same=1;Object.defineProperty(document,'fullscreenElement',{configurable:true,get:function(){return document.getElementById('kp')}});0")
        credits(0, "серія 1")
        click("#knext")
        ok("натиснули — серія 2 у тому самому плеєрі", wait("location.search==='?n=1' && __v.readyState>=2 && window.__same===1"))
        time.sleep(0.8)
        ok("панель після зміни серії жива", ev("document.querySelectorAll('.kp-ui').length===1 && !__v.controls && "
           "document.querySelector('.kp-title').textContent.indexOf('S01E02')>=0"), ev("document.querySelector('.kp-title').textContent"))
        credits(1, "серія 2 (після зміни)")
        click("#knext")
        ok("натиснули — серія 3", wait("location.search==='?n=2' && __v.readyState>=2 && window.__same===1"))
        time.sleep(0.8)
        ev("__v.currentTime=215;0")
        time.sleep(1.0)
        ok("остання серія: кнопки «наступна» нема", ev("!document.querySelector('#knext')"))

        # ── ширини: заставка й «наступна серія» видні, не накривають панель, нема гортання вбік ──
        for w_, h_, touch in ((1440, 900, False), (768, 1024, True), (390, 844, True), (320, 700, True)):
            size(w_, h_, touch)
            for solo in ("1",):
                ev(f"localStorage.setItem('kino-solo','{solo}');localStorage.removeItem('kino-zoom');0")
                open_ep(0)
                for what, at, playing in (("skip", 20, True), ("skip", 20, False), ("next", 215, True), ("next", 215, False)):
                    ev(f"__v.muted=true;__v.currentTime={at};{'void __v.play()' if playing else '__v.pause()'};0")
                    time.sleep(1.2)
                    ev("(function(){var e=new PointerEvent('pointerdown',{bubbles:true,pointerType:'mouse'});document.querySelector('.kp-bar').dispatchEvent(e)})()")
                    time.sleep(0.5)
                    st = ev(BOXES)
                    btn = st[what]
                    clash = [k for k in ("bar", "pip", "mute", "back", "big", "fwd") if k != "mute" or w_ < 620 or playing
                             if hit(btn, st[k])]
                    if st["mute"] and st["bar"] and hit(st["mute"], st["bar"]):
                        clash = [k for k in clash if k != "mute"]
                    mids = [k for k in ("bar", "pip", "mute") if hit(st["big"], st[k]) or hit(st["back"], st[k]) or hit(st["fwd"], st[k])]
                    if w_ >= 620:
                        mids = [k for k in mids if k != "mute"]
                    inside = btn and btn[1] >= st["kp"][1] and btn[2] <= st["kp"][2] + 1 and btn[0] >= st["kp"][0] - 1
                    ok(f"{w_}px {what} {'грає' if playing else 'пауза'}", bool(inside) and st["bar"] and not clash and not mids
                       and st["over"] <= 0 and not st["outside"] and st["kp"][0] >= 0 and st["kp"][2] <= st["vw"],
                       {"clash": clash, "mid": mids, "kp": st["kp"], "over": st["over"], "outside": st["outside"], "btn": btn, "bar": st["bar"]})
                    if what == "skip":
                        shot(f"panel-{w_}-{'playing' if playing else 'paused'}")
                if touch:
                    ok(f"{w_}px: кнопки під палець", not st["small"], st["small"])
                    ok(f"{w_}px: без повзунка гучності", ev("getComputedStyle(document.querySelector('.kp-vol')).display==='none'"))
                ev("__v.currentTime=20;__v.pause();0")
                time.sleep(0.8)
                for opener, name in ((".kp-gear", "gear"), (".kp-cc", "cc")):
                    ev(f"document.querySelector('{opener}').click();0")
                    time.sleep(0.4)
                    st = ev(BOXES)
                    m, k = st["menu"], st["kp"]
                    ok(f"{w_}px меню {name} в межах плеєра, над смугою", m and m[0] >= k[0] and m[1] >= k[1] and m[2] <= k[2] + 1
                       and m[3] <= st["bar"][1] + 1 and st["over"] <= 0, [m, k, st["bar"]])
                    info = ev("(function(){var m=document.querySelector('.kp-menu'),r=[].map.call(m.querySelectorAll('.kp-item'),"
                              "function(x){return x.getBoundingClientRect().height});m.scrollTop=9999;var l=m.lastElementChild.getBoundingClientRect(),"
                              "b=m.getBoundingClientRect();var end=l.bottom<=b.bottom+1;m.scrollTop=0;return [Math.min.apply(null,r),end,"
                              "getComputedStyle(m).overflowY]})()")
                    ok(f"{w_}px меню {name}: гортається до кінця" + (", пункти ≥44" if touch else ""),
                       info[1] and info[2] == "auto" and (not touch or info[0] >= 43.5), info)
                    ok(f"{w_}px меню {name}: «Пропустити» сховане", st["skip"] is None)
                    shot(f"panel-{w_}-menu-{name}")
                    ok(f"{w_}px меню {name}: кнопку не накрито", ev(f"(function(){{var e=document.querySelector('{opener}'),r=e.getBoundingClientRect();"
                       "return e.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2))})()"))
                    click(opener)
                    ok(f"{w_}px меню {name}: та сама кнопка закрила", ev("document.querySelector('.kp-menu').hidden"))

        # дотик: перший лише показує панель
        size(390, 844, True)
        open_ep(0)
        ev("__v.muted=true;__v.currentTime=120;0")
        time.sleep(4)
        ok("телефон: панель сховалась", ev(BOXES)["bar"] is None)
        x, y = center("#kv")[:2]

        def tap() -> None:
            c.call("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y - 20}])
            c.call("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
            time.sleep(0.7)

        tap()
        ok("телефон: перший дотик показує панель і не ставить паузу", ev(BOXES)["bar"] is not None and not ev("__v.paused")
           and ev("document.querySelector('.kp-menu').hidden"))
        tap()
        ok("телефон: другий дотик ховає", ev(BOXES)["bar"] is None and not ev("__v.paused"))
        ok("без помилок JS", ev("__errs") == [], ev("__errs"))

        # ── панель не зібралась — звичайний плеєр із кнопками під ним, клік по відео нічого не робить сам ──
        size(1440, 900)
        broke = c.call("Page.addScriptToEvaluateOnNewDocument", source="window.ResizeObserver=function(){throw new Error('test')};")["identifier"]
        open_ep(0)
        st = ev("({ui:!!document.querySelector('.kp-ui'),cls:/k-ui/.test(document.getElementById('kp').className),controls:__v.controls,"
                "off:!!document.querySelector('.kp-off,.kp-dup,.kp-wide'),sel:!!document.getElementById('kaudio').getClientRects().length})")
        ok("збій панелі: лишаються звичайні кнопки", st == {"ui": False, "cls": False, "controls": True, "off": False, "sel": True}, st)
        ev("__v.removeAttribute('controls');__fs.length=0;__v.click();0")
        time.sleep(0.7)
        ok("збій панелі: наш обробник кліку мовчить", not ev("__v.paused") and ev("__fs.length") == 0)
        c.call("Page.removeScriptToEvaluateOnNewDocument", identifier=broke)

        # ── ТВ: як було ──
        size(960, 540)
        c.call("Network.setUserAgentOverride", userAgent="KinoTV/1 v15 TV")
        c.call("Page.navigate", url=base + f"/kino/{iid}?n=0")
        wait("document.readyState==='complete' && !!document.querySelector('#kv')")
        time.sleep(0.8)
        st = ev("({tv:document.documentElement.classList.contains('tv'),ui:!!document.querySelector('.kp-ui'),"
                "controls:document.getElementById('kv').controls,off:!!document.querySelector('.k-ctl.kp-off'),errs:__errs})")
        ok("ТВ: без панелі, рідні кнопки", st == {"tv": True, "ui": False, "controls": True, "off": False, "errs": []}, st)
    finally:
        stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("FAIL" if F else "OK", *F, sep="\n  ")
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
