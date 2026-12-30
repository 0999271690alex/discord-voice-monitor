"""Постери для записів кінозалу без картинки: беремо зі сторінки Толоки або з TMDB.
Запускається у фоні, коли хтось відкриває каталог (не частіше разу на годину), і разом з постером
записує номер TMDB, якщо його не було; інші поля запису не чіпає."""
from __future__ import annotations

import time

import kino
import kino_engine

_state = {"ts": 0.0, "busy": False}
RETRY = 24 * 3600          # якщо постера не знайшли — наступна спроба не раніше ніж через добу


async def backfill(db) -> int:
    rows = db.q("SELECT id, title, release, kind, src FROM kino_items WHERE state!='removed' AND (poster IS NULL OR poster='') "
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
            meta = await kino_engine.seed_meta(db, str(tid), r["release"] or r["title"] or "")    # з роком: не чужий фільм
        except Exception:                                 # зовнішній сервіс не має ламати каталог
            continue
        tm = meta.get("tmdb") or {}
        tmdb_id = tm.get("id") if tm.get("kind") == (r["kind"] or "movie") else None     # без номера нема ні жанрів, ні «Аніме»
        poster = tm.get("poster") or ((meta.get("toloka") or {}).get("poster"))
        if isinstance(poster, str) and poster.startswith(("https://image.tmdb.org/", "/kino/seed/poster/")):
            db.x("UPDATE kino_items SET poster=?, tmdb_id=COALESCE(tmdb_id, ?) WHERE id=? AND (poster IS NULL OR poster='')",
                 (poster, tmdb_id, r["id"]))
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
