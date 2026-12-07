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
    uid = W.dirs.owner or (db.execute("SELECT uid FROM sessions GROUP BY uid ORDER BY COUNT(*) DESC LIMIT 1").fetchone() or [0])[0]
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
             "/kino/space", "/kino/torrents", "/kino/app", "/kino/api/whoami", "/kino/api/progress"]
    if iid:
        pages += [f"/kino/{iid}", f"/kino/api/play/{iid}"]
    for p in pages:
        text = get(p)
        if p in ("/", "/kino") and "/logout" not in text:
            fails.append(f"GET {p}: сторінка не для залогіненого (нема «Вийти»)")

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
