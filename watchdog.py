"""Сторож: раз на хвилину перевіряє бота, сайт і музичного бота; що зависло — перезапускає, про все пише в ПП Discord.

Запускається systemd-таймером від root (deploy/voicemon-watchdog.timer). Лише стандартна бібліотека —
щоб сторож працював, навіть якщо зламалося віртуальне оточення бота.

Що вважається проблемою:
- сервіс не active (systemd уже здався після серії падінь) → reset-failed + restart;
- бот статистики чи музичний бот запущений, але понад HANG_MIN хв не на зв'язку з Discord
  (meta gateway_alive / /opt/music-bot/data/alive) → restart;
- сайт не відповідає на /healthz локально двічі поспіль → restart voicemon-web;
- сайт працює локально, але не відкривається ззовні (Tailscale Funnel) → restart tailscaled;
- на диску менше ніж DISK_MIN_PCT % вільного місця → лише сповіщення;
- кінозал (CT 102: воркер, qBittorrent, Jackett) не відповідає KINO_FAILS хв → лише сповіщення
  (лікує його свій сторож у контейнері, kino_watchdog.py).
Перезапусків одного сервісу — не більше MAX_RESTARTS за годину, далі тільки сповіщення «не можу підняти».
Сповіщення: особисте повідомлення від бота (через REST з його токеном, тож працює й коли сам бот лежить)
власнику сервера або WATCHDOG_USER з .env. Пише, коли щось зламалось, і коли знову все гаразд.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.getenv("WATCHDOG_STATE", "/var/lib/voicemon-watchdog/state.json")
DB = os.path.join(BASE, "data", "voice.db")
HANG_MIN = int(os.getenv("WATCHDOG_HANG_MIN", "6"))
MAX_RESTARTS = 3
DISK_MIN_PCT = 10
API = "https://discord.com/api/v10"
UA = "voice-monitor-watchdog/1.0"


def env() -> dict:
    out = {}
    try:
        for line in open(os.path.join(BASE, ".env"), encoding="utf-8"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                out[k.strip()] = v.strip().strip("\"'")
    except OSError:
        pass
    return out


ENV = env()
PUBLIC = ENV.get("WEB_URL", "").rstrip("/")
SERVICES = {"voicemon": "бот статистики", "voicemon-web": "сайт", "musicbot": "музичний бот"}


def sh(*cmd: str) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    return p.returncode, (p.stdout + p.stderr).strip()


def http_ok(url: str, timeout: int = 10) -> bool:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def http_alive(url: str, headers: dict | None = None, timeout: int = 15) -> bool:
    """Будь-яка HTTP-відповідь (навіть 401/403) — сервіс живий."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})}),
                                    timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


# Кінозал у контейнері kino (CT 102): там свій сторож (kino_watchdog.py) перезапускає впале,
# а звідси лише бачимо ззовні й пишемо в ПП, якщо довго не відповідає.
KINO = {"worker": ("кіно-воркер", ENV.get("KINO_WORKER_URL", "").rstrip("/") + "/health",
                   {"Authorization": f"Bearer {ENV.get('KINO_WORKER_TOKEN', '')}"}),
        "qbit": ("qBittorrent", ENV.get("QBIT_URL", "").rstrip("/") + "/api/v2/app/version", {}),
        "jackett": ("Jackett (пошук на Толоці)", ENV.get("JACKETT_URL", "").rstrip("/") + "/UI/Login", {})}
KINO_FAILS = 4               # хвилин поспіль: сторож у контейнері мав би вже підняти


def discord(method: str, path: str, body: dict | None = None):
    tok = ENV.get("DISCORD_TOKEN")
    if not tok:
        return None
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Authorization": f"Bot {tok}", "User-Agent": UA,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"null")


def meta(key: str) -> str | None:
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        c.close()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def music_alive() -> str | None:
    """Пульс музичного бота (/opt/music-bot пише data/alive щохвилини, поки на зв'язку з Discord)."""
    try:
        return open(os.getenv("MUSIC_ALIVE", "/opt/music-bot/data/alive")).read().strip() or None
    except OSError:
        return None


def owner_id(st: dict) -> str | None:
    if ENV.get("WATCHDOG_USER"):
        return ENV["WATCHDOG_USER"]
    if st.get("owner"):
        return st["owner"]
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        gid = c.execute("SELECT guild_id FROM settings LIMIT 1").fetchone()[0]
        c.close()
        st["owner"] = str(discord("GET", f"/guilds/{gid}")["owner_id"])
        return st["owner"]
    except Exception:  # noqa: BLE001 — немає бази / мережі: спробуємо наступного разу
        return None


def notify(st: dict, text: str) -> None:
    uid = owner_id(st)
    try:
        if uid:
            if not st.get("dm"):
                st["dm"] = discord("POST", "/users/@me/channels", {"recipient_id": uid})["id"]
            discord("POST", f"/channels/{st['dm']}/messages", {"content": text[:1900]})
            return
    except Exception as e:  # noqa: BLE001
        st.pop("dm", None)
        print("notify failed:", e)
    print("ALERT:", text)


