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
  (лікує його свій сторож у контейнері, kino_watchdog.py);
- не вдалася автовикладка (лежить blocked-sha, а на сервері цього коміту нема) або служба автовикладки
  падає понад AR_FAIL_MIN хв; чекання глядачів і CI — не помилка → лише сповіщення;
- не вдалося добове оновлення yt-dlp → лише сповіщення;
- кіно застрягло: прогрес довго не росте (пороги STUCK_*; пауза й черга не рахуються) → лише сповіщення.
Перезапусків одного сервісу — не більше MAX_RESTARTS за годину, далі тільки сповіщення «не можу підняти».
Сповіщення: особисте повідомлення від бота (через REST з його токеном, тож працює й коли сам бот лежить)
власнику сервера або WATCHDOG_USER з .env. Пише, коли щось зламалось, і коли знову все гаразд.
Що не відправилось, лишається в черзі (state.json) і надсилається наступними запусками.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.request

# Сторож — root, тому запускається з root-копії /usr/local/libexec/voicemon/ (не з /opt, куди може писати бот).
# Тека бота — лише дані: звідти нічого не імпортуємо й не виконуємо.
BASE = os.getenv("VOICEMON_DIR", "/opt/voice-monitor")
STATE = os.getenv("WATCHDOG_STATE", "/var/lib/voicemon-watchdog/state.json")
DB = os.path.join(BASE, "data", "voice.db")
HANG_MIN = int(os.getenv("WATCHDOG_HANG_MIN", "6"))
MAX_RESTARTS = 3
DISK_MIN_PCT = 10
AR_BLOCKED = os.getenv("AUTORELEASE_BLOCKED", "/var/lib/voicemon-auto-release/blocked-sha")   # пише auto-release.sh
AR_FAIL_MIN = 30             # хв: служба падає поспіль (GitHub недоступний тощо) — коротші збої мовчки
STUCK_DOWNLOAD = 6 * 3600    # с без приросту хоча б на 0,1% під час завантаження
STUCK_BEHIND = 24 * 3600     # те саме, але інші завантаження рухаються (може стояти в черзі qBittorrent)
STUCK_PROCESS = 4 * 3600     # с без приросту й нового етапу під час підготовки
STUCK_QUEUED = 6 * 3600      # с у черзі на підготовку, коли жодна інша підготовка не рухається
STUCK_CHOOSING = 2 * 3600    # meta/choosing: бот сам прибирає за 75 хв — якщо лежить довше, його цикл кіно став
MOVING = 3600                # «інші рухаються»: приріст був за останню годину
GAP = 900                    # сторож не працював довше — відлік застрягання починаємо заново
OUTBOX_MAX = 20              # скільки недоставлених сповіщень памʼятаємо (найстаріші випадають)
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


