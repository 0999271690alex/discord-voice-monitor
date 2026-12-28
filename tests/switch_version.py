"""Плеєр кінозалу: перемикач якості (версії одного фільму). Справжній headless Chrome, HLS із ffmpeg (потрібен ffmpeg),
сайт на тимчасовій базі, дві версії фільму з однаковою тривалістю (різна картинка: 320x180 і 640x360).
Перевіряє: кнопка лише при ≥2 версіях (і не ламається при versions=[], 403, помилці мережі); перемикання зберігає місце
та «грає/пауза»; у кімнаті «Разом» перемикання не шле seek/pause/play і не стрибає в другого учасника; прогрес пишеться
під правильним iid; вибір запам'ятовується; невдале перемикання повертає попередню версію; клавіатура.
Запуск: python tests/switch_version.py [--shots DIR]"""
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
import seek_player as S  # noqa: E402  (Twin, HOOK; main() не запускається)

D.STUB = ""
D.TV_UA = D.DESK_UA
DUR = 150
SHOTS = sys.argv[sys.argv.index("--shots") + 1] if "--shots" in sys.argv else None

PRE = r"""
(function () {
  window.__errs = []; window.__pos = [];
  window.addEventListener('error', function (e) { window.__errs.push(String(e.message) + ' @' + String(e.filename).split('/').pop() + ':' + e.lineno); });
  window.addEventListener('unhandledrejection', function (e) { window.__errs.push('rej: ' + String(e.reason)); });
  var _f = window.fetch;
  window.fetch = function (u, o) {
    var s = String(u);
    if (s.indexOf('/api/versions/') >= 0) {
      var m = null; try { m = localStorage.getItem('t-vermode'); } catch (e) {}
      if (m === 'net') return Promise.reject(new TypeError('offline'));
      if (m === '403') return Promise.resolve(new Response('{"error":"forbidden"}', { status: 403 }));
      if (m === '500') return Promise.resolve(new Response('oops', { status: 500 }));
      if (m === 'empty') return Promise.resolve(new Response('{"versions":[]}', { status: 200 }));
    }
    if (s.indexOf('/api/pos') >= 0 && o && o.body) { try { window.__pos.push(JSON.parse(o.body)); } catch (e) {} }
    return _f.apply(this, arguments);
  };
  var _b = navigator.sendBeacon && navigator.sendBeacon.bind(navigator);
  if (_b) navigator.sendBeacon = function (u, b) {
    if (String(u).indexOf('/api/pos') >= 0 && b && b.text) b.text().then(function (t) { try { window.__pos.push(JSON.parse(t)); } catch (e) {} });
    return _b(u, b);
  };
})();
"""


