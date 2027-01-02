"""Остання перевірка нових серій, спільна для бота й сайту."""
from __future__ import annotations

import json
import re
import time


def ensure(db):
    db.x("CREATE TABLE IF NOT EXISTS kino_auto_checks (item_id INTEGER PRIMARY KEY, source TEXT NOT NULL, "
         "release_title TEXT NOT NULL, checked_at INTEGER NOT NULL, status TEXT NOT NULL, episodes TEXT)")


def write(db, item_id, source, release_title, status, episodes=None):
    ensure(db)
    encoded = json.dumps(sorted(episodes), ensure_ascii=False) if episodes is not None else None
    db.x("INSERT INTO kino_auto_checks(item_id, source, release_title, checked_at, status, episodes) "
         "VALUES(?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET source=excluded.source, "
         "release_title=excluded.release_title, checked_at=excluded.checked_at, status=excluded.status, "
         "episodes=excluded.episodes", (item_id, source, release_title, int(time.time()), status, encoded))


def read(db, item_id, source):
    ensure(db)
    rows = db.q("SELECT * FROM kino_auto_checks WHERE item_id=? AND source=?", (item_id, source or ""))
    if not rows:
        return None
    row = dict(rows[0])
    try:
        row["episodes"] = json.loads(row["episodes"]) if row["episodes"] is not None else None
    except (TypeError, ValueError):
        row["episodes"] = None
    return row


_SEASON = re.compile(r"(?:сезон|season)\s*(\d+)(\s*[-–—−,+&]\s*\d)?", re.I)
_EPISODES = re.compile(r"(?:сері[їя]|episodes?)\s*(\d+)(?:\s*[-–]\s*(\d+))?(\s*(?:з|із|of)\s+\d+)?", re.I)
_LIST_END = re.compile(r"\s*(?:$|[)\]|]|/(?!\s*\d))")     # після переліку серій не має бути ще чогось


def title_covered(title: str, have: set[tuple[int, int]]) -> bool:
    """Чи всі серії, названі в заголовку роздачі, у нас уже є (тоді .torrent можна не брати).
    Лише коли заголовок однозначний: один сезон і прості діапазони. Інакше False — перевіряємо по-старому."""
    seasons, named = set(), set()
    for m in _SEASON.finditer(title):
        if m[2]:
            return False
        seasons.add(int(m[1]))
    for m in _EPISODES.finditer(title):
        if not _LIST_END.match(title, m.end()):
            return False
        first, last = int(m[1]), int(m[2] or m[1])
        if m[3] and not m[2]:          # «серії 11 з 12» — вийшли 1–11
            first = 1
        named.update(range(first, last + 1))
    if len(seasons) != 1 or not named:
        return False
    season = seasons.pop()
    return all((season, e) in have for e in named)


def is_refusal(message: str) -> bool:
    """Толока не віддала файл: ліміт завантажень/рейтинг або 429. Чи є нова серія — цим не відомо."""
    return "не віддала .torrent" in message or "HTTP Error 429" in message


def clear_refused(db, item_ids):
    """Автоскачування перемкнули: стару відмову більше не показуємо."""
    ensure(db)
    for item_id in item_ids:
        db.x("DELETE FROM kino_auto_checks WHERE item_id=? AND status='refused'", (item_id,))


def fail(db, item_id, source, status="error"):
    """Не маскуємо невдалу перевірку старим успіхом і не втрачаємо його час."""
    ensure(db)
    db.x("INSERT INTO kino_auto_checks(item_id, source, release_title, checked_at, status, episodes) "
         "VALUES(?,?,?,0,?,NULL) ON CONFLICT(item_id) DO UPDATE SET "
         "release_title=CASE WHEN source=excluded.source THEN release_title ELSE '' END, "
         "checked_at=CASE WHEN source=excluded.source THEN checked_at ELSE 0 END, "
         "episodes=CASE WHEN source=excluded.source THEN episodes ELSE NULL END, "
         "source=excluded.source, status=excluded.status", (item_id, source, "", status))


# --- запит «Перевірити нові серії зараз» з сайту до бота (спільні константи) ---
REQUEST_PREFIX = "kino_auto_now:"        # meta-ключ + група серіалу; значення — час запиту (с)
TRY_PREFIX = "kino_auto_try:"            # meta-ключ + група: остання спроба бота, навіть невдала чи пропущена
REQUEST_STALE_S = 600                    # запит старший за це вважаємо загубленим
COOLDOWN_S = 120                         # не частіше, ніж раз на 2 хв на серіал (кожна перевірка тягне .torrent з Толоки)
LIBRARY_STATES = ("ready", "downloading", "processing")           # записи серіалу, які рахуємо за один серіал
BUSY_STATES = ("meta", "choosing", "downloading", "processing")   # серіал зараз докачується / ще не підготований


def request_pending(db, grp: str) -> bool:
    """Запит із сайту ще не оброблено ботом (і не загублений)."""
    asked = db.meta(REQUEST_PREFIX + grp)
    return bool(asked and asked.isdigit() and time.time() - int(asked) < REQUEST_STALE_S)


def mark_try(db, grp: str, outcome: str) -> None:
    """outcome: done | skipped | error."""
    db.set_meta(TRY_PREFIX + grp, json.dumps({"ts": int(time.time()), "outcome": outcome}))


def last_try(db, grp: str):
    raw = db.meta(TRY_PREFIX + grp)
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    if isinstance(data, dict) and isinstance(data.get("ts"), int):
        return data
    return None
