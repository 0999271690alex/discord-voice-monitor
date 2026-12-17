"""Добірки TMDB для каталогу. Статус наявності визначаємо окремо для кожного запиту."""
from __future__ import annotations

import asyncio

import httpx

import kino
import kino_trakt
import kinotmdb
from web import core

TTL = 12 * 60 * 60
# Назви й параметри визначені сервером, тому користувач не керує адресами TMDB.
COLLECTIONS = (
    # Три перші рядки: порядок з Trakt, а без нього (fallback) — відповідні списки TMDB.
    ("trending", "У тренді сьогодні", "/trending/movie/day", {}),
    ("anticipated", "Скоро в кіно", "/movie/upcoming", {"region": "UA"}),
    ("weekly", "Хіти тижня", "/trending/movie/week", {}),
    ("new", "Нове", "/movie/now_playing", {"region": "UA"}),
    ("popular", "Популярне", "/discover/movie", {"region": "UA", "sort_by": "popularity.desc", "vote_count.gte": 100, "vote_average.gte": 6}),
    ("top", "Найкраще за оцінкою", "/discover/movie", {"region": "UA", "sort_by": "vote_average.desc", "vote_count.gte": 1000, "vote_average.gte": 7}),
    ("action", "Бойовики", "/discover/movie", {"region": "UA", "with_genres": "28", "sort_by": "popularity.desc", "vote_count.gte": 100, "vote_average.gte": 6}),
    ("comedy", "Комедії", "/discover/movie", {"region": "UA", "with_genres": "35", "sort_by": "popularity.desc", "vote_count.gte": 100, "vote_average.gte": 6}),
    ("drama", "Драми", "/discover/movie", {"region": "UA", "with_genres": "18", "sort_by": "popularity.desc", "vote_count.gte": 100, "vote_average.gte": 6}),
    ("series", "Серіали", "/discover/tv", {"sort_by": "popularity.desc", "vote_count.gte": 100, "vote_average.gte": 6, "without_genres": "10763,10764,10767"}),
    # Український прокат неповно охоплює аніме та іншу анімацію.
    ("animation", "Мультфільми", "/discover/movie", {"with_genres": "16", "sort_by": "popularity.desc", "vote_count.gte": 100, "vote_average.gte": 6}),
)


# Рядки, порядок яких задає Trakt: ключ -> (шлях Trakt, тип). Якщо Trakt недоступний, рядок бере TMDB із COLLECTIONS.
TRAKT_PATHS = {
    "trending": ("/movies/trending", "movie"),
    "anticipated": ("/movies/anticipated", "movie"),
    "weekly": ("/movies/watched/weekly", "movie"),
    "series": ("/shows/trending", "series"),
}
# Між цими рядками фільм не повторюється (спершу «У тренді сьогодні»).
DEDUPE_KEYS = ("trending", "anticipated", "weekly")
CARD_PARALLEL = 8
MAX_ITEMS = 30
IDS_TAKEN = 32          # скільки id із Trakt добудовуємо карткою
MIN_CARDS = 10          # менше — рядок іде на fallback
TRAKT_BUDGET = 12       # секунд на всю Trakt-гілку рядка
SERIES_SKIP_GENRES = {10763, 10764, 10767}


async def _fetch(client, path: str, params: dict) -> dict | None:
    data = await kinotmdb._get(client, path, language="uk-UA", **params)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return None
    return {"results": data["results"]}


async def _fetch_card(client, kind: str, tid: int) -> dict | None:
    data = await kinotmdb._get(client, f"/{'tv' if kind == 'series' else 'movie'}/{tid}", language="uk-UA")
    if not isinstance(data, dict) or data.get("id") != tid:
        return None
    keep = ("id", "title", "name", "original_title", "original_name", "poster_path", "release_date",
            "first_air_date", "vote_average", "vote_count")
    card = {k: data.get(k) for k in keep}
    card["genre_ids"] = [g["id"] for g in data.get("genres") or [] if isinstance(g, dict) and isinstance(g.get("id"), int)]
    return card


def _series_ok(c: dict) -> bool:
    """Ті самі умови, що в TMDB-версії рядка «Серіали»: без ток-шоу/новин/реаліті, оцінка й голоси."""
    if set(c.get("genre_ids") or ()) & SERIES_SKIP_GENRES:
        return False
    votes, score = c.get("vote_count"), c.get("vote_average")
    return isinstance(votes, (int, float)) and votes >= 100 and isinstance(score, (int, float)) and score >= 6


