"""Добірки TMDB для каталогу. Статус наявності визначаємо окремо для кожного запиту."""
from __future__ import annotations

import asyncio
import datetime as dt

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
                "trakt": bool(data and data.get("trakt")), "genre": ROW_GENRE.get(key)}

    # Популярне аніме (фільми й серіали разом) — та сама добірка, що на першій сторінці «Усі»
    sections, anime = await asyncio.gather(asyncio.gather(*(one(*entry) for entry in COLLECTIONS)),
                                           genre_page(guild_id, 16, "anime", "popular", 1))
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
    row = {"key": "anime", "title": "Аніме", "trakt": False, "genre": None,      # items уже готові картки
           "items": None if anime["items"] is None else anime["items"][:MAX_ITEMS]}
    after = next(i for i, s in enumerate(sections) if s["key"] == "series") + 1    # поруч із «Серіалами»
    return [*sections[:after], row, *sections[after:]]


# ── Сторінка жанру (/kino/genre/{id}) ──
# Довідник жанрів TMDB для фільмів: id, назва в списку, назва на сторінці, id жанру серіалів (None — у серіалів такого жанру нема).
GENRES = (
    (28, "Бойовики", "Бойовики", 10759),
    (12, "Пригоди", "Пригоди", 10759),
    (16, "Мультфільми", "Мультфільми", 16),
    (35, "Комедії", "Комедії", 35),
    (80, "Кримінал", "Кримінал", 80),
    (99, "Документальні", "Документальні", 99),
    (18, "Драми", "Драми", 18),
    (10751, "Сімейні", "Сімейні", 10751),
    (14, "Фентезі", "Фентезі", 10765),
    (36, "Історичні", "Історичні", None),
    (27, "Жахи", "Жахи", None),
    (10402, "Музичні", "Музичні", None),
    (9648, "Детективи", "Детективи", 9648),
    (10749, "Мелодрами", "Мелодрами", None),
    (878, "Фантастика", "Фантастика", 10765),
    (53, "Трилери", "Трилери", None),
    (10752, "Воєнні", "Воєнні", 10768),
    (37, "Вестерни", "Вестерни", 37),
)
GENRE_BY_ID = {g[0]: g for g in GENRES}
# У TMDB серіальні жанри злиті: один id на пару фільмових жанрів. Підпис для підзаголовка в режимі «Серіали».
TV_MERGED = {10759: "бойовики й пригоди", 10765: "фентезі й фантастика", 10768: "війна й політика"}
# Жанрові рядки «Добірок»: ключ рядка -> id жанру (посилання «Усі ›»)
# Український прокат неповно охоплює анімацію — як і в рядку «Мультфільми»
NO_REGION_GENRES = {16}
ROW_GENRE = {"action": 28, "comedy": 35, "drama": 18, "animation": 16}
SORTS = (("popular", "Популярні"), ("new", "Новинки"), ("top", "Найкращі"))
SORT_KEYS = tuple(k for k, _ in SORTS)
KINDS = (("movie", "Фільми"), ("tv", "Серіали"), ("anime", "Аніме"))
MAX_PAGE = 20
GENRE_TTL = 12 * 60 * 60


def genre_label(gid: int) -> str:
    return GENRE_BY_ID[gid][2]


def has_tv(gid: int) -> bool:
    return GENRE_BY_ID[gid][3] is not None


def parse_genre_args(gid, kind, sort, page) -> tuple[int, str, str, int] | None:
    """Перевіряє параметри сторінки жанру. None — невідомий жанр; решту нормалізуємо до дозволених значень."""
    if not isinstance(gid, int) or isinstance(gid, bool) or gid not in GENRE_BY_ID:
        return None
    kind = kind if kind in ("movie", "tv", "anime") else "movie"
    if kind == "tv" and not has_tv(gid):
        kind = "movie"
    sort = sort if sort in SORT_KEYS else "popular"
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    return gid, kind, sort, min(max(page, 1), MAX_PAGE)


def genre_params(gid: int, kind: str, sort: str, page: int, today: str) -> dict:
    p = {"with_genres": str(gid if kind == "movie" else GENRE_BY_ID[gid][3]), "page": page, "include_adult": "false"}
    date = "primary_release_date" if kind == "movie" else "first_air_date"
    if sort == "popular":      # ті самі фільтри, що в жанрових рядках «Добірок»
        p.update({"sort_by": "popularity.desc", "vote_count.gte": 100, "vote_average.gte": 6})
        if kind == "movie" and gid not in NO_REGION_GENRES:
            p["region"] = "UA"
    elif sort == "new":
        p.update({"sort_by": date + ".desc", date + ".lte": today, "vote_count.gte": 10})
    else:
        p.update({"sort_by": "vote_average.desc", "vote_count.gte": 200})
    if kind == "tv":
        p["without_genres"] = "10763,10764,10767"
    return p


