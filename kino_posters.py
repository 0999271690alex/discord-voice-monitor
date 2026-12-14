"""Постери для записів кінозалу без картинки: беремо зі сторінки Толоки або з TMDB.
Запускається у фоні, коли хтось відкриває каталог (не частіше разу на годину), і не чіпає інші поля запису."""
from __future__ import annotations

import time

import kino
import kino_engine

_state = {"ts": 0.0, "busy": False}
RETRY = 24 * 3600          # якщо постера не знайшли — наступна спроба не раніше ніж через добу


async def backfill(db) -> int:
    rows = db.q("SELECT id, title, src FROM kino_items WHERE state!='removed' AND (poster IS NULL OR poster='') "
                "AND src LIKE '%toloka%' ORDER BY id DESC LIMIT 12")
    fixed = 0
    for r in rows:
        key = f"posterfix:{r['id']}"
        try:
            if time.time() - float(db.meta(key) or 0) < RETRY:
                continue
        except ValueError:
            pass
        tid = kino.toloka_id(r["src"] or "")
        if not tid:
            continue
        db.set_meta(key, str(time.time()))
        try:
            meta = await kino_engine.seed_meta(db, str(tid), r["title"] or "")
        except Exception:                                 # зовнішній сервіс не має ламати каталог
            continue
        poster = ((meta.get("tmdb") or {}).get("poster")) or ((meta.get("toloka") or {}).get("poster"))
        if isinstance(poster, str) and poster.startswith(("https://image.tmdb.org/", "/kino/seed/poster/")):
            db.x("UPDATE kino_items SET poster=? WHERE id=? AND (poster IS NULL OR poster='')", (poster, r["id"]))
            fixed += 1
    return fixed


async def _job(db) -> None:
    try:
        await backfill(db)
    finally:
        _state["busy"] = False


def kick(spawn, db) -> None:
    """Запустити пошук постерів у фоні, якщо він давно не йшов."""
    if _state["busy"] or time.time() - _state["ts"] < 3600:
        return
    _state["busy"] = True
    _state["ts"] = time.time()
    spawn(_job(db))
