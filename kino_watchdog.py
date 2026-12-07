"""Сторож кінозалу: живе в контейнері kino (CT 102), раз на хвилину перевіряє кіно-воркер, qBittorrent і Jackett.

Що впало — піднімає; що запущене, але не відповідає двічі поспіль (зависло) — вбиває й перезапускає.
Не більше MAX_RESTARTS перезапусків одного сервісу за годину, далі лише пише в журнал.
Сповіщення в Discord шле сторож на сервері статистики (watchdog.py): він бачить кінозал ззовні.

Лише стандартна бібліотека. Запускається systemd-таймером від root (kino-watchdog.timer):
    /usr/bin/python3 /opt/kino/kino_watchdog.py
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request

STATE = "/var/lib/kino-watchdog/state.json"
MAX_RESTARTS = 3
FAILS = 2                    # стільки хвилин поспіль без відповіді — вважаємо зависанням


def worker_token() -> str:
    try:
        for line in open("/etc/kino-worker.env", encoding="utf-8"):
            if line.startswith("KINO_WORKER_TOKEN="):
                return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    return ""


# сервіс → (адреса для перевірки, заголовки). Будь-яка HTTP-відповідь (навіть 401/403) = живий.
CHECKS = {
    "kino-worker": ("http://127.0.0.1:8090/health", {"Authorization": f"Bearer {worker_token()}"}),
    "qbittorrent": ("http://127.0.0.1:8080/api/v2/app/version", {}),
    "jackett": ("http://127.0.0.1:9117/UI/Login", {}),
}


def sh(*cmd: str) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    return p.returncode, (p.stdout + p.stderr).strip()


def answers(url: str, headers: dict) -> bool:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15):
            return True
    except urllib.error.HTTPError:
        return True                       # відповів — значить живий (просто хоче логін)
    except (urllib.error.URLError, OSError, ValueError):
        return False


def restart(st: dict, unit: str, why: str, kill: bool) -> None:
    now = time.time()
    hist = [t for t in st.setdefault("restarts", {}).get(unit, []) if now - t < 3600]
    if len(hist) >= MAX_RESTARTS:
        st["restarts"][unit] = hist
        print(f"{unit}: {why}; уже {len(hist)} перезапуски за годину — більше не чіпаю")
        return
    if kill:
        sh("systemctl", "kill", "--signal=SIGKILL", unit)
    sh("systemctl", "reset-failed", unit)
    code, out = sh("systemctl", "restart", unit)
    st["restarts"][unit] = hist + [now]
    print(f"{unit}: {why}; перезапуск {'не вдався: ' + out[-200:] if code else 'ок'}")


def main() -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    try:
        st = json.load(open(STATE))
    except (OSError, ValueError):
        st = {}
    fails = st.setdefault("fails", {})
    for unit, (url, headers) in CHECKS.items():
        _, state = sh("systemctl", "is-active", unit)
        if state not in ("active", "activating", "reloading"):
            fails[unit] = 0
            restart(st, unit, f"не працює ({state})", kill=False)
            continue
        # щойно запущений сервіс (Jackett стартує ~30 с) не смикаємо. У LXC /proc/uptime бреше,
        # тож запам'ятовуємо PID і коли вперше його побачили (як watchdog.py).
        _, pid = sh("systemctl", "show", unit, "-p", "MainPID", "--value")
        seen = st.setdefault("pids", {})
        if seen.get(unit, [None])[0] != pid:
            seen[unit] = [pid, time.time()]
        age = time.time() - seen[unit][1]
        if answers(url, headers):
            fails[unit] = 0
        elif age > 90:
            fails[unit] = fails.get(unit, 0) + 1
            if fails[unit] >= FAILS:
                fails[unit] = 0
                restart(st, unit, f"запущений, але {FAILS} хв не відповідає (завис)", kill=True)
    st["last_run"] = int(time.time())
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), ensure_ascii=False)
    os.replace(tmp, STATE)


if __name__ == "__main__":
    main()
