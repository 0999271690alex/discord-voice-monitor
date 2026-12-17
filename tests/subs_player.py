"""Плеєр кінозалу: вибір субтитрів між серіями. Справжній headless Chrome, HLS із ffmpeg (потрібен ffmpeg), сайт на
тимчасовій базі. У серіях різний набір і порядок доріжок (як у k8), тож вибір має триматися назви, а не номера.
Перевіряє: старий запис номером (kino-s3) переводиться в назву; та сама назва вмикається в іншій серії під іншим номером
(і справді показує свої репліки); вибір через меню «CC» самого Chrome теж запам'ятовується; запасний вибір за назвою
без «| студія» не перезаписує збережене.
Запуск: python tests/subs_player.py"""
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

D.STUB = ""
D.TV_UA = D.DESK_UA

ERRS = r"""window.__errs=[];window.addEventListener('error',function(e){__errs.push(String(e.message))});"""
STATE = r"""(function(){var v=document.querySelector('#kp video'),s=document.getElementById('ksubs');if(!v||!s)return null;
var on=[];for(var k=0;k<v.textTracks.length;k++){var t=v.textTracks[k];if(t.mode==='showing')on.push([k,t.label,t.activeCues&&t.activeCues.length?t.activeCues[0].text:''])}
return {sel:s.value,label:s.options[s.selectedIndex].textContent,on:on,saved:localStorage.getItem('kino-s4-'+document.getElementById('kp').dataset.iid),errs:window.__errs||[]}})()"""

EPS = [
    [("Українська · Forced", "ukr", "НАПИС"), ("Українська · Full", "ukr", "ПОВНІ"), ("English · Full", "eng", "ENG")],
    [("Українська · Full", "ukr", "ПОВНІ"), ("English · Forced", "eng", "SIGN"), ("Українська · Forced", "ukr", "НАПИС"),
     ("English · Full", "eng", "ENG")],
]


def vtt(path: str, word: str, n: int) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write("WEBVTT\n\n")
        for i in range(0, int(S.DUR), 2):
            f.write(f"00:{i // 60:02d}:{i % 60:02d}.000 --> 00:{(i + 2) // 60:02d}:{(i + 2) % 60:02d}.000\n{word} e{n} {i}\n\n")


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="vm-subs-")
    import kinoweb as K
    K.LIB = os.path.join(tmp, "lib")
    R, ids, _cookie, base, stop = D.start(1280, 800, None)
    F: list[str] = []
    try:
        iid = ids["Королівство"]
        files = []
        for n, subs in enumerate(EPS):
            d = os.path.join(K.LIB, f"k{iid}", str(n))
            S.make_hls(d)
            meta = []
            for j, (label, lang, word) in enumerate(subs):
                vtt(os.path.join(d, f"sub{j}.vtt"), word, n)
                meta.append({"file": f"sub{j}.vtt", "lang": lang, "label": label})
            files.append({"n": n, "src": f"E{n}.mkv", "duration": S.DUR, "height": 180, "width": 320, "subs": meta})
        D.GL["core"].db.x("UPDATE kino_items SET kind='series', meta=? WHERE id=?", (json.dumps({"files": files}), iid))
        R.set_cookie(D.OWNER)
        c = R.c
        ev = c.ev
        c.call("Page.addScriptToEvaluateOnNewDocument", source=ERRS)
        c.call("Page.navigate", url=base + "/kino")
        time.sleep(0.5)
        ev(f"localStorage.setItem('kino-solo','1');localStorage.removeItem('kino-s4-{iid}');localStorage.setItem('kino-s3-{iid}','1')")

        def open_ep(n: int) -> dict:
            c.call("Page.navigate", url=base + f"/kino/{iid}?n={n}")
            for _ in range(60):
                time.sleep(0.25)
                try:
                    if ev("!!document.querySelector('#kp video')"):
                        break
                except RuntimeError:
                    pass
            ev("window.__v=document.querySelector('#kp video');__v.muted=true;void __v.play().catch(function(){});0")
            for _ in range(40):
                time.sleep(0.25)
                if ev("__v.readyState>=3 && __v.currentTime>1"):
                    break
            time.sleep(0.5)
            return ev(STATE)

        def expect(tag: str, st: dict, label: str, word: str | None, saved: str) -> None:
            print(tag, st, flush=True)
            if st["errs"]:
                F.append(f"{tag}: JS errors {st['errs']}")
            if st["label"] != label:
                F.append(f"{tag}: у списку «{st['label']}», а треба «{label}»")
            shown = [x for x in st["on"] if x[1] == label]
            if len(st["on"]) != (1 if word else 0) or (word and (not shown or not shown[0][2].startswith(word))):
                F.append(f"{tag}: показуються {st['on']}, треба «{label}» з «{word}»")
            if st["saved"] != saved:
                F.append(f"{tag}: збережено {st['saved']!r}, треба {saved!r}")

        # 1) серія 0: старий номер 1 → «Українська · Full», переводиться в назву
        expect("e0 migrate", open_ep(0), "Українська · Full", "ПОВНІ e0", "Українська · Full")
        # 2) серія 1: та сама назва під іншим номером (раніше номер 1 вмикав «English · Forced»)
        expect("e1 by name", open_ep(1), "Українська · Full", "ПОВНІ e1", "Українська · Full")
        # 3) вибір через меню «CC» Chrome (на весь екран наш список не видно): міняємо режими доріжок напряму
        ev("(function(){var t=__v.textTracks;for(var k=0;k<t.length;k++)t[k].mode=t[k].label==='English · Full'?'showing':'disabled'})()")
        time.sleep(0.6)
        expect("e1 native CC", ev(STATE), "English · Full", "ENG e1", "English · Full")
        expect("e0 after CC", open_ep(0), "English · Full", "ENG e0", "English · Full")
        # 4) «Без субтитрів» через меню Chrome теж запам'ятовується
        ev("(function(){var t=__v.textTracks;for(var k=0;k<t.length;k++)t[k].mode='disabled'})()")
        time.sleep(0.6)
        expect("e0 CC off", ev(STATE), "Без субтитрів", None, "")
        expect("e1 off", open_ep(1), "Без субтитрів", None, "")
        # 5) назви з «| студія» нема в цій серії → та сама без студії, а збережене не перезаписується
        ev(f"localStorage.setItem('kino-s4-{iid}','Українська · Forced | Студія')")
        expect("e0 fallback", open_ep(0), "Українська · Forced", "НАПИС e0", "Українська · Forced | Студія")
    finally:
        stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("FAIL" if F else "OK", *F, sep="\n  ")
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
