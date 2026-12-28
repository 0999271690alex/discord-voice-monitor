"""Гучність і «без звуку» — одні на всі плеєри: фільм/серія (#kv, стандартні кнопки браузера) і роздача (#kswv, свої).
Справжній headless Chrome, сайт на тимчасовій базі, HLS із ffmpeg. Перевіряє: перезавантаження, наступна серія, обидва
напрямки між плеєрами, кнопка 🔇 роздачі; сам плеєр при відкритті й відтворенні в localStorage нічого не пише.
Запуск: python tests/volume_player.py"""
from __future__ import annotations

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
WRITES = r"""window.__errs=[];window.addEventListener('error',function(e){__errs.push(String(e.message))});
window.__w=[];(function(){var o=Storage.prototype.setItem;Storage.prototype.setItem=function(k,x){
if(k==='kino-vol'||k==='kino-muted')__w.push(k+'='+x);return o.call(this,k,x)}})();
try{if(localStorage.getItem('test-coarse')){var mm=window.matchMedia.bind(window);      /* «телефон»: сенсорний екран */
window.matchMedia=function(q){return q==='(pointer: coarse)'?{matches:true}:mm(q)}}}catch(e){}"""
STATE = """({vol:Math.round(__v.volume*100)/100,muted:__v.muted,w:__w.slice(),errs:__errs.slice()})"""


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="vm-vol-")
    import kinoweb as K
    K.LIB = os.path.join(tmp, "lib")
    R, ids, _cookie, base, stop = D.start(1280, 800, None)
    F: list[str] = []
    try:
        iid = ids["Королівство"]
        files = []
        for n in (0, 1):
            P.make_hls2(os.path.join(K.LIB, f"k{iid}", str(n)))
            files.append({"n": n, "src": f"E{n}.mkv", "duration": S.DUR, "height": 180, "width": 320, "subs": [],
                          "audio": [{"i": j, "label": lb, "lang": lg} for j, (lb, lg) in enumerate(P.AUD[n])]})
        D.GL["core"].db.x("UPDATE kino_items SET kind='series', meta=? WHERE id=?", (json.dumps({"files": files}), iid))
        R.set_cookie(D.OWNER)
        ev = R.c.ev
        R.c.call("Page.addScriptToEvaluateOnNewDocument", source=WRITES)
        ep, seed = [f"/kino/{iid}?n={n}" for n in (0, 1)], f"/kino/seed/{D.SEED_H[0]}"

        def go(path: str, sel: str, play: bool = False) -> None:
            R.c.call("Page.navigate", url=base + path)
            for _ in range(60):
                time.sleep(0.25)
                try:
                    if ev(f"document.readyState==='complete' && !!(window.__v=document.querySelector('{sel}'))"):
                        break
                except RuntimeError:
                    pass
            if play:
                R.c.call("Runtime.evaluate", expression="void __v.play().catch(function(){});0", userGesture=True)   # зі звуком — лише «від кліку»
                for _ in range(40):
                    time.sleep(0.25)
                    if ev("__v.currentTime>1"):
                        break
                else:
                    F.append(f"{path}: відео не пішло")
            time.sleep(0.4)

        def check(tag: str, vol: float, muted: bool, writes: list[str]) -> None:
            st = ev(STATE)
            print(tag, st, flush=True)
            if st != {"vol": vol, "muted": muted, "w": writes, "errs": []}:
                F.append(f"{tag}: {st}, треба vol={vol} muted={muted} записи={writes}")

        def act(js: str) -> None:
            ev(js + ";0")
            time.sleep(0.4)

        go("/kino", "body")
        ev("localStorage.clear();localStorage.setItem('kino-solo','1');0")
        go(ep[0], "#kv", play=True)
        check("перший раз", 1, False, [])
        act("__v.volume=0.3")                            # так само міняють гучність стандартні кнопки <video>
        check("людина: 30%", 0.3, False, ["kino-vol=0.3"])
        go(ep[0], "#kv", play=True)
        check("перезавантаження", 0.3, False, [])
        go(ep[1], "#kv", play=True)
        check("наступна серія", 0.3, False, [])
        go(seed, "#kswv")
        check("роздача бере ту саму", 0.3, False, [])
        act("document.getElementById('kswmute').click()")
        check("роздача: без звуку", 0.3, True, ["kino-muted=1"])
        go(ep[0], "#kv", play=True)
        check("серія без звуку", 0.3, True, [])
        act("__v.muted=false")
        check("серія: звук назад", 0.3, False, ["kino-muted=0"])
        go(seed, "#kswv")
        check("роздача зі звуком", 0.3, False, [])
        act("(function(){var r=document.getElementById('kswvol');r.value='70';r.dispatchEvent(new Event('input'))})()")
        check("роздача: повзунок 70%", 0.7, False, ["kino-vol=0.7"])
        go(ep[1], "#kv")
        check("серія після роздачі", 0.7, False, [])
        ev("localStorage.setItem('kino-vol','abc');0")
        go(ep[1], "#kv")
        check("зіпсоване значення", 1, False, [])
        ev("localStorage.setItem('kino-vol','0');localStorage.setItem('kino-muted','0');0")
        go(ep[1], "#kv")
        check("нуль із повзунка — «без звуку», а не тиша назавжди", 1, True, ["kino-vol=1", "kino-muted=1"])
        act("__v.muted=false")                           # кнопка звуку плеєра
        go(ep[0], "#kv")
        check("звук увімкнули — зі звуком", 1, False, [])
        ev("localStorage.setItem('kino-vol','0.2');localStorage.setItem('test-coarse','1');0")
        go(ep[1], "#kv")
        check("телефон: гучність фільму не занижуємо", 1, False, [])
        go(seed, "#kswv")
        check("телефон: роздача зі своїм повзунком — як збережено", 0.2, False, [])
    finally:
        stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("FAIL" if F else "OK", *F, sep="\n  ")
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
