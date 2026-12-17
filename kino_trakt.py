"""Trakt як джерело порядку добірок (публічні списки, без входу). Картки добудовує TMDB.

Експеримент: TRAKT_ROWS=0 вимикає, без TRAKT_CLIENT_ID теж усе працює через TMDB. Ключ у логи не потрапляє.
"""
from __future__ import annotations

import logging
import os
import time

import httpx

log = logging.getLogger("kino_trakt")

API = "https://api.trakt.tv"
TIMEOUT = 5
BACKOFF = 600          # після збою не стукаємо в Trakt 10 хвилин
LIMIT = 40             # із запасом: частину елементів відсіє TMDB (нема постера)
_failed_at: dict[str, float] = {}   # пауза окремо для кожного списку
_global_until = 0.0              # 429 і мережеві збої: пауза для всіх списків
_last_warn = 0.0


def enabled() -> bool:
    return os.environ.get("TRAKT_ROWS", "1").strip() != "0" and bool(os.environ.get("TRAKT_CLIENT_ID", "").strip())


def _fail(path: str, reason: str, everywhere: bool = False) -> None:
    """Пауза для списку (або для всіх) і не частіший за раз на хвилину warning."""
    global _global_until, _last_warn
    now = time.time()
    _failed_at[path] = now
    if everywhere:
        _global_until = now + BACKOFF
    if now - _last_warn > 60:
        _last_warn = now
        log.warning("Trakt: %s (%s), беремо TMDB на %d хв", path, reason, BACKOFF // 60)


def parse_ids(data, kind: str) -> list[int]:
    """Витягує tmdb-id зі списку Trakt; елементи без tmdb-id і дублікати пропускає."""
    out: list[int] = []
    if not isinstance(data, list):
        return out
    for el in data:
        obj = el.get("show" if kind == "series" else "movie") if isinstance(el, dict) else None
        tid = (obj.get("ids") or {}).get("tmdb") if isinstance(obj, dict) and isinstance(obj.get("ids"), dict) else None
        if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0 and tid not in out:
            out.append(tid)
    return out


async def fetch_ids(client: httpx.AsyncClient, path: str, kind: str) -> dict | None:
    """{"ids": [tmdb_id, ...]} або None (нема ключа, пауза після збою, помилка Trakt)."""
    key = os.environ.get("TRAKT_CLIENT_ID", "").strip()
    now = time.time()
    if not key or now < _global_until or now - _failed_at.get(path, 0.0) < BACKOFF:
        return None
    try:
        r = await client.get(API + path, params={"limit": LIMIT}, timeout=TIMEOUT,
                             headers={"trakt-api-version": "2", "trakt-api-key": key, "Content-Type": "application/json"})
    except (httpx.HTTPError, OSError) as e:
        _fail(path, type(e).__name__, True)
        return None
    if r.status_code != 200:
        _fail(path, f"HTTP {r.status_code}", r.status_code in (429, 500, 502, 503, 504))
        return None
    try:
        ids = parse_ids(r.json(), kind)
    except ValueError:
        _fail(path, "не JSON")
        return None
    if not ids:
        _fail(path, "порожня відповідь")
        return None
    return {"ids": ids}
