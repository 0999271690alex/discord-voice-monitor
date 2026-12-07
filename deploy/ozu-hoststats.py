#!/usr/bin/env python3
"""Збирач стану сервера (Proxmox, ноутбук Dell) — раз на 10 хв, systemd-таймер ozu-hoststats.timer.
Пише JSON і кладе його в контейнер бота (pct push) — бот робить з нього щоденний звіт і тривоги в Discord.
Нічого не змінює: лише читає (SMART, температури, навантаження, контейнери, служби)."""
import glob
import json
import os
import subprocess
import time

OUT = "/var/lib/ozu-mon/hoststats.json"
BOT_CT, BOT_PATH = "101", "/opt/voice-monitor/data/hoststats.json"
SERVICES = {"101": ["voicemon", "voicemon-web", "voicemon-admin", "musicbot", "tailscaled"],
            "102": ["kino-worker", "qbittorrent", "jackett"]}
SMART_IDS = {5: "realloc", 9: "hours", 187: "uncorrect", 197: "pending", 198: "offline_unc",
             199: "crc", 193: "load_cycles", 177: "wear", 231: "life_left", 233: "media_wear", 241: "lbas_written"}


def run(cmd: list[str], timeout: int = 30) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def read(path: str, default: str = "") -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def smart(dev: str) -> dict:
    try:
        d = json.loads(run(["smartctl", "-j", "-a", dev], 60) or "{}")
    except ValueError:
        return {"dev": dev, "error": "smartctl"}
    out = {"dev": dev, "model": d.get("model_name") or d.get("model_family") or "?",
           "family": d.get("model_family") or "", "rotation": d.get("rotation_rate"),
           "passed": (d.get("smart_status") or {}).get("passed"),
           "temp": (d.get("temperature") or {}).get("current"),
           "hours": (d.get("power_on_time") or {}).get("hours")}
    for a in (d.get("ata_smart_attributes") or {}).get("table") or []:
        k = SMART_IDS.get(a.get("id"))
        if k:
            out[k] = (a.get("raw") or {}).get("value")
            if k in ("wear", "life_left", "media_wear"):
                out[k + "_norm"] = a.get("value")
    return out


def temps() -> dict:
    t = {}
    for hw in glob.glob("/sys/class/hwmon/hwmon*"):
        name = read(hw + "/name")
        for f in glob.glob(hw + "/temp*_input"):
            v = read(f)
            if v.isdigit():
                lab = read(f.replace("_input", "_label")) or os.path.basename(f)
                t[f"{name}:{lab}"] = int(v) / 1000
        for f in glob.glob(hw + "/fan*_input"):
            v = read(f)
            if v.isdigit():
                t[f"{name}:fan"] = int(v)
    return t


def battery() -> dict:
    b = "/sys/class/power_supply/BAT0"
    if not os.path.isdir(b):
        return {}
    full, design = read(b + "/energy_full") or read(b + "/charge_full"), read(b + "/energy_full_design") or read(b + "/charge_full_design")
    return {"status": read(b + "/status"), "capacity": int(read(b + "/capacity", "0") or 0),
            "health": round(100 * int(full) / int(design)) if full.isdigit() and design.isdigit() and int(design) else None,
            "cycles": int(read(b + "/cycle_count", "0") or 0),
            "ac": read("/sys/class/power_supply/AC/online") == "1"}


def main() -> None:
    mem = dict(l.split(":", 1) for l in read("/proc/meminfo").splitlines() if ":" in l)
    kb = lambda k: int(mem.get(k, "0 kB").split()[0])  # noqa: E731
    node = run(["hostname"]).strip()
    try:
        cts = json.loads(run(["pvesh", "get", f"/nodes/{node}/lxc", "--output-format", "json"]) or "[]")
    except ValueError:
        cts = []
    try:
        storage = json.loads(run(["pvesh", "get", f"/nodes/{node}/storage", "--output-format", "json"]) or "[]")
    except ValueError:
        storage = []
    svc = {}
    for ct, names in SERVICES.items():
        res = run(["pct", "exec", ct, "--", "systemctl", "is-active", *names]).split()
        for name, st in zip(names, res + ["?"] * len(names)):
            svc[f"{ct}:{name}"] = st
    du = {}
    for ct, path in (("101", "/"), ("102", "/"), ("102", "/srv/kino")):
        o = run(["pct", "exec", ct, "--", "df", "-B1", "--output=size,used", path]).split()
        if len(o) >= 4 and o[2].isdigit():
            du[f"{ct}:{path}"] = {"size": int(o[2]), "used": int(o[3])}
    disks = [smart(d) for d in sorted(glob.glob("/dev/sd?"))]
    data = {"ts": int(time.time()), "node": node, "uptime": float(read("/proc/uptime", "0").split()[0]),
            "load": [float(x) for x in read("/proc/loadavg", "0 0 0").split()[:3]], "cpus": os.cpu_count(),
            "mem": {"total": kb("MemTotal") * 1024, "avail": kb("MemAvailable") * 1024,
                    "swap_total": kb("SwapTotal") * 1024, "swap_free": kb("SwapFree") * 1024},
            "temps": temps(), "battery": battery(), "disks": disks, "services": svc, "df": du,
            "cts": [{"id": c.get("vmid"), "name": c.get("name"), "status": c.get("status"), "cpu": c.get("cpu"),
                     "mem": c.get("mem"), "maxmem": c.get("maxmem"), "uptime": c.get("uptime")} for c in cts],
            "storage": [{"id": s.get("storage"), "used": s.get("used"), "total": s.get("total"), "active": s.get("active")}
                        for s in storage if s.get("total")]}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, OUT)
    run(["pct", "push", BOT_CT, OUT, BOT_PATH, "--perms", "0644"])


if __name__ == "__main__":
    main()
