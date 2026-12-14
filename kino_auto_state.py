"""Остання перевірка нових серій, спільна для бота й сайту."""
from __future__ import annotations

import json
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


def fail(db, item_id, source):
    """Не маскуємо невдалу перевірку старим успіхом і не втрачаємо його час."""
    ensure(db)
    db.x("INSERT INTO kino_auto_checks(item_id, source, release_title, checked_at, status, episodes) "
         "VALUES(?,?,?,0,'error',NULL) ON CONFLICT(item_id) DO UPDATE SET "
         "release_title=CASE WHEN source=excluded.source THEN release_title ELSE '' END, "
         "checked_at=CASE WHEN source=excluded.source THEN checked_at ELSE 0 END, "
         "episodes=CASE WHEN source=excluded.source THEN episodes ELSE NULL END, "
         "source=excluded.source, status='error'", (item_id, source, ""))
