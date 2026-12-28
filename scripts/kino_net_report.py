#!/usr/bin/env python3
"""Звіт з журналу з'єднань кінозалу (лише читає). Приклад:  python3 scripts/kino_net_report.py --days 7"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3
import statistics
import sys
import time
from pathlib import Path

PATHS = {"lan": "вдома (локально)", "tailscale": "Tailscale напряму", "funnel": "публічний Funnel", "other": "інше"}
ROOT = Path(__file__).resolve().parents[1]


def default_db() -> str:
    main = os.getenv("DB_PATH", str(ROOT / "data" / "voice.db"))
    return os.getenv("KINO_NETLOG_DB", os.path.join(os.path.dirname(os.path.abspath(main)), "kino-net.db"))


def mbit(kbit) -> str:
    return f"{kbit / 1000:.1f}" if kbit is not None else "—"


def table(head: list[str], rows: list[list]) -> None:
    rows = [[str(x) for x in r] for r in rows]
    width = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(head)]
    for r in [head] + rows:
        print("  " + "  ".join(c.ljust(w) for c, w in zip(r, width)).rstrip())


def device(r) -> str:
    return r["client"] + (f" v{r['ver']}" if r["ver"] else "")


def summary(rows) -> list:
    """Підсумок групи переглядів."""
    typical = [r["typical_kbit"] for r in rows if r["typical_kbit"] is not None]
    worst = [r["worst_kbit"] for r in rows if r["worst_kbit"] is not None]
    player = [r["player_kbit"] for r in rows if r["player_kbit"] is not None]
    segs = sum(r["segs"] for r in rows)
    bad = sum(r["slow"] + r["frozen"] for r in rows)
    return [len(rows), f"{sum(r['bytes'] for r in rows) / 1e9:.2f}",
            mbit(statistics.median(typical)) if typical else "—", mbit(min(worst)) if worst else "—",
            f"{bad}/{segs}", sum(r["frozen"] for r in rows), sum(r["stalls"] for r in rows),
            round(sum(r["stall_s"] for r in rows)), sum(r["reconnects"] for r in rows),
            mbit(min(player)) if player else "—"]


SUM_HEAD = ["переглядів", "ГБ", "швидк.", "найгірша", "повільні/усі", "завмерли", "підвисань", "сек", "перепідкл.",
            "плеєр мін."]


def group(rows, title: str, head: list[str], key) -> None:
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r)
    print(f"\n{title}")
    table(head + SUM_HEAD, [list(k) + summary(v) for k, v in sorted(groups.items())])


def main() -> int:
    ap = argparse.ArgumentParser(description="Звіт про з'єднання кінозалу")
    ap.add_argument("--days", type=int, default=7, help="за скільки останніх днів (типово 7)")
    ap.add_argument("--db", default=default_db(), help="файл журналу (типово data/kino-net.db)")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not os.path.isfile(args.db):
        print("Журналу ще нема: ніхто не дивився після оновлення або вказано не той файл.")
        return 0
    c = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    try:
        rows = c.execute("SELECT * FROM kino_net WHERE ended >= ? ORDER BY started",
                         (int(time.time()) - args.days * 86400,)).fetchall()
    finally:
        c.close()
    if not rows:
        print(f"За останні {args.days} дн. переглядів нема.")
        return 0
    path = lambda r: PATHS.get(r["path"], r["path"])  # noqa: E731
    print(f"Перегляди за останні {args.days} дн.: {len(rows)}")
    group(rows, "По людях", ["хто"], lambda r: (r["name"] or str(r["uid"]),))
    group(rows, "Людина, пристрій і шлях", ["хто", "чим", "шлях"],
          lambda r: (r["name"] or str(r["uid"]), device(r), path(r)))
    group(rows, "По шляхах", ["шлях"], lambda r: (path(r),))
    bad = [r for r in rows if r["slow"] or r["frozen"] or r["stalls"] or r["reconnects"] or r["cant"]]
    bad.sort(key=lambda r: (r["frozen"] + r["stalls"] + r["reconnects"] + r["cant"], r["slow"]), reverse=True)
    if bad:
        print("\nНайпроблемніші перегляди (до 15)")
        table(["коли", "хто", "що", "чим", "шлях", "швидк.", "повільні", "завмерли", "підвисань", "перепідкл.",
               "не показує"],
              [[f"{dt.datetime.fromtimestamp(r['started']):%d.%m %H:%M}", r["name"] or r["uid"],
                f"{(r['title'] or r['item'])[:40]} / {r['n'] + 1}", device(r), path(r), mbit(r["typical_kbit"]),
                r["slow"], r["frozen"], r["stalls"], r["reconnects"], r["cant"]] for r in bad[:15]])
    print("""
Як читати (швидкість — у Мбіт/с):
  швидк., найгірша — як швидко сервер віддавав шматки по 6 с. Це оцінка ЗВЕРХУ: дорогою є буфери,
    тож людина могла отримувати повільніше. Для файлів роздач і потоку в браузері не рахується.
  повільні — шматок ішов довше 6 с; завмерли — 20 с і довше.
  підвисань, сек, перепідкл., плеєр мін. — це повідомив сам плеєр (найчесніші цифри).
  «програма» без «ТВ» чи «телефон» — пристрій невідомий.""")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
