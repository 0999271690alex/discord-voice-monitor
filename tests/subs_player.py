"""Плеєр кінозалу: вибір субтитрів між серіями. Справжній headless Chrome, HLS із ffmpeg (потрібен ffmpeg), сайт на
тимчасовій базі. У серіях різний набір і порядок доріжок (як у k8), тож вибір має триматися назви, а не номера.
Перевіряє: старий запис номером (kino-s3) переводиться в назву; та сама назва вмикається в іншій серії під іншим номером
(і справді показує свої репліки); вибір через меню «CC» самого Chrome теж запам'ятовується; запасний вибір за назвою
без «| студія» не перезаписує збережене. Те саме для озвучки (kino-a2-): старий номер → назва, інший порядок у серії.
Запуск: python tests/subs_player.py"""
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


AUD = [
    [("Українська · MVO | Студія А", "ukr"), ("English", "eng")],
    [("English", "eng"), ("Українська · MVO | Студія А", "ukr")],
]
ASTATE = r"""(function(){var a=document.getElementById('kaudio');if(!a)return null;
return {label:a.options[a.selectedIndex].textContent,saved:localStorage.getItem('kino-a2-'+document.getElementById('kp').dataset.iid)}})()"""


def make_hls2(root: str) -> None:
    """HLS із двома окремими звуковими доріжками (як у справжніх файлах): тоді hls.js дає AUDIO_TRACKS_UPDATED."""
    os.makedirs(root, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"testsrc=size=320x180:rate=15:duration={S.DUR}",
                    "-f", "lavfi", "-i", f"sine=frequency=300:duration={S.DUR}", "-f", "lavfi", "-i", f"sine=frequency=600:duration={S.DUR}",
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-g", "30", "-keyint_min", "30",
                    "-sc_threshold", "0", "-preset", "veryfast", "-c:a", "aac", "-f", "hls", "-hls_time", "2",
                    "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init_%v.mp4",
                    "-hls_segment_filename", "s_%v_%d.m4s", "-master_pl_name", "master.m3u8",
                    "-var_stream_map", "v:0,agroup:aud a:0,agroup:aud,default:yes,language:ukr,name:a0 a:1,agroup:aud,language:eng,name:a1",
                    "p_%v.m3u8"], check=True, cwd=root)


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
            make_hls2(d)
            meta = []
            for j, (label, lang, word) in enumerate(subs):
                vtt(os.path.join(d, f"sub{j}.vtt"), word, n)
                meta.append({"file": f"sub{j}.vtt", "lang": lang, "label": label})
            files.append({"n": n, "src": f"E{n}.mkv", "duration": S.DUR, "height": 180, "width": 320, "subs": meta,
                          "audio": [{"i": j, "label": lb, "lang": lg} for j, (lb, lg) in enumerate(AUD[n])]})
        D.GL["core"].db.x("UPDATE kino_items SET kind='series', meta=? WHERE id=?", (json.dumps({"files": files}), iid))
        R.set_cookie(D.OWNER)
        c = R.c
        ev = c.ev
        c.call("Page.addScriptToEvaluateOnNewDocument", source=ERRS)
        c.call("Page.navigate", url=base + "/kino")
        time.sleep(0.5)
        ev(f"localStorage.setItem('kino-solo','1');localStorage.removeItem('kino-s4-{iid}');localStorage.setItem('kino-s3-{iid}','1');localStorage.removeItem('kino-a2-{iid}');localStorage.setItem('kino-a-{iid}','0')")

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
        # 6) озвучка: старий номер 0 → «Українська · MVO | Студія А» (в серії 0 це №0), у серії 1 вона під №1
        a0 = ev(ASTATE)
        print("a e0 migrate", a0, flush=True)
        if a0["label"] != AUD[0][0][0] or a0["saved"] != AUD[0][0][0]:
            F.append(f"a e0: {a0}")
        open_ep(1)
        a1 = ev(ASTATE)
        print("a e1 by name", a1, flush=True)
        if a1["label"] != AUD[0][0][0] or a1["saved"] != AUD[0][0][0]:
            F.append(f"a e1: за назвою треба «{AUD[0][0][0]}», а {a1}")
        # вибір користувача англійської зберігається назвою й тримається в серії з іншим порядком
        ev("(function(){var a=document.getElementById('kaudio');a.value='0';a.dispatchEvent(new Event('change'))})()")
        open_ep(0)
        a2 = ev(ASTATE)
        print("a e0 english", a2, flush=True)
        if a2["label"] != "English" or a2["saved"] != "English":
            F.append(f"a e0: після вибору English {a2}")
    finally:
        stop()
        shutil.rmtree(tmp, ignore_errors=True)
    print("FAIL" if F else "OK", *F, sep="\n  ")
    return 1 if F else 0


if __name__ == "__main__":
    sys.exit(main())