def restart(st: dict, unit: str, why: str, kill: bool = False) -> str:
    """Перезапустити з обмеженням частоти → текст для сповіщення."""
    now = time.time()
    hist = [t for t in st.setdefault("restarts", {}).get(unit, []) if now - t < 3600]
    if len(hist) >= MAX_RESTARTS:
        st["restarts"][unit] = hist
        return f"🆘 **{SERVICES.get(unit, unit)}**: {why}. Уже {len(hist)} перезапуски за годину — не допомагає, глянь сам."
    if kill:  # завислий процес може не реагувати на SIGTERM — не чекаємо 90 с
        sh("systemctl", "kill", "--signal=SIGKILL", unit)
    sh("systemctl", "reset-failed", unit)
    code, out = sh("systemctl", "restart", unit)
    st["restarts"][unit] = hist + [now]
    if code:
        return f"🆘 **{SERVICES.get(unit, unit)}**: {why}. Перезапуск не вдався: `{out[-300:]}`"
    return f"🔧 **{SERVICES.get(unit, unit)}**: {why}. Перезапустив."


def check(st: dict) -> dict[str, str]:
    """→ {ключ проблеми: опис}; заодно лікує, що можна."""
    problems: dict[str, str] = {}
    for unit, name in SERVICES.items():
        code, state = sh("systemctl", "is-active", unit)
        if state not in ("active", "activating", "reloading"):
            problems[unit] = restart(st, unit, f"не працює ({state})")

    for unit, alive in (("voicemon", meta("gateway_alive")), ("musicbot", music_alive())):
        if unit in problems:
            continue
        # Скільки процес уже живе: у LXC і /proc/uptime, і ps etimes брешуть (годинник хоста),
        # тож запам'ятовуємо PID і коли вперше його побачили.
        _, pid = sh("systemctl", "show", unit, "-p", "MainPID", "--value")
        seen = st.setdefault("pids", {})
        if seen.get(unit, [None])[0] != pid:
            seen[unit] = [pid, time.time()]
        up_for = time.time() - seen[unit][1]
        if up_for > HANG_MIN * 60 and (not alive or time.time() - int(alive) > HANG_MIN * 60):
            mins = int((time.time() - int(alive)) // 60) if alive else None
            problems[f"{unit}-hang"] = restart(
                st, unit, f"запущений, але {f'{mins} хв' if mins else 'давно'} без зв'язку з Discord (завис)", kill=True)

    if "voicemon-web" not in problems:
        if http_ok("http://127.0.0.1:8080/healthz"):
            st["web_fail"] = 0
            if PUBLIC and not http_ok(PUBLIC + "/healthz", 20):
                st["pub_fail"] = st.get("pub_fail", 0) + 1
                if st["pub_fail"] >= 3:
                    problems["funnel"] = restart(st, "tailscaled", "сайт працює, але ззовні не відкривається (Tailscale Funnel)")
                    st["pub_fail"] = 0
                else:
                    problems["funnel"] = st.get("open", {}).get("funnel", "")
            else:
                st["pub_fail"] = 0
        else:
            st["web_fail"] = st.get("web_fail", 0) + 1
            if st["web_fail"] >= 2:
                problems["web-hang"] = restart(st, "voicemon-web", "не відповідає")
                st["web_fail"] = 0
            else:
                problems["web-hang"] = st.get("open", {}).get("web-hang", "")

    kf = st.setdefault("kino_fail", {})
    for key, (name, url, headers) in KINO.items():
        if url.startswith("/"):                      # не налаштовано в .env
            continue
        if http_alive(url, headers):
            kf[key] = 0
            continue
        kf[key] = kf.get(key, 0) + 1
        if kf[key] >= KINO_FAILS:
            problems[f"kino-{key}"] = (f"🎬 Кінозал: **{name}** не відповідає вже {kf[key]} хв. Сторож у контейнері kino "
                                       "мав би його підняти — якщо не минеться, глянь контейнер 102.")

    du = shutil.disk_usage("/")
    free = du.free * 100 / du.total
    if free < DISK_MIN_PCT:
        problems["disk"] = f"💾 На диску контейнера лишилось **{free:.0f}%** ({du.free // 2**20} МБ)."
    return problems


def main() -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    try:
        st = json.load(open(STATE))
    except (OSError, ValueError):
        st = {}
    was = st.get("open", {})
    now = check(st)
    for key, text in now.items():
        if key not in was and text:                       # нова біда
            notify(st, f"🐕 Сторож: {text}")
        elif key in was and text and text != was[key] and text.startswith("🆘"):
            notify(st, f"🐕 Сторож: {text}")              # ескалація до «не можу підняти»
    fixed = [k for k in was if k not in now]
    if fixed:
        notify(st, "🐕 Сторож: ✅ знову все працює (" + ", ".join(
            SERVICES.get(k, {"voicemon-hang": "бот статистики", "musicbot-hang": "музичний бот", "web-hang": "сайт", "funnel": "доступ ззовні",
                             "disk": "місце на диску", "kino-worker": "кіно-воркер", "kino-qbit": "qBittorrent",
                             "kino-jackett": "Jackett"}.get(k, k)) for k in fixed) + ").")
    st["open"] = {k: (v or was.get(k, "")) for k, v in now.items()}
    st["last_run"] = int(time.time())
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), ensure_ascii=False)
    os.replace(tmp, STATE)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["test"]:  # перевірити сповіщення
        s = {}
        notify(s, "🐕 Сторож на зв'язку: так виглядатимуть сповіщення, коли щось впаде.")
    else:
        main()