def sh(*cmd: str, timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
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
        with open(os.getenv("MUSIC_ALIVE", "/opt/music-bot/data/alive")) as f:
            return f.read(32).strip() or None
    except (OSError, ValueError):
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
    """Поставити сповіщення в чергу (зберігається в стані). Надсилає flush()."""
    box = st.setdefault("outbox", [])
    box.append([int(time.time()), text])
    del box[:-OUTBOX_MAX]


def flush(st: dict) -> None:
    """Надіслати чергу по порядку. Що не дійшло, лишається до наступного запуску; доставлене не повторюється."""
    box = st.get("outbox", [])
    while box:
        ts, text = box[0]
        if time.time() - ts > 300:      # дійшло із запізненням — щоб було видно, коли це сталося
            text = f"{text[:1800]}\n-# Це з <t:{ts}:f>: раніше надіслати не вдалося."
        if not send(st, text):
            return
        box.pop(0)


def send(st: dict, text: str) -> bool:
    """→ True, якщо це повідомлення більше не треба надсилати."""
    uid = owner_id(st)
    try:
        if uid:
            if not st.get("dm"):
                st["dm"] = discord("POST", "/users/@me/channels", {"recipient_id": uid})["id"]
            discord("POST", f"/channels/{st['dm']}/messages",
                    {"content": text[:1900], "allowed_mentions": {"parse": []}})   # назви фільмів — чужий текст
            return True
    except Exception as e:  # noqa: BLE001
        st.pop("dm", None)
        print("notify failed:", e)
        if isinstance(e, urllib.error.HTTPError) and e.code == 400:   # саме цей текст Discord не прийме ніколи
            print("ALERT (dropped):", text)
            return True
    print("ALERT:", text)
    return False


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


def unit_state(unit: str) -> dict:
    _, out = sh("systemctl", "show", unit, "-p", "ActiveState", "-p", "Result", "-p", "ExecMainExitTimestamp", timeout=10)
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def autorelease_problem(st: dict) -> str | None:
    """Невдалу викладку auto-release.sh позначає файлом blocked-sha й далі цей коміт пропускає, тож наступний запуск
    служби «успішний» — дивимось на файл, а не на службу. Очікування CI чи глядачів файлу не створює."""
    try:
        with open(AR_BLOCKED, encoding="utf-8") as f:
            sha = f.read().strip()
    except OSError:
        sha = ""
    u = unit_state("voicemon-auto-release.service")
    if u.get("ActiveState") == "failed":
        st.setdefault("ar_fail_since", time.time())
    elif u.get("ActiveState") == "inactive" and u.get("Result") == "success":
        st.pop("ar_fail_since", None)
    if re.fullmatch(r"[0-9a-f]{40}", sha):
        # ship.sh міг викласти цей (або новіший) коміт вручну — файл тоді лишається, але біди вже нема
        code, _ = sh("runuser", "-u", "voicemon", "--", "git", "-C", BASE, "merge-base", "--is-ancestor", sha, "HEAD",
                     timeout=10)
        if code != 0:
            return (f"🆘 Нове оновлення ({sha[:7]}) **не встановилось**, працює стара версія. Само воно більше не спробує. "
                    "Напиши Claude: «не вдалася автовикладка». "
                    "Для нього: `journalctl -u voicemon-auto-release -n 80`")
    if time.time() - st.get("ar_fail_since", time.time()) >= AR_FAIL_MIN * 60:
        return (f"🆘 Оновлення вже понад {AR_FAIL_MIN} хв **не встановлюються**. Усе, що вже стоїть, працює. "
                "Напиши Claude: «падає автовикладка». "
                "Для нього: `journalctl -u voicemon-auto-release -n 80`")
    return None


def ytdlp_problem(st: dict) -> str | None:
    u = unit_state("yt-dlp-update.service")
    if u.get("ActiveState") == "failed":
        st["ytdlp_bad"] = True
    elif u.get("ActiveState") == "inactive" and u.get("Result") == "success" and u.get("ExecMainExitTimestamp"):
        st["ytdlp_bad"] = False                       # лише справжній успішний запуск, не перезавантаження сервера
    if st.get("ytdlp_bad"):
        return ("🎵 Не вдалося оновити **yt-dlp**, яким музичний бот бере YouTube. Поки музика грає, нічого не роби. "
                "Перестане — напиши Claude: «не оновився yt-dlp». Для нього: `journalctl -u yt-dlp-update -n 30`")
    return None


def kino_rows() -> list[dict] | None:
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        try:
            c.row_factory = sqlite3.Row
            return [dict(r) for r in c.execute(
                "SELECT id, title, state, pct, speed, stage, ts FROM kino_items "
                "WHERE state IN ('meta','choosing','downloading','processing')")]
        finally:
            c.close()
    except sqlite3.Error:
        return None


def stuck_kino(st: dict, rows: list[dict], now: float) -> dict[str, tuple[str, str]]:
    """→ {ключ: (назва, текст)}. «Рух» — новий максимум прогресу (+0,1%) або новий етап підготовки на тому ж відсотку,
    тож воркер, що по колу падає й починає спочатку, теж вважається застряглим."""
    old = st.get("kino_items", {})
    if now - st.get("kino_seen", 0) > GAP:
        old = {}
    st["kino_seen"] = now
    track = {}
    for r in rows:
        if r["state"] not in ("downloading", "processing"):
            continue
        k, pct, stage = str(r["id"]), float(r["pct"] or 0), r["stage"] or ""
        e = old.get(k)
        if not e or e["state"] != r["state"] or (r["state"] == "downloading" and r["speed"] == -1):
            # новий запис, інший крок або свідома пауза (speed=-1, див. kino_loop у bot.py)
            e = {"state": r["state"], "best": pct, "stages": [stage], "since": now, "moved": 0}
        elif pct > e["best"] + 0.001:
            e.update(best=pct, stages=[stage], since=now, moved=now)
        elif r["state"] == "processing" and stage not in e["stages"]:
            e["stages"].append(stage)
            e.update(since=now, moved=now)
        track[k] = e
    st["kino_items"] = track

    def others_move(k: str, state: str) -> bool:
        return any(o != k and e["state"] == state and now - e["moved"] < MOVING for o, e in track.items())

    out = {}
    for r in rows:
        k = str(r["id"])
        title = " ".join(str(r["title"] or f"запис {k}").split())[:120]
        if r["state"] in ("meta", "choosing"):
            if now - (r["ts"] or now) >= STUCK_CHOOSING:
                head = f"🎬 «{title}» понад {STUCK_CHOOSING // 3600} год "
                out[f"stuck:{k}"] = (title, head + (
                    "чекає на вибір серій і сам не прибрався. Схоже, бот завис на кіно. Напиши Claude: «бот не обробляє кіно»."
                    if r["state"] == "choosing" else
                    "не може отримати список файлів. Видали його в кінозалі → Керування й додай іншу роздачу."))
            continue
        e = track[k]
        if r["state"] == "downloading":
            limit = STUCK_BEHIND if not r["speed"] and others_move(k, "downloading") else STUCK_DOWNLOAD
            what = f"не качається (стоїть на {int(e['best'] * 100)}%). Можливо, ніхто не роздає"
            todo = "видали й додай іншу роздачу"
        elif r["stage"] == "queued":
            if others_move(k, "processing"):            # чесно чекає черги на перекодування
                e["since"] = now
            limit, what = STUCK_QUEUED, "чекає черги на підготовку, а черга не рухається"
            todo = "видали й додай ще раз. Не допоможе — напиши Claude"
        else:
            limit, what = STUCK_PROCESS, f"не готується далі (стоїть на {int(e['best'] * 100)}%)"
            todo = "видали й додай ще раз. Не допоможе — напиши Claude"
        if now - e["since"] >= limit:
            out[f"stuck:{k}"] = (title, f"🎬 «{title}» уже {limit // 3600} год {what}. У кінозалі → Керування {todo}.")
    return out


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
        # Пише непривілейований бот: не число — як «нема пульсу», і вміст (раптом це symlink) не потрапляє в журнал.
        alive = alive if alive and alive.isascii() and alive.isdigit() else None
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

    for key, fn in (("autorelease", autorelease_problem), ("ytdlp", ytdlp_problem)):
        try:
            text = fn(st)
        except Exception as e:  # noqa: BLE001 — додаткова перевірка не має валити сторожа
            print(key, "check failed:", e)
            text = st.get("open", {}).get(key)
        if text:
            problems[key] = text

    labels = st.setdefault("labels", {})
    rows = kino_rows()
    # бази не видно або qBittorrent/воркер лежать (про це вже є тривога) — не рахуємо й не «виправляємо» старе
    if rows is None or any(problems.get(f"kino-{k}") or kf.get(k) for k in ("qbit", "worker")):
        # «заморожуємо» відлік на час сліпоти, а не скидаємо: інакше один таймаут давав хибне «більше не висить»
        if st.get("kino_seen"):
            now_ = time.time()
            for e in st.get("kino_items", {}).values():
                e["since"] += now_ - st["kino_seen"]
                if e["moved"]:
                    e["moved"] += now_ - st["kino_seen"]
            st["kino_seen"] = now_
        problems.update({k: v for k, v in st.get("open", {}).items() if k.startswith("stuck:")})
    else:
        try:
            for key, (title, text) in stuck_kino(st, rows, time.time()).items():
                labels[key] = title
                problems[key] = text
        except Exception as e:  # noqa: BLE001 — додаткова перевірка не має валити сторожа
            print("stuck check failed:", e)
            problems.update({k: v for k, v in st.get("open", {}).items() if k.startswith("stuck:")})

    du = shutil.disk_usage("/")
    free = du.free * 100 / du.total
    if free < DISK_MIN_PCT:
        problems["disk"] = f"💾 На диску контейнера лишилось **{free:.0f}%** ({du.free // 2**20} МБ)."
    return problems


def main() -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    was = st.get("open", {})
    now = check(st)
    for key, text in now.items():
        if text and not was.get(key):                     # нова біда ("" у was — ще лише перша невдала перевірка)
            notify(st, f"🐕 Сторож: {text}")
        elif text and text != was[key] and text.startswith("🆘"):
            notify(st, f"🐕 Сторож: {text}")              # ескалація до «не можу підняти»
    fixed = [k for k in was if k not in now and was[k]]   # про що не писали, те й не «виправилось»
    labels = st.get("labels", {})
    films = [f"«{labels.get(k, 'кіно')}»" for k in fixed if k.startswith("stuck:")]
    if films:
        notify(st, "🐕 Сторож: ✅ більше не висить у завантаженні чи підготовці: " + ", ".join(films)
               + ". Чим скінчилось — дивись у кінозалі → Керування.")
    fixed = [k for k in fixed if not k.startswith("stuck:")]
    if fixed:
        notify(st, "🐕 Сторож: ✅ знову все працює (" + ", ".join(
            SERVICES.get(k, {"voicemon-hang": "бот статистики", "musicbot-hang": "музичний бот", "web-hang": "сайт", "funnel": "доступ ззовні",
                             "disk": "місце на диску", "kino-worker": "кіно-воркер", "kino-qbit": "qBittorrent",
                             "kino-jackett": "Jackett", "autorelease": "автовикладка",
                             "ytdlp": "оновлення yt-dlp"}.get(k, k)) for k in fixed) + ").")
    flush(st)                                             # нові сповіщення й ті, що не дійшли раніше
    st["labels"] = {k: v for k, v in labels.items() if k in now}
    st["open"] = {k: (v or was.get(k, "")) for k, v in now.items()}
    st["last_run"] = int(time.time())
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["test"]:  # перевірити сповіщення
        s = {}
        notify(s, "🐕 Сторож на зв'язку: так виглядатимуть сповіщення, коли щось впаде.")
        flush(s)
    else:
        main()