def anime_params(gid: int, kind: str, sort: str, page: int, today: str) -> dict:
    """Аніме в жанрі: анімація + жанр сторінки, мова оригіналу — японська (та сама ознака, що kinotmdb.is_anime)."""
    p = genre_params(gid, kind, sort, page, today)
    p.pop("region", None)                                   # український прокат аніме майже не охоплює
    genre = p["with_genres"]
    p["with_genres"] = "16" if genre == "16" else f"16,{genre}"
    p["with_original_language"] = "ja"
    return p


async def _fetch_genre(client, path: str, params: dict) -> dict | None:
    data = await kinotmdb._get(client, path, language="uk-UA", **params)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return None
    pages = data.get("total_pages")
    return {"results": data["results"], "total_pages": pages if isinstance(pages, int) and not isinstance(pages, bool) else 1}


async def genre_page(guild_id: int, gid: int, kind: str, sort: str, page: int) -> dict:
    """{"items": [...]|None (None — TMDB недоступний), "more": bool, "pages": int, "nokey": bool}. Аргументи вже пройшли parse_genre_args.
    kind="anime" — аніме-фільми й аніме-серіали разом: дві сторінки TMDB, злиті за обраним сортуванням."""
    if not kino.TMDB_TOKEN:
        return {"items": None, "more": False, "pages": 1, "nokey": True}
    today = dt.date.today().isoformat()
    parts = [kind] if kind != "anime" else ["movie", "tv"] if has_tv(gid) else ["movie"]

    async def load(part):
        # «Новинки» оновлюються з TTL (12 год), без дати в ключі
        key = f"genre:v2:{'anime-' if kind == 'anime' else ''}{part}:{gid}:{sort}:{page}"
        path = "/discover/movie" if part == "movie" else "/discover/tv"
        params = (anime_params if kind == "anime" else genre_params)(gid, part, sort, page, today)
        return await kinotmdb._cached(key, GENRE_TTL, lambda c: _fetch_genre(c, path, params))

    got = [(part, data) for part, data in zip(parts, await asyncio.gather(*(load(p) for p in parts))) if data is not None]
    if not got:
        return {"items": None, "more": False, "pages": 1, "nokey": False}
    rows = core.db.q("SELECT id, kind, tmdb_id, state FROM kino_items WHERE guild_id=? AND state!='removed' "
                     "AND tmdb_id IS NOT NULL ORDER BY CASE WHEN state='ready' THEN 0 "
                     "WHEN state IN ('meta','choosing','downloading','processing') THEN 1 ELSE 2 END, id DESC", (guild_id,))
    ours = {}
    for row in rows:
        ours.setdefault((row["kind"] or "movie", row["tmdb_id"]), row)
    raw = [(part, r) for part, data in got for r in data.get("results", [])]
    if len(got) > 1:                                        # фільми й серіали — в одному порядку
        def order(pair):
            part, r = pair if isinstance(pair[1], dict) else (pair[0], {})
            value = (r.get("release_date" if part == "movie" else "first_air_date") if sort == "new"
                     else r.get("vote_average" if sort == "top" else "popularity"))
            return str(value or "") if sort == "new" else value if isinstance(value, (int, float)) else 0
        raw.sort(key=order, reverse=True)
    items, seen = [], set()
    for part, r in raw:
        item_kind = "movie" if part == "movie" else "series"
        if not isinstance(r, dict) or not isinstance(r.get("id"), int) or r["id"] <= 0 or (item_kind, r["id"]) in seen:
            continue
        poster_path = r.get("poster_path")
        if not isinstance(poster_path, str) or not poster_path.startswith("/") or "/" in poster_path[1:]:
            continue
        title = (r.get("name") if part == "tv" else r.get("title")) or r.get("original_name") or r.get("original_title")
        if not isinstance(title, str) or not title.strip():
            continue
        seen.add((item_kind, r["id"]))
        owned = ours.get((item_kind, r["id"]))
        rating = r.get("vote_average")
        date = r.get("first_air_date") if part == "tv" else r.get("release_date")
        items.append({"id": r["id"], "kind": item_kind, "title": title.strip(),
                      "year": kinotmdb._year(date) if isinstance(date, str) else None,
                      "poster": kinotmdb.IMG + "w342" + poster_path,
                      "rating": round(rating, 1) if isinstance(rating, (int, float)) and 0 < rating <= 10 else None,
                      "iid": owned["id"] if owned else None, "state": owned["state"] if owned else None})
    pages = max(1, min(max(data.get("total_pages") or 1 for _, data in got), MAX_PAGE))
    return {"items": items, "more": page < pages, "pages": pages, "nokey": False}