async def _trakt_results(key: str, sem: asyncio.Semaphore, client) -> list[dict] | None:
    """Склад і порядок із Trakt, картки з TMDB (uk). None означає fallback на TMDB."""
    if not kino_trakt.enabled() or not kino.TMDB_TOKEN:
        return None
    path, kind = TRAKT_PATHS[key]
    data = await kinotmdb._cached("trakt:v1:" + key, TTL, lambda c: kino_trakt.fetch_ids(c, path, kind))
    ids = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return None

    async def card(tid):
        if not isinstance(tid, int):
            return None
        async with sem:
            return await kinotmdb._cached_with(client, f"discover:card:v2:{kind}:{tid}", TTL,
                                               lambda c: _fetch_card(c, kind, tid))

    cards = await asyncio.gather(*(card(t) for t in ids[:IDS_TAKEN]), return_exceptions=True)
    cards = [c for c in cards if isinstance(c, dict)]
    if kind == "series":
        cards = [c for c in cards if _series_ok(c)]
    # Замало карток — краще повний рядок з TMDB (він кешується одним запитом), ніж куций
    return cards if len(cards) >= MIN_CARDS else None


async def collections(guild_id: int) -> list[dict]:
    """Повертає рядки добірок; items=None означає тимчасову недоступність TMDB."""
    sem = asyncio.Semaphore(CARD_PARALLEL)
    client = httpx.AsyncClient() if kino_trakt.enabled() and kino.TMDB_TOKEN else None   # один на всі картки
    try:
        return await _collections(guild_id, sem, client)
    finally:
        if client is not None:
            await client.aclose()


async def _collections(guild_id: int, sem, client) -> list[dict]:
    async def one(key, title, path, params):
        data = None
        if kino.TMDB_TOKEN:
            via_trakt = None
            if key in TRAKT_PATHS:
                try:
                    via_trakt = await asyncio.wait_for(_trakt_results(key, sem, client), TRAKT_BUDGET)
                except asyncio.TimeoutError:
                    kino_trakt.log.warning("Trakt-рядок %s не вклався в %d с, беремо TMDB", key, TRAKT_BUDGET)
                except Exception:      # Trakt лише прикраса: будь-який збій = TMDB
                    kino_trakt.log.warning("Trakt-рядок %s не зібрався, беремо TMDB", key, exc_info=True)
            if via_trakt is not None:
                data = {"results": via_trakt, "trakt": True}
            else:
                data = await kinotmdb._cached(("discover:v3:" if key == "series" else "discover:v2:") + key, TTL,
                                              lambda client: _fetch(client, path, params))
        return {"key": key, "title": title, "items": None if data is None else data.get("results", []),
                "trakt": bool(data and data.get("trakt"))}

    sections = await asyncio.gather(*(one(*entry) for entry in COLLECTIONS))
    shown: set = set()
    rows = core.db.q("SELECT id, kind, tmdb_id, state FROM kino_items WHERE guild_id=? AND state!='removed' "
                     "AND tmdb_id IS NOT NULL ORDER BY CASE WHEN state='ready' THEN 0 "
                     "WHEN state IN ('meta','choosing','downloading','processing') THEN 1 ELSE 2 END, id DESC", (guild_id,))
    ours = {}
    for row in rows:
        ours.setdefault((row["kind"] or "movie", row["tmdb_id"]), row)

    for section in sections:
        if section["items"] is None:
            continue
        items, seen = [], set()
        for r in section["items"]:
            if not isinstance(r, dict) or not isinstance(r.get("id"), int) or r["id"] <= 0 or not r.get("poster_path"):
                continue
            # now_playing не підтримує фільтри оцінок; свіжі релізи мають менше голосів.
            if section["key"] == "new":
                votes, score = r.get("vote_count"), r.get("vote_average")
                if not isinstance(votes, (int, float)) or votes < 10 or not isinstance(score, (int, float)) or score < 5.5:
                    continue
            kind = "series" if section["key"] == "series" else "movie"
            title = (r.get("name") if kind == "series" else r.get("title")) or r.get("original_name") or r.get("original_title")
            if not isinstance(title, str) or not title.strip() or r["id"] in seen:
                continue
            poster_path = r["poster_path"]
            if not isinstance(poster_path, str) or not poster_path.startswith("/") or "/" in poster_path[1:]:
                continue
            dedupe = section["trakt"] and section["key"] in DEDUPE_KEYS     # у fallback на TMDB дублі лишаються
            if dedupe and (kind, r["id"]) in shown:
                continue
            seen.add(r["id"])
            if dedupe:
                shown.add((kind, r["id"]))
            owned = ours.get((kind, r["id"]))
            rating = r.get("vote_average")
            date = r.get("first_air_date") if kind == "series" else r.get("release_date")
            items.append({"id": r["id"], "kind": kind, "title": title.strip(),
                          "year": kinotmdb._year(date) if isinstance(date, str) else None,
                          "poster": kinotmdb.IMG + "w342" + poster_path,
                          "rating": round(rating, 1) if isinstance(rating, (int, float)) and 0 < rating <= 10 else None,
                          "iid": owned["id"] if owned else None, "state": owned["state"] if owned else None})
        section["items"] = items[:MAX_ITEMS] if section["trakt"] else items
    return sections
