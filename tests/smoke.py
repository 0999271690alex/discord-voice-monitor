"""Швидка перевірка сайту перед деплоєм — на КОПІЇ бази, справжню не чіпає.

Запуск з /opt/voice-monitor (від voicemon, зі змінними з .env):
    venv/bin/python tests/smoke.py
Відкриває головні сторінки від імені власника сервера і кілька дій (кнопка «Мій список»).
Код виходу 0 — все добре, 1 — щось зламалось (список помилок у виводі).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import traceback

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
os.chdir(BASE)

# Копія бази: sqlite backup коректний навіть тоді, коли бот саме пише.
TMP = tempfile.mkdtemp(prefix="vm-smoke-")
src = sqlite3.connect(os.path.join(BASE, "data", "voice.db"))
dst = sqlite3.connect(os.path.join(TMP, "t.db"))
src.backup(dst)
src.close()
dst.close()
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")

HOST = "https://" + (os.getenv("WEB_URL", "https://localhost").split("://")[-1].split("/")[0])
fails: list[str] = []
slow: list[str] = []


def main() -> None:
    import itsdangerous
    from starlette.testclient import TestClient

    import kinoweb as K
    import web as W

    K.via_tailnet = lambda r: True          # тест іде не через tailnet
    K.spawn = lambda coro: coro.close()     # жодних фонових задач (оновлення рекомендацій, качання)

    gid = W.guild_id()
    try:
        asyncio.run(W.dirs.refresh(gid))
    except Exception as e:  # без Discord API сторінки однаково мають відкриватись (як «нема доступу»)
        print("  ! Discord API недоступний:", e)
    db = sqlite3.connect(os.environ["DB_PATH"])
    left = db.execute("SELECT COUNT(*) FROM kino_wish WHERE state='open'").fetchone()[0]   # переносить kinofun при імпорті
    if left:
        fails.append(f"«Бажане» не перенеслось у «Мій список»: лишилось {left}")
    uid = W.dirs.owner or (db.execute("SELECT user_id FROM sessions GROUP BY user_id ORDER BY COUNT(*) DESC LIMIT 1").fetchone() or [0])[0]
    iid = (db.execute("SELECT id FROM kino_items WHERE state='ready' ORDER BY id DESC LIMIT 1").fetchone() or [None])[0]
    cookie = itsdangerous.TimestampSigner(W._secret_key()).sign(
        base64.b64encode(json.dumps({"uid": uid}).encode())).decode()

    cl = TestClient(W.app, base_url=HOST, raise_server_exceptions=False)
    cl.cookies.set("vm_session", cookie)

    def get(url: str, want=(200,)) -> str:
        t = time.time()
        try:
            r = cl.get(url, follow_redirects=False)
        except Exception as e:
            fails.append(f"GET {url}: {e!r}")
            return ""
        dt = time.time() - t
        if dt > 5:
            slow.append(f"{url} {dt:.1f} с")
        if r.status_code not in want:
            fails.append(f"GET {url}: {r.status_code}")
        elif "Traceback" in r.text:
            fails.append(f"GET {url}: Traceback у сторінці")
        print(f"  {r.status_code} {dt:5.2f}s {url}")
        return r.text

    pages = ["/healthz", "/", "/leaderboard", "/records", "/history", "/graph", "/music", "/games",
             "/birthdays", "/cs", "/pubg", "/tanks", "/moderation", f"/u/{uid}",
             "/kino", "/kino/recs", "/kino/later", "/kino/wish", "/kino/history", "/kino/manage",
             "/kino/space", "/kino/app", "/kino/api/whoami", "/kino/api/progress"]
    if iid:
        pages += [f"/kino/{iid}", f"/kino/api/play/{iid}"]
    for p in pages:
        text = get(p, want=(200, 303) if p in ("/kino/later", "/kino/recs", "/kino/wish") else (200,))   # старі адреси списків і «Що подивитись» → /kino/fav
        if p in ("/", "/kino") and "/logout" not in text:
            fails.append(f"GET {p}: сторінка не для залогіненого (нема «Вийти»)")

    # master.m3u8 без CODECS: інакше 10-бітний H.265 (аніме) браузер навіть не пробує грати
    if "CODECS" in K.RE_HLS_CODECS.sub("", '#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1920x1080,CODECS="hvc1.2.4.L120.B01,mp4a.40.2",AUDIO="a"'):
        fails.append("master.m3u8: CODECS не прибирається")

    # Дія з формою: додати й прибрати з «Мого списку» (на копії бази).
    if iid:
        page = get(f"/kino/{iid}")
        m = re.search(r'name="csrf" value="([^"]+)"', page)
        if not m:
            fails.append(f"/kino/{iid}: нема csrf у формі")
        else:
            form = {"csrf": m.group(1), "key": f"k{iid}", "back": f"/kino/{iid}", "item_id": str(iid)}
            states = []
            for _ in range(2):
                r = cl.post("/kino/later", data=form, headers={"origin": HOST}, follow_redirects=True)
                states.append("У моєму списку" in r.text)
                if r.status_code != 200:
                    fails.append(f"POST /kino/later: {r.status_code}")
            if states[0] == states[1]:
                fails.append(f"POST /kino/later не перемикає ({states})")
            print("  later toggle:", states)

    # Кінозал (kinonew): вигляд один — усі сторінки в новому каркасі з меню.
    old = get("/kino")
    m = re.search(r'name="csrf" value="([^"]+)"', old)
    if m:
        if "kn-rail" not in old:
            fails.append("GET /kino: нема меню (kn-rail)")
        new_pages = ["/kino", "/kino/catalog", "/kino/catalog?t=series&s=az", "/kino/catalog?t=movie", "/kino/catalog?t=anime", "/kino/genre/28?kind=anime", "/kino/seeds", "/kino/seeds?s=soon", "/kino/find", "/kino/find?q=дюна",
                     "/kino/api/find?q=дюна", "/kino/t/movie/693134", "/kino/history", "/kino/quality", "/kino/guide", "/kino/manage",
                     "/kino/fav", "/kino/fav?t=all", "/kino/fav?t=others", "/kino/rating", "/kino/rating?p=month", "/kino/rating?p=all", "/kino/history?who=all", "/kino/wish", "/kino/later"]
        if iid:
            new_pages.append(f"/kino/{iid}")
        for p in new_pages:
            text = get(p, want=(200, 303))
            if p.startswith("/kino/api/"):
                continue
            if text and "kn-rail" not in text and "Location" not in text:
                fails.append(f"GET {p}: нема меню нового вигляду")
            if "{{" in text or "None</" in text:
                fails.append(f"GET {p}: невідрендерений шматок")
        if iid:
            fp = get(f"/kino/{iid}")
            if "knstage" not in fp:
                fails.append(f"/kino/{iid}: нова сторінка фільму не відкрилась (нема банера)")
            if 'data-tab="log"' not in fp:
                fails.append(f"/kino/{iid}: нема вкладки «Журнал»")
            mn = re.search(r'id="kp"[^>]*data-n="(\d+)"', fp) or re.search(r'data-n="(\d+)"', fp)
            if mn:
                nn = int(mn.group(1))
                rid = K.primary_id(iid, nn)   # дві роздачі одного фільму мають спільний журнал — під меншим номером
                K.core.db.x("DELETE FROM kino_roomlog WHERE iid=? AND n=?", (rid, nn))   # справжні записи не заважають (база — копія)
                K.core.db.x("INSERT INTO kino_roomlog(iid, n, ts, uid, t, pos) VALUES(?,?,?,?,?,?)",
                          (rid, nn, int(time.time()) - 5 * 3600, uid, "seek", 4321))   # стара сесія, 5 год тому
                K.roomlog(rid, nn, uid, "pause", 754)
                if "1:12:01" in get(f"/kino/{iid}?n={nn}"):
                    fails.append(f"/kino/{iid}: у журналі видно стару сесію (має бути лише поточна)")
                if "12:34" not in get(f"/kino/{iid}?n={mn.group(1)}"):
                    fails.append(f"/kino/{iid}: запис журналу кімнати не видно у вкладці")
                # довгий перегляд без жодної дії: зайшов і запустив 2 год тому, вийшов зараз — це одна сесія
                K.core.db.x("DELETE FROM kino_roomlog WHERE iid=? AND n=?", (rid, nn))   # база — копія
                t0 = int(time.time())
                for ts, t, pos in ((t0 - 7200, "join", 0), (t0 - 7195, "play", 3723), (t0, "leave", 10925)):
                    K.core.db.x("INSERT INTO kino_roomlog(iid, n, ts, uid, t, pos) VALUES(?,?,?,?,?,?)",
                                (rid, nn, ts, uid, t, pos))
                lg = re.search(r'<ol class="kn-log">(.*?)</ol>', get(f"/kino/{iid}?n={nn}"), re.S)
                lg = lg.group(1) if lg else ""
                if "1:02:03" not in lg or "3:02:05" not in lg or "зайшов" not in lg:
                    fails.append(f"/kino/{iid}: журнал обрізав двогодинний перегляд без дій (має бути зайшов+пуск+вийшов)")
        sm = re.search(r'href="(/kino/seed/[0-9a-f]{40})"', get("/kino/seeds"))
        if sm:
            st = get(sm.group(1))
            if "knstage" not in st or "kn-tabs" not in st:
                fails.append(f"{sm.group(1)}: нова сторінка роздачі без банера чи вкладок")
        import kinonew                                   # скарга: без справжньої ЛС власнику
        sent = []

        async def fake_dm(text):
            sent.append(text)
            return True
        kinonew._dm_owner = fake_dm
        if iid:
            if 'data-kn="report"' not in get(f"/kino/{iid}"):
                fails.append(f"/kino/{iid}: нема «Повідомити про проблему» в ⋯")
            r = cl.post("/kino/api/report", json={"kind": "sound", "text": "тест", "path": f"/kino/{iid}", "title": "Т", "pos": 75},
                        headers={"origin": HOST})
            if r.status_code != 200 or not r.json().get("ok") or not sent or "1:15" not in sent[0]:
                fails.append(f"POST /kino/api/report: {r.status_code} {r.text[:120]} {sent[:1]}")
            print("  скарга:", (sent or ["—"])[0].replace(chr(10), " | ")[:140])
        fv = get("/kino/fav")
        m3 = re.search(r'name="csrf" value="([^"]+)"', fv)
        if "kn-favtabs" not in fv or not m3:
            fails.append("/kino/fav: нема вкладок Улюбленого")
        else:
            was = "Мій список бачать усі" in fv   # напис кнопки: «бачать усі» є і в поясненні під списком
            r = cl.post("/kino/ui", data={"csrf": m3.group(1), "v": "pub", "next": "/kino/fav"}, headers={"origin": HOST},
                        follow_redirects=True)
            if ("Мій список бачать усі" in r.text) == was:
                fails.append("«Мій список бачать усі» не перемикається")
        if 'id="kroll"' not in get("/kino/fav?t=all"):
            fails.append("/kino/fav?t=all: нема рулетки")
        rr = cl.get("/kino/torrents", follow_redirects=False)                        # стара адреса → «Роздачі»
        if rr.status_code != 303 or not rr.headers.get("location", "").startswith("/kino/rating"):
            fails.append(f"/kino/torrents: очікувався 303 на /kino/rating, а не {rr.status_code} {rr.headers.get('location', '')}")
        for old_url, tab in (("/kino/wish", "all"), ("/kino/recs", "recs")):        # старі адреси (їх шле бот) → вкладки «Улюбленого»
            rr = cl.get(old_url + "?won=1", follow_redirects=False)
            if rr.status_code != 303 or f"/kino/fav?t={tab}" not in rr.headers.get("location", ""):
                fails.append(f"{old_url}: очікувався 303 на /kino/fav?t={tab}, а не {rr.status_code} {rr.headers.get('location', '')}")
            if "kn-favtabs" not in get(f"/kino/fav?t={tab}"):
                fails.append(f"/kino/fav?t={tab}: нема вкладок Улюбленого в новому вигляді")
        m2 = re.search(r'name="csrf" value="([^"]+)"', get("/kino"))
        if m2:
            r = cl.post("/kino/ui", data={"csrf": m2.group(1), "v": "theme", "next": "/kino"}, headers={"origin": HOST},
                        follow_redirects=True)
            if "kn-light" not in r.text:
                fails.append("світла тема не вмикається")
        print("  новий вигляд: ок")


try:
    main()
except Exception:
    fails.append("падіння тесту:\n" + traceback.format_exc())
finally:
    shutil.rmtree(TMP, ignore_errors=True)

if slow:
    print("Повільно:", ", ".join(slow))
if fails:
    print("\n✗ ПОМИЛКИ:")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("\n✓ усе гаразд")
