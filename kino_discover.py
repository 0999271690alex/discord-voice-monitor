"""Добірки TMDB для каталогу. Статус наявності визначаємо окремо для кожного запиту."""
from __future__ import annotations

import asyncio

import kino
import kinotmdb
from web import core

TTL = 12 * 60 * 60
# Назви й параметри визначені сервером, тому користувач не керує адресами TMDB.
COLLECTIONS = (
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


async def _fetch(client, path: str, params: dict) -> dict | None:
    data = await kinotmdb._get(client, path, language="uk-UA", **params)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return None
    return {"results": data["results"]}


async def collections(guild_id: int) -> list[dict]:
    """Повертає рядки добірок; items=None означає тимчасову недоступність TMDB."""
    async def one(key, title, path, params):
        data = None
        if kino.TMDB_TOKEN:
            data = await kinotmdb._cached(("discover:v3:" if key == "series" else "discover:v2:") + key, TTL,
                                          lambda client: _fetch(client, path, params))
        return {"key": key, "title": title, "items": None if data is None else data.get("results", [])}

    sections = await asyncio.gather(*(one(*entry) for entry in COLLECTIONS))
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
            seen.add(r["id"])
            owned = ours.get((kind, r["id"]))
            rating = r.get("vote_average")
            date = r.get("first_air_date") if kind == "series" else r.get("release_date")
            items.append({"id": r["id"], "kind": kind, "title": title.strip(),
                          "year": kinotmdb._year(date) if isinstance(date, str) else None,
                          "poster": kinotmdb.IMG + "w342" + poster_path,
                          "rating": round(rating, 1) if isinstance(rating, (int, float)) and 0 < rating <= 10 else None,
                          "iid": owned["id"] if owned else None, "state": owned["state"] if owned else None})
        section["items"] = items
    return sections