def make_hls(root: str, size: str, freq: int) -> None:
    os.makedirs(root, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=15:duration={DUR}",
                    "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={DUR}", "-c:v", "libx264", "-g", "30", "-keyint_min", "30",
                    "-sc_threshold", "0", "-preset", "veryfast", "-c:a", "aac", "-f", "hls", "-hls_time", "2",
                    "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
                    "-hls_segment_filename", "s%d.m4s", "master.m3u8"], check=True, cwd=root)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="vm-ver-")
    import kinoweb as K
    import web as W
    K.LIB = os.path.join(tmp, "lib")
    R, ids, cookie, base, stop = D.start(1280, 720, SHOTS)
    F: list[str] = []
    ev = R.c.ev

    def check(ok: bool, text: str) -> None:
        print(("OK  " if ok else "✗   ") + text, flush=True)
        if not ok:
            F.append(text)

    try:
        core = D.GL["core"]
        db = core.db
        W.dirs.role_names[776] = W.KINOLOH_ROLE
        W.dirs.members[D.OLYA]["roles"] = [776]
        # дві версії «Королівства»: той самий tmdb_id і тривалість; і одна версія в «Інтерстеллара» (кнопки бути не має)
        A = ids["Королівство"]
        meta = lambda w, h: json.dumps({"files": [{"n": 0, "src": "Film.mkv", "duration": DUR, "height": h, "width": w}]})  # noqa: E731
        db.x("UPDATE kino_items SET tmdb_id=777, size=?, release=?, meta=? WHERE id=?",
             (12 << 30, "Kingdom.2015.1080p.WEB-DL", meta(1920, 1080), A))
        B = db.x("INSERT INTO kino_items(guild_id, title, year, kind, tmdb_id, state, meta, ts, ready_ts, size, release, added_by) "
                 "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (5000, "Королівство", 2015, "movie", 777, "ready", meta(3840, 2160), int(time.time()) - 9000, int(time.time()) - 9000,
                  40 << 30, "Kingdom.2015.2160p.UHD", D.OWNER))
        db.x("DELETE FROM kino_watch WHERE item_id IN (?,?)", (A, B))      # у сіді «Королівство» вже додивлено (прогрес не опускається)
        SINGLE = ids["Інтерстеллар"]
        db.x("UPDATE kino_items SET meta=? WHERE id=?", (meta(1920, 1080), SINGLE))
        make_hls(os.path.join(K.LIB, f"k{A}", "0"), "320x180", 300)
        make_hls(os.path.join(K.LIB, f"k{B}", "0"), "640x360", 500)
        make_hls(os.path.join(K.LIB, f"k{SINGLE}", "0"), "320x180", 400)
        print(f"версії: A={A} (320x180, 1080p), B={B} (640x360, 4K), одиночний фільм={SINGLE}", flush=True)
        R.set_cookie(D.OWNER)
        R.c.call("Page.addScriptToEvaluateOnNewDocument", source=PRE)

        def js_ok(expr: str):
            try:
                return ev(expr)
            except RuntimeError:
                return None

        def open_film(iid: int, solo: bool = True, mode: str = "", prefs: dict | None = None, hook: bool = True) -> bool:
            R.c.call("Page.navigate", url=base + "/kino")
            time.sleep(0.5)
            ev(f"localStorage.clear(); localStorage.setItem('kino-solo', '{1 if solo else 0}');"
               + (f"localStorage.setItem('t-vermode', '{mode}');" if mode else "")
               + "".join(f"localStorage.setItem('{k}', '{v}');" for k, v in (prefs or {}).items()))
            R.c.call("Page.navigate", url=base + f"/kino/{iid}")
            for _ in range(60):
                time.sleep(0.25)
                if js_ok("!!document.querySelector('#kp video')"):
                    break
            ev("(function(){var b=document.getElementById('knplay'); if(b) b.click();})()")
            time.sleep(1.0)
            if hook:
                ev(S.HOOK)
            return bool(js_ok("!!document.getElementById('kp')"))

        def start_play(playing: bool, to: float = 0.0) -> bool:
            ev("__v.muted = true")
            if to:
                ev(f"__v.currentTime = {to}")
            if playing:
                ev("void __v.play().catch(function(){}); 0")
            for _ in range(60):
                time.sleep(0.25)
                if ev("__v.readyState >= 3") and (not playing or ev("__v.currentTime") > to + 1.5):
                    break
            if not playing:
                ev("__v.pause()")
            time.sleep(0.8)
            return ev("__v.readyState") >= 2

        def vers_ui() -> dict:
            return ev("(function(){var b=document.getElementById('kverbtn'),m=document.getElementById('kvermenu');"
                      "return {btn:!!b, vis:!!(b&&b.getClientRects().length), txt:b?b.textContent.trim():'', menuHidden:m?m.hidden:null,"
                      " items:m?Array.prototype.map.call(m.querySelectorAll('.k-veritem'),function(x){return [+x.dataset.iid,x.textContent,x.getAttribute('aria-checked')]}):[]}})()")

        def pick(iid: int) -> None:
            ev("document.getElementById('kverbtn').click()")
            time.sleep(0.2)
            ev(f"document.querySelector('.k-veritem[data-iid=\"{iid}\"]').click()")

        def wait_switched(target: int, timeout: float = 30) -> float:
            t0 = time.time()
            while time.time() - t0 < timeout:
                if js_ok(f"+document.getElementById('kp').dataset.iid === {target} && document.getElementById('kv').readyState >= 2 && !document.getElementById('kv').seeking"):
                    return time.time() - t0
                time.sleep(0.1)
            return -1.0

        # 1. одна версія → кнопки нема; помилки ендпоінта → кнопки нема, плеєр працює
        for label, iid, mode in (("одна версія", SINGLE, ""), ("versions=[]", A, "empty"), ("403", A, "403"), ("500", A, "500"),
                                 ("мережа впала", A, "net")):
            open_film(iid, True, mode)
            ok = start_play(True)
            time.sleep(1.5)
            u = vers_ui()
            check(not u["btn"], f"{label}: кнопки «Якість» нема")
            check(ok and ev("__v.currentTime") > 1.0 and not ev("__v.paused"), f"{label}: плеєр грає як раніше (t={ev('__v.currentTime'):.1f})")
            check(not ev("__errs").__len__(), f"{label}: помилок у консолі нема {ev('JSON.stringify(__errs)')}")

        # 2. дві версії: кнопка, меню, мітка
        open_film(A, True)
        start_play(False, 5)
        time.sleep(1.0)
        # Своя панель плеєра: кнопка під плеєром схована (дубль), «Якість» — у шестерні. Спершу перемикання звідти,
        # далі кнопку під плеєром показуємо назад (так вона виглядає, коли панелі нема) і перевіряємо, як і раніше.
        check(not vers_ui()["vis"], "панель є: окрема кнопка «Якість» під плеєром схована")

        def gear_pick(iid: int) -> list:
            ev("if(!document.querySelector('.kp-menu').hidden)document.querySelector('.kp-gear').click();"
               "document.querySelector('.kp-gear').click();document.querySelector('.kp-item[data-k=nav-qual]').click()")
            time.sleep(0.3)
            items = ev("Array.prototype.map.call(document.querySelectorAll('.kp-item[data-k^=q]'),"
                       "function(x){return [+x.getAttribute('data-k').slice(1),x.getAttribute('aria-checked')]})")
            ev(f"(function(){{var b=document.querySelector('.kp-item[data-k=q{iid}]');if(b)b.click()}})()")
            return items

        items = gear_pick(B)
        check(items == [[A, "true"], [B, "false"]], f"у шестерні дві якості, поточна позначена: {items}")
        check(wait_switched(B) >= 0 and ev("__v.videoWidth") == 640, "із шестерні перемкнулось на 4K")
        time.sleep(1.5)
        items = gear_pick(A)
        check(items == [[A, "false"], [B, "true"]] and wait_switched(A) >= 0, f"із шестерні назад на 1080p: {items}")
        time.sleep(1.5)
        ev("document.querySelector('.k-ctl').classList.remove('kp-off'); localStorage.removeItem('kino-ver-%d')" % A)
        u = vers_ui()
        check(u["btn"] and u["vis"], f"≥2 версій: кнопка видна: {u['txt']!r}")
        check(len(u["items"]) == 2 and [x[0] for x in u["items"]] == [A, B], f"у меню дві версії: {u['items']}")
        check("1080p" in u["txt"], f"на кнопці поточна якість: {u['txt']!r}")
        check(u["items"][0][2] == "true" and u["items"][1][2] == "false", "поточна версія позначена aria-checked")
        check(u["menuHidden"] is True, "меню закрите, поки не натиснули")
        w0 = ev("document.documentElement.scrollWidth - innerWidth")
        check(w0 <= 0, f"горизонтального скролу нема ({w0})")
        # клавіатура: Enter відкриває, ↓ рухає, Esc закриває й повертає фокус
        ev("document.getElementById('kverbtn').focus()")
        R.press("Enter")
        check(ev("!document.getElementById('kvermenu').hidden && document.activeElement.classList.contains('k-veritem')"), "Enter відкриває меню, фокус на пункті")
        t_before = ev("__v.currentTime")
        R.press("ArrowDown")
        check(ev("document.activeElement.dataset.iid") == str(B), "↓ переводить фокус на наступний пункт")
        check(abs(ev("__v.currentTime") - t_before) < 0.3, "↓/← у меню не перемотують відео")
        R.press("Escape")
        check(ev("document.getElementById('kvermenu').hidden && document.activeElement.id === 'kverbtn'"), "Esc закриває меню, фокус на кнопці")
        check(ev("__v.paused"), "Esc/↓ не запустили відео (пауза лишилась)")
        # вибір клавіатурою (Enter на пункті)
        R.press("Enter")
        R.press("ArrowDown")
        R.press("Enter")
        t = wait_switched(B)
        check(t >= 0, f"перемикання з клавіатури на 4K відбулося за {t:.1f} с")
        time.sleep(1.5)
        pos = ev("__v.currentTime")
        check(abs(pos - 5) < 1.5 and ev("__v.paused"), f"на паузі: місце збережене ({pos:.1f} ≈ 5), пауза збережена")
        check(ev("__v.videoWidth") == 640, f"справді інше відео (videoWidth={ev('__v.videoWidth')})")
        check("4K" in vers_ui()["txt"], f"кнопка показує 4K: {vers_ui()['txt']!r}")
        check(ev("localStorage.getItem('kino-ver-%d')" % A) == str(B), "вибір запам'ятовано (kino-ver-<primary>)")

        # 3. запам'ятований вибір застосовується при відкритті (сторінка відкривається з iid=A)
        ev("localStorage.setItem('kino-solo','1')")
        R.c.call("Page.navigate", url=base + f"/kino/{A}")
        for _ in range(60):
            time.sleep(0.25)
            if js_ok("!!document.querySelector('#kp video')"):
                break
        ev("(function(){var b=document.getElementById('knplay'); if(b) b.click();})()")
        ev(S.HOOK)
        t = wait_switched(B, 20)
        check(t >= 0 and "4K" in vers_ui()["txt"], f"при відкритті застосовано запам'ятовану якість (за {t:.1f} с), iid={ev('document.getElementById(\"kp\").dataset.iid')}")
        check(ev("__v.videoWidth") == 640, "грає версія B")
        # зіпсований/чужий запис у сховищі ігнорується
        open_film(A, True, prefs={"kino-ver-%d" % A: "99999"})
        time.sleep(2.5)
        check(ev("document.getElementById('kp').dataset.iid") == str(A), "запис про неіснуючу версію ігнорується")

        # 4. соло: перемикання зберігає місце й грає/пауза; прогрес під правильним iid
        for playing in (True, False):
            name = "грає" if playing else "пауза"
            open_film(A, True)
            start_play(playing, 40)
            p0 = ev("__v.currentTime")
            t_click = time.time()
            pick(B)
            took = wait_switched(B)
            time.sleep(1.5)
            p1, paused = ev("__v.currentTime"), ev("__v.paused")
            lo, hi = p0 - 1.5, p0 + (time.time() - t_click) + 1.5
            check(took >= 0, f"соло {name}: перемкнулось за {took:.1f} с")
            check((lo <= p1 <= hi) if playing else abs(p1 - p0) < 1.5, f"соло {name}: місце {p0:.1f} → {p1:.1f}")
            check(paused != playing, f"соло {name}: стан збережено (paused={paused})")
            if playing:
                time.sleep(2)
                check(ev("__v.currentTime") > p1 + 1.2, "соло грає: відео йде далі")
            check(ev("__v.videoWidth") == 640, "соло: джерело замінено")
            ev("__pos.length = 0; window.dispatchEvent(new Event('pagehide'))")
            time.sleep(1.0)
            pos_bodies = ev("JSON.stringify(__pos)")
            check(pos_bodies != "[]" and all(b["iid"] == B for b in json.loads(pos_bodies)), f"соло {name}: /kino/api/pos шле iid={B}: {pos_bodies[:120]}")
            rows = db.q("SELECT item_id, pos FROM kino_watch WHERE uid=? AND item_id IN (?,?)", (D.OWNER, A, B))
            check(len(rows) == 1 and rows[0]["item_id"] == min(A, B) and abs(rows[0]["pos"] - p1) < 6,
                  f"соло {name}: прогрес у БД один, під primary={min(A, B)}: {[dict(r) for r in rows]} (місце {p1:.1f})")
            # назад на A
            pick(A)
            took = wait_switched(A)
            check(took >= 0 and ev("__v.videoWidth") == 320, f"соло {name}: і назад на 1080p")
            check(not ev("__errs").__len__(), f"соло {name}: помилок у консолі нема {ev('JSON.stringify(__errs)')}")

        # 5. «Разом» з другим клієнтом (інший акаунт, у кімнаті через версію B — кімната одна)
        def room_case(playing: bool, latency_ms: int = 0) -> None:
            name = f"Разом, {'грає' if playing else 'пауза'}" + (f", мережа +{latency_ms} мс" if latency_ms else "")
            open_film(A, False)
            start_play(playing, 40)
            tv = S.Twin(base, B, D.COOKIE(D.OLYA))
            tv.say(t="hello", pos=ev("__v.currentTime"), playing=playing)
            time.sleep(1.5)
            ev("__out.length = 0; __ev.length = 0")
            n0 = len(tv.got)
            p0 = ev("__v.currentTime")
            if latency_ms:
                R.c.call("Network.emulateNetworkConditions", offline=False, latency=latency_ms, downloadThroughput=-1, uploadThroughput=-1)
            t_click = time.time()
            pick(B)
            took = wait_switched(B, 40)
            if latency_ms:
                R.c.call("Network.emulateNetworkConditions", offline=False, latency=0, downloadThroughput=-1, uploadThroughput=-1)
            time.sleep(8 if playing else 3)
            sent = ev("JSON.stringify(__out)")
            kinds = [m for m in json.loads(sent) if m in ("seek", "pause", "play")]
            check(took >= 0, f"{name}: перемкнулось за {took:.1f} с")
            check(not kinds, f"{name}: у кімнату не пішло seek/pause/play (надіслано {sent})")
            new_states = [m for m in tv.got[n0:] if m.get("t") == "state" and m.get("why") in ("seek", "pause", "play")]
            check(not new_states, f"{name}: другий учасник не бачить перемотки/паузи: {[(m['why'], m.get('pos')) for m in new_states]}")
            rp = tv.room_pos()
            p1 = ev("__v.currentTime")
            # вдруге «очікувана» позиція кімнати: на паузі стоїть, під час гри йде вперед
            if playing:
                elapsed = time.time() - t_click
                check(abs(p1 - (p0 + elapsed)) < (6 if latency_ms else 3.5), f"{name}: позиція {p1:.1f} йде за кімнатою (очікував ≈ {p0 + elapsed:.1f}, кімната {rp})")
            else:
                check(abs(p1 - p0) < 1.5 and ev("__v.paused"), f"{name}: на паузі, місце {p0:.1f} → {p1:.1f}")
            sets = ev("JSON.stringify(__ev.filter(function(e){return e[1]==='SET' && /kino\\.js/.test(e[3]||'');}))")
            check(sets in ("[]",) or len(json.loads(sets)) <= 1, f"{name}: плеєр сам не стрибав по колу: {sets[:160]}")
            check(ev("document.getElementById('kp').dataset.iid") == str(B), f"{name}: data-iid оновлено")
            tv.s.close()

        room_case(True)
        room_case(False)
        room_case(True, 1200)

        # 6. невдале перемикання: файли версії B зникли → повертаємось на A, не чорний екран
        open_film(A, True)
        start_play(True, 30)
        bdir = os.path.join(K.LIB, f"k{B}", "0")
        os.rename(bdir, bdir + "_x")
        try:
            p0 = ev("__v.currentTime")
            t_click = time.time()
            pick(B)
            deadline = time.time() + 40
            toast_seen = False
            while time.time() < deadline:
                if js_ok("/Не вдалося перемкнути/.test(document.getElementById('ktoast').textContent)"):
                    toast_seen = True
                    break
                time.sleep(0.2)
            check(toast_seen, "невдача: показано повідомлення «Не вдалося перемкнути…»")
            time.sleep(4)
            p1 = ev("__v.currentTime")
            check(ev("document.getElementById('kp').dataset.iid") == str(A), "невдача: data-iid лишився попередній")
            check(ev("__v.videoWidth") == 320 and ev("__v.readyState") >= 3, "невдача: повернулись на попередню версію (картинка є)")
            check(not ev("__v.paused") and abs(p1 - (p0 + (time.time() - t_click))) < 40 and p1 > p0 - 2, f"невдача: грає далі (місце {p0:.1f} → {p1:.1f})")
            check(ev("localStorage.getItem('kino-ver-%d')" % A) in (None, ""), "невдача: вибір не запам'ятовано")
        finally:
            os.rename(bdir + "_x", bdir)

        # 7. скріншоти з відкритим меню: 390, 1440, ТВ 1920x1080 (з класом tv і без)
        if SHOTS:
            def shot_menu(w: int, h: int, name: str, mobile: bool = False, tv: bool = False) -> None:
                R.c.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=mobile)
                open_film(A, True)
                time.sleep(1.5)
                if tv:
                    ev("document.documentElement.classList.add('tv')")
                vis = js_ok("!!(document.getElementById('kverbtn') && document.getElementById('kverbtn').getClientRects().length)")
                if vis:
                    ev("document.getElementById('kverbtn').scrollIntoView({block:'center'}); document.getElementById('kverbtn').click()")
                    time.sleep(0.6)
                    r = ev("(function(){var m=document.getElementById('kvermenu').getBoundingClientRect();return [m.left,m.right,innerWidth,m.height,"
                           "document.documentElement.scrollWidth,getComputedStyle(document.querySelector('.k-veritem')).minHeight,"
                           "document.getElementById('kverbtn').getBoundingClientRect().height]})()")
                    print(f"   {name}: меню l={r[0]:.0f} r={r[1]:.0f} iw={r[2]} h={r[3]:.0f}, scrollWidth={r[4]}, min-h пункту={r[5]}, висота кнопки={r[6]:.0f}")
                    check(r[0] >= 0 and r[1] <= r[2] and r[4] <= r[2], f"{name}: меню в межах екрана, без горизонтального скролу")
                else:
                    print(f"   {name}: кнопка прихована (html.tv ховає .k-ctl)")
                R.shot(name)
            shot_menu(390, 844, "ver-390", mobile=True)
            shot_menu(1440, 900, "ver-1440")
            shot_menu(1920, 1080, "ver-tv-1920-browser")
            shot_menu(1920, 1080, "ver-tv-1920-html-tv", tv=True)
            R.c.call("Emulation.clearDeviceMetricsOverride")
    finally:
        stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("\n" + ("✓ усе гаразд" if not F else f"✗ помилок: {len(F)}"))
    for f in F:
        print("  -", f)
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
