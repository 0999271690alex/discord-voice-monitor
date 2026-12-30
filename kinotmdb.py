"""TMDB для сторінки фільму: фон, рейтинг, жанри, актори, трейлер, «схоже», назви й кадри серій, наступна серія.

Усе береться сервером і кешується в базі (kino_tmdb), браузер тягне лише картинки з image.tmdb.org
і, якщо натиснути «▶ Трейлер», плеєр youtube-nocookie.com.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import re
import time

import httpx

import kino
import kinorecs
from web import core, esc
import kino_imdb  # після web: kino_imdb сам імпортує web, а той — увесь кінозал

core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_tmdb(key TEXT PRIMARY KEY, data TEXT, ts INTEGER);
""")

API = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/"
TTL_INFO = 2 * 86400          # дата наступної серії змінюється — оновлюємо раз на дві доби
TTL_SEASON = 7 * 86400
TTL_IMDB = 7 * 86400
TTL_COLLECTION = 12 * 3600    # частини франшизи: нові анонси підтягуються двічі на добу
OMDB_DAILY_LIMIT = 800
_omdb_lock = asyncio.Lock()
_omdb_connections = asyncio.Semaphore(16)
_omdb_retry: dict[str, float] = {}
_omdb_tasks: dict[str, asyncio.Task] = {}
_collection_tasks: dict[int, asyncio.Task] = {}
MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня",
          "листопада", "грудня"]
_locks: dict[str, asyncio.Lock] = {}


async def _get(c: httpx.AsyncClient, path: str, **params) -> dict | None:
    r = await c.get(API + path, params=params, headers={"Authorization": f"Bearer {kino.TMDB_TOKEN}"}, timeout=10)
    return r.json() if r.status_code == 200 else None


async def _cached(key: str, ttl: int, fetch) -> dict | None:
    row = core.db.q("SELECT data, ts FROM kino_tmdb WHERE key=?", (key,))
    if row and time.time() - row[0]["ts"] < ttl:
        return json.loads(row[0]["data"])
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        row = core.db.q("SELECT data, ts FROM kino_tmdb WHERE key=?", (key,))
        if row and time.time() - row[0]["ts"] < ttl:
            return json.loads(row[0]["data"])
        try:
            async with httpx.AsyncClient() as c:
                data = await asyncio.wait_for(fetch(c), 12)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, KeyError, TypeError, IndexError):
            data = None
        if data is None:                       # TMDB недоступний — краще старе, ніж нічого
            return json.loads(row[0]["data"]) if row else None
        core.db.x("INSERT OR REPLACE INTO kino_tmdb(key, data, ts) VALUES(?,?,?)",
                  (key, json.dumps(data, ensure_ascii=False), int(time.time())))
        return data


# ─── Аніме: анімація (жанр 16) з японською мовою оригіналу ───
ANIME_GENRE = 16
ANIME_LANG = "ja"
ANIME_TTL = 30 * 86400          # жанр і мова оригіналу не змінюються
ANIME_RETRY = 3600              # TMDB не віддав запис — не смикаємо його на кожній сторінці
ANIME_WAIT = 2.5                # скільки сторінка чекає на перевірку бібліотеки; далі — доробиться у фоні
_anime_retry: dict[tuple, float] = {}
_anime_task: asyncio.Task | None = None


def is_anime(genre_ids, original_language) -> bool:
    """Єдина перевірка «це аніме?» для всього кінозалу."""
    return original_language == ANIME_LANG and ANIME_GENRE in (genre_ids or ())


def anime_known(pairs) -> dict[tuple, bool]:
    """{(kind, tmdb_id): чи аніме} — лише з кешу, без мережі. Невідомих у відповіді нема."""
    keys = {f"anime:{kind}:{tid}": (kind, tid) for kind, tid in pairs}
    names, out = list(keys), {}
    for i in range(0, len(names), 500):
        chunk = names[i:i + 500]
        for row in core.db.q("SELECT key, data FROM kino_tmdb WHERE key IN (%s)" % ",".join("?" * len(chunk)), tuple(chunk)):
            try:
                data = json.loads(row["data"])
                out[keys[row["key"]]] = is_anime(data.get("genre_ids"), data.get("lang"))
            except (ValueError, AttributeError, TypeError):
                continue
    return out


async def _fetch_anime(c: httpx.AsyncClient, kind: str, tid: int) -> dict | None:
    data = await _get(c, f"/{'tv' if kind == 'series' else 'movie'}/{tid}")
    if not isinstance(data, dict) or data.get("id") != tid:
        return None
    return {"genre_ids": [g["id"] for g in data.get("genres") or [] if isinstance(g, dict) and isinstance(g.get("id"), int)],
            "lang": data.get("original_language") or ""}


async def _anime_fill(pairs: list) -> None:
    sem = asyncio.Semaphore(8)

    async def one(kind, tid):
        async with sem:
            try:
                data = await _cached(f"anime:{kind}:{tid}", ANIME_TTL, lambda c: _fetch_anime(c, kind, tid))
            except Exception:      # фонова перевірка не має валити сторінку
                core.log.warning("kino: не вдалося перевірити, чи аніме %s:%s", kind, tid, exc_info=True)
                data = None
            if data is None:
                _anime_retry[(kind, tid)] = time.time() + ANIME_RETRY

    await asyncio.gather(*(one(*p) for p in pairs))


async def anime_ids(pairs, wait: float = ANIME_WAIT) -> tuple[set, bool]:
    """(які з (kind, tmdb_id) — аніме, чи ще триває перевірка). Невідомі шукаємо в TMDB однією фоновою задачею
    і чекаємо на неї не довше за wait секунд."""
    global _anime_task
    pairs = set(pairs)
    known = anime_known(pairs)
    now = time.time()
    missing = [p for p in pairs if p not in known and _anime_retry.get(p, 0) <= now]
    pending = False
    if missing and kino.TMDB_TOKEN:
        if _anime_task is None or _anime_task.done():
            _anime_task = asyncio.create_task(_anime_fill(missing))
        if wait > 0:
            await asyncio.wait({_anime_task}, timeout=wait)       # задачу не скасовуємо — вона доробить сама
            known = anime_known(pairs)
        # задача могла бути чужою (інший набір записів) — тоді наші невідомі перевіримо наступним заходом
        pending = any(p not in known and _anime_retry.get(p, 0) <= time.time() for p in missing)
    return {p for p, yes in known.items() if yes}, pending


def _year(d: str | None) -> int | None:
    return int(d[:4]) if d and d[:4].isdigit() else None


def _cert_movie(x: dict) -> str:
    res = {r["iso_3166_1"]: r for r in (x.get("release_dates") or {}).get("results", [])}
    for cc in ("UA", "US", "GB", "DE"):
        for d in (res.get(cc) or {}).get("release_dates", []):
            if d.get("certification"):
                return d["certification"]
    return ""


def _cert_tv(x: dict) -> str:
    res = {r["iso_3166_1"]: r.get("rating") for r in (x.get("content_ratings") or {}).get("results", [])}
    return next((res[cc] for cc in ("UA", "US", "GB", "DE") if res.get(cc)), "")


def _cast(x: dict, kind: str) -> list[dict]:
    """Актори як на TMDB: ім'я (українською, якщо є переклад), роль і — для серіалу — у скількох серіях за всі сезони."""
    out = []
    if kind == "series":
        for p in ((x.get("aggregate_credits") or {}).get("cast") or [])[:15]:
            roles = [r.get("character") for r in p.get("roles") or [] if r.get("character")]
            out.append({"id": p.get("id"), "name": p.get("name"), "role": " / ".join(roles[:2]), "eps": p.get("total_episode_count") or 0,
                        "photo": IMG + "w185" + p["profile_path"] if p.get("profile_path") else None})
    else:
        for p in ((x.get("credits") or {}).get("cast") or [])[:15]:
            out.append({"id": p.get("id"), "name": p.get("name"), "role": p.get("character") or "", "eps": 0,
                        "photo": IMG + "w185" + p["profile_path"] if p.get("profile_path") else None})
    return out


def _similar(x: dict, kind: str) -> list[dict]:
    """«Схоже на це»: спершу рекомендації TMDB, добираємо з «подібних». Без старого (як і в рекомендаціях клубу)."""
    out, seen = [], set()
    for src in ("recommendations", "similar"):
        for r in (x.get(src) or {}).get("results") or []:
            k = "series" if (r.get("media_type") or ("tv" if kind == "series" else "movie")) == "tv" else "movie"
            year = _year(r.get("release_date") or r.get("first_air_date"))
            if (not r.get("poster_path") or r["id"] in seen or not year or year < kinorecs.MIN_YEAR[k]
                    or (src == "similar" and (r.get("vote_count") or 0) < 50)):
                continue
            seen.add(r["id"])
            out.append({"id": r["id"], "kind": k, "title": r.get("title") or r.get("name") or "", "year": year,
                        "poster": IMG + "w342" + r["poster_path"], "rating": round(r.get("vote_average") or 0, 1)})
    return out[:12]


def _eps(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} серія"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} серії"
    return f"{n} серій"


def _directors(x: dict, kind: str) -> list[dict]:
    """Режисери фільму (credits.crew, «Director») чи творці серіалу (TMDB «created_by»): до трьох, без повторів."""
    people = (x.get("created_by") if kind == "series"
              else [p for p in (x.get("credits") or {}).get("crew") or [] if isinstance(p, dict) and p.get("job") == "Director"])
    out: dict[int, dict] = {}
    for p in people or []:
        if isinstance(p, dict) and isinstance(p.get("id"), int) and p["id"] > 0 and p.get("name"):
            out.setdefault(p["id"], {"id": p["id"], "name": p["name"]})
    return list(out.values())[:3]


async def _fetch_info(c: httpx.AsyncClient, kind: str, tid: int) -> dict | None:
    path = f"/{'tv' if kind == 'series' else 'movie'}/{tid}"
    extra = ("aggregate_credits" if kind == "series" else "credits") + ",videos,recommendations,similar,external_ids," + ("content_ratings" if kind == "series" else "release_dates")
    x = await _get(c, path, language="uk-UA", append_to_response=extra, include_video_language="uk,en,null")
    if not x:
        return None
    vids = (x.get("videos") or {}).get("results", [])
    if not any(v.get("type") == "Trailer" for v in vids):          # українського трейлера нема — беремо англійський
        en = await _get(c, path + "/videos", language="en-US")
        vids += (en or {}).get("results", [])
    yt = [v for v in vids if v.get("site") == "YouTube" and v.get("type") in ("Trailer", "Teaser")]
    yt.sort(key=lambda v: (v.get("iso_639_1") != "uk", v.get("type") != "Trailer", not v.get("official")))
    runtime = x.get("runtime") or (x.get("episode_run_time") or [None])[0]
    nxt = x.get("next_episode_to_air") or None
    return {
        "kind": kind, "id": tid,
        "backdrop": IMG + "w1280" + x["backdrop_path"] if x.get("backdrop_path") else None,
        "rating": round(x.get("vote_average") or 0, 1), "votes": x.get("vote_count") or 0,
        "genres": [g["name"] for g in x.get("genres") or []],
        "runtime": runtime, "cert": _cert_tv(x) if kind == "series" else _cert_movie(x),
        "tagline": x.get("tagline") or "",
        "original": x.get("original_title") or x.get("original_name") or "",
        "countries": [[c_.get("iso_3166_1") or "", c_.get("name") or ""] for c_ in (x.get("production_countries") or [])][:2],
        "imdb": (x.get("external_ids") or {}).get("imdb_id") or x.get("imdb_id"),
        "status": x.get("status") or "",
        "seasons": x.get("number_of_seasons"),
        "next": {"date": nxt.get("air_date"), "s": nxt.get("season_number"), "e": nxt.get("episode_number"),
                 "name": nxt.get("name") or ""} if nxt else None,
        "trailer": yt[0]["key"] if yt else None,
        "cast": _cast(x, kind),
        "directors": _directors(x, kind),
        "similar": _similar(x, kind),
    }


def old_info(kind: str, tid: int) -> dict | None:
    """Старіший кеш (:5/:4/:3) — коли свіжого :6 ще нема, а TMDB недоступний: краще старе, ніж нічого."""
    for ver in (5, 4, 3):
        r = core.db.q("SELECT data FROM kino_tmdb WHERE key=?", (f"{kind}:{tid}:{ver}",))
        if r:
            try:
                return json.loads(r[0]["data"])
            except ValueError:
                continue
    return None


async def info(it) -> dict | None:
    if not kino.TMDB_TOKEN or not it["tmdb_id"]:
        return None
    kind = it["kind"] or "movie"
    # «:4» додає id акторів, «:5» — оригінальну назву й країни, «:6» — режисерів; попередній кеш цих полів не містить.
    result = await _cached(f"{kind}:{it['tmdb_id']}:6", TTL_INFO, lambda c: _fetch_info(c, kind, it["tmdb_id"]))
    if result is None:
        result = old_info(kind, it["tmdb_id"])
    return await with_imdb_rating(result)


def _person_work(r) -> dict | None:
    """Рядок combined_credits → запис фільмографії (роль ставить той, хто викликає). None — не фільм і не серіал,
    телешоу або без назви."""
    if not isinstance(r, dict):
        return None
    media, rid = r.get("media_type"), r.get("id")
    if media not in ("movie", "tv") or not isinstance(rid, int) or isinstance(rid, bool) or rid <= 0:
        return None
    # TMDB додає в той самий список телешоу та гостьові появи.
    genres = r.get("genre_ids")
    if media == "tv" and isinstance(genres, list) and any(g in (10763, 10764, 10767) for g in genres):
        return None                                    # новини, реаліті, токшоу
    title = r.get("title") or r.get("name") or r.get("original_title") or r.get("original_name")
    if not isinstance(title, str) or not title.strip():
        return None
    date = r.get("release_date") or r.get("first_air_date") or ""
    poster = r.get("poster_path")
    return {"id": rid, "kind": "series" if media == "tv" else "movie", "title": title.strip(),
            "year": _year(date), "date": date,
            "poster": IMG + "w342" + poster if isinstance(poster, str) and poster.startswith("/") else None,
            "rating": r.get("vote_average") or 0, "votes": r.get("vote_count") or 0,
            "role": "", "popularity": r.get("popularity") or 0,
            "anime": is_anime(genres, r.get("original_language"))}


def _newest_first(works) -> list[dict]:
    return sorted(works, key=lambda r: (r["date"] or "0000", r["id"]), reverse=True)


def _directed(crew: list) -> list[dict]:
    """Режисерські роботи (combined_credits.crew): одна назва — один запис. Роль: «Творець», якщо серіал створив;
    інакше в серіалу — скільки серій зняв; у фільму — без ролі."""
    works, creator, eps = {}, set(), {}
    for r in crew:
        w = _person_work(r)
        if not w or r.get("job") not in ("Director", "Series Director", "Creator"):
            continue
        key = (w["kind"], w["id"])
        works.setdefault(key, w)
        if r["job"] == "Creator":
            creator.add(key)
        n = r.get("episode_count")
        if w["kind"] == "series" and isinstance(n, int):
            eps[key] = max(n, eps.get(key, 0))
    for key, w in works.items():
        w["role"] = "Творець" if key in creator else f"Режисура: {_eps(eps[key])}" if eps.get(key) else ""
    return _newest_first(works.values())


async def _fetch_person(c: httpx.AsyncClient, tid: int) -> dict | None:
    x = await _get(c, f"/person/{tid}", language="uk-UA", append_to_response="combined_credits")
    if not x or not x.get("name"):
        return None
    biography = x.get("biography") or ""
    bio_lang = "uk" if biography else ""
    if not biography:
        # При відсутньому перекладі біографії не приховуємо оригінал.
        try:
            en = await _get(c, f"/person/{tid}", language="en-US")
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError):
            en = None
        biography = (en or {}).get("biography") or ""
        bio_lang = "en" if biography else ""
    combined = x.get("combined_credits") or {}
    credits, seen = [], set()
    for r in combined.get("cast") or []:
        w = _person_work(r)
        if not w:
            continue
        genres = r.get("genre_ids")
        role = str(r.get("character") or "").strip()
        if (w["kind"] == "series" or isinstance(genres, list) and 99 in genres) and "(voice)" not in role.lower() and re.match(
                r"^(?:self|herself|himself|themselves|сама себе|сам себе)\b", role, re.I):
            continue
        key = (w["kind"], w["id"])
        if key in seen:
            continue
        seen.add(key)
        credits.append({**w, "role": r.get("character") or ""})
    photo = x.get("profile_path")
    return {"id": tid, "name": x["name"], "photo": IMG + "w342" + photo if isinstance(photo, str) and photo.startswith("/") else None,
            "biography": biography, "biography_language": bio_lang, "birthday": x.get("birthday"),
            "deathday": x.get("deathday"), "place_of_birth": x.get("place_of_birth") or "", "credits": _newest_first(credits),
            "directed": _directed(combined.get("crew") or []), "department": x.get("known_for_department") or ""}


async def person(tid: int) -> dict | None:
    """Профіль і фільмографія людини з TMDB з кешем та резервною мовою."""
    if not kino.TMDB_TOKEN or not isinstance(tid, int) or isinstance(tid, bool) or tid <= 0:
        return None
    return await _cached(f"person:{tid}:4", TTL_SEASON, lambda c: _fetch_person(c, tid))


async def collection(tid: int, with_self: bool = False) -> tuple[list[dict], bool]:
    """Фільми з колекції TMDB за датою виходу (за замовчуванням — без самого tid; with_self — усі частини).
    Повільний сервіс не затримує сторінку."""
    if not kino.TMDB_TOKEN or not isinstance(tid, int) or tid <= 0:
        return [], False

    async def load():
        async def movie_data(c):
            data = await _get(c, f"/movie/{tid}", language="uk-UA")
            if data is None:
                return None
            return {"collection": (data.get("belongs_to_collection") or {}).get("id")}
        movie = await _cached(f"collection-movie:{tid}", TTL_SEASON, movie_data)
        cid = (movie or {}).get("collection")
        if not isinstance(cid, int) or cid <= 0:
            return []

        async def collection_data(c):
            data = await _get(c, f"/collection/{cid}", language="uk-UA")
            if data is None:
                return None
            parts = []
            for r in data.get("parts") or []:
                if not isinstance(r, dict) or not isinstance(r.get("id"), int) or r["id"] <= 0:
                    continue
                title = r.get("title") or r.get("original_title")
                if not isinstance(title, str) or not title.strip():
                    continue
                poster = r.get("poster_path")
                parts.append({"id": r["id"], "title": title.strip(), "year": _year(r.get("release_date")),
                              "date": r.get("release_date") or "",
                              "poster": IMG + "w342" + poster if isinstance(poster, str) and poster.startswith("/") else None})
            parts.sort(key=lambda part: (part["date"] or "9999", part["id"]))
            return {"parts": parts}
        data = await _cached(f"collection:{cid}", TTL_COLLECTION, collection_data)
        return list((data or {}).get("parts", []))

    task = _collection_tasks.get(tid)
    if task is None:
        task = asyncio.create_task(load())
        _collection_tasks[tid] = task
        def done(finished):
            _collection_tasks.pop(tid, None)
            if not finished.cancelled():
                finished.exception()
        task.add_done_callback(done)
    try:
        parts = await asyncio.wait_for(asyncio.shield(task), 2.0)
        return (parts if with_self else [p for p in parts if p.get("id") != tid]), False
    except asyncio.TimeoutError:
        return [], True
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        return [], False


async def with_imdb_rating(info: dict | None) -> dict | None:
    """Оцінка IMDb: з відкритого набору (kino_imdb), а чого там нема — OMDb, якщо є ключ.
    Не затримувати сторінку, якщо зовнішній сервіс повільний."""
    imdb = (info or {}).get("imdb")
    if imdb:
        kino_imdb.remember(info.get("kind"), info.get("id"), imdb)
        hit = kino_imdb.by_imdb([imdb]).get(imdb)
        if hit:
            return {**info, "imdb_rating": hit[0], "imdb_votes": hit[1]}
    if not os.getenv("OMDB_API_KEY", "").strip() or not isinstance(imdb, str) or not re.fullmatch(r"tt[0-9]{1,12}", imdb):
        return info
    task = _omdb_tasks.get(imdb)
    if task is None:
        if len(_omdb_tasks) >= 64:
            return info
        task = asyncio.create_task(_load_imdb_rating(info))
        _omdb_tasks[imdb] = task
        def finished(done):
            _omdb_tasks.pop(imdb, None)
            if not done.cancelled():
                done.exception()  # помилку фонового запиту не виводимо разом з URL ключа
        task.add_done_callback(finished)
    try:
        data = await asyncio.wait_for(asyncio.shield(task), 0.35)
        return {**info, "imdb_rating": data.get("imdb_rating")}
    except asyncio.TimeoutError:
        return {**info, "imdb_pending": True}


async def _load_imdb_rating(info: dict | None) -> dict | None:
    """Додає оцінку IMDb за наявності OMDB_API_KEY; окремий кеш не змінює кеш TMDB."""
    key = os.getenv("OMDB_API_KEY", "").strip()
    imdb = (info or {}).get("imdb")
    if not key or not isinstance(imdb, str) or not re.fullmatch(r"tt[0-9]{1,12}", imdb):
        return info
    cache_key = "omdb:" + imdb
    now = time.time()
    async with _omdb_lock:
        rows = core.db.q("SELECT data, ts FROM kino_tmdb WHERE key=?", (cache_key,))
        if rows and now - rows[0]["ts"] < TTL_IMDB:
            return {**info, "imdb_rating": json.loads(rows[0]["data"]).get("rating")}
        rating = json.loads(rows[0]["data"]).get("rating") if rows else None
        if now < _omdb_retry.get(cache_key, 0):
            return {**info, "imdb_rating": rating}
        # Запас для інших клієнтів того самого безкоштовного ключа.
        budget_key = f"omdb-budget:{int(now // 86400)}"
        budget = core.db.q("SELECT data FROM kino_tmdb WHERE key=?", (budget_key,))
        used = json.loads(budget[0]["data"]).get("n", 0) if budget else 0
        if used >= OMDB_DAILY_LIMIT:
            return {**info, "imdb_rating": rating}
        core.db.x("INSERT OR REPLACE INTO kino_tmdb(key, data, ts) VALUES(?,?,?)",
                  (budget_key, json.dumps({"n": used + 1}), int(now)))
    try:
        # Прямий транспорт не пише URL з ключем у стандартний журнал httpx.
        request = httpx.Request("GET", "https://www.omdbapi.com/", params={"apikey": key, "i": imdb})
        async with _omdb_connections:
            async with httpx.AsyncHTTPTransport(retries=0) as transport:
                response = await asyncio.wait_for(transport.handle_async_request(request), 8)
                try:
                    body = await asyncio.wait_for(response.aread(), 8)
                finally:
                    await response.aclose()
        if response.status_code != 200:
            raise ValueError("OMDb unavailable")
        payload = json.loads(body)
        if payload.get("Response") != "True":
            raise ValueError("OMDb rejected request")
        value = payload.get("imdbRating")
        value = float(value) if value and value != "N/A" else None
        if value is not None and not 0 <= value <= 10:
            value = None
        rating = value
        core.db.x("INSERT OR REPLACE INTO kino_tmdb(key, data, ts) VALUES(?,?,?)",
                  (cache_key, json.dumps({"rating": rating}), int(time.time())))
        _omdb_retry.pop(cache_key, None)
    except (httpx.HTTPError, asyncio.TimeoutError, ValueError, TypeError, KeyError, AttributeError):
        _omdb_retry[cache_key] = time.time() + 3600
    return {**info, "imdb_rating": rating}


def _generic(name: str, n: int) -> bool:
    return not name or name.strip().lower() in (f"епізод {n}", f"серія {n}", f"episode {n}")


async def _fetch_season(c: httpx.AsyncClient, tid: int, s: int) -> dict | None:
    uk = await _get(c, f"/tv/{tid}/season/{s}", language="uk-UA")
    if not uk:
        return None
    en = None
    eps = {}
    for e in uk.get("episodes") or []:
        n = e.get("episode_number")
        name, ov = e.get("name") or "", e.get("overview") or ""
        if _generic(name, n) or not ov:              # не перекладено — беремо англійською
            if en is None:
                en = {x.get("episode_number"): x for x in ((await _get(c, f"/tv/{tid}/season/{s}", language="en-US"))
                                                           or {}).get("episodes") or []}
            ex = en.get(n) or {}
            name = name if not _generic(name, n) else (ex.get("name") or name)
            ov = ov or ex.get("overview") or ""
        eps[str(n)] = {"name": name, "overview": ov[:700], "date": e.get("air_date"),
                       "still": IMG + "w300" + e["still_path"] if e.get("still_path") else None,
                       "rating": round(e.get("vote_average") or 0, 1)}
    return {"eps": eps}


async def season(it, s: int) -> dict:
    if not kino.TMDB_TOKEN or not it["tmdb_id"] or it["kind"] != "series":
        return {}
    d = await _cached(f"tv:{it['tmdb_id']}:s{s}", TTL_SEASON, lambda c: _fetch_season(c, it["tmdb_id"], s))
    return (d or {}).get("eps") or {}


# ─── Автопереклад того, чого нема українською (назви й описи старих серій) ─────────
# MyMemory: безкоштовно й без ключа, але ~5000 символів на день з адреси. Тому опис перекладаємо, коли серію
# відкрили, назви — у фоні, і все кешуємо назавжди (kino_tr): кожен текст перекладається один раз.
core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_tr(src TEXT PRIMARY KEY, uk TEXT, ts INTEGER);
""")
_tr_pause = [0.0]                 # до коли не смикати перекладач (вичерпали ліміт / він лежить)
_tr_busy: set[str] = set()
_tr_sem = asyncio.Semaphore(3)


def needs_tr(text: str | None) -> bool:
    """Текст англійською (латиниця без кирилиці)?"""
    if not text:
        return False
    lat = sum(ch.isascii() and ch.isalpha() for ch in text)
    cyr = sum("\u0400" <= ch <= "\u04ff" for ch in text)
    return lat > 3 and cyr == 0


def tr_cached(texts: list[str]) -> dict[str, str]:
    texts = [t for t in set(texts) if t]
    if not texts:
        return {}
    out = {}
    for i in range(0, len(texts), 400):
        part = texts[i:i + 400]
        rows = core.db.q("SELECT src, uk FROM kino_tr WHERE src IN (%s)" % ",".join("?" * len(part)), tuple(part))
        out.update({r["src"]: r["uk"] for r in rows})
    return out


async def _tr_one(c: httpx.AsyncClient, text: str) -> str | None:
    if time.time() < _tr_pause[0] or text in _tr_busy:
        return None
    _tr_busy.add(text)
    try:
        async with _tr_sem:
            r = await c.get("https://api.mymemory.translated.net/get",
                            params={"q": text[:480], "langpair": "en|uk"}, timeout=10)
            d = r.json()
        if r.status_code == 429 or d.get("quotaFinished") or d.get("responseStatus") not in (200, "200"):
            _tr_pause[0] = time.time() + 3600
            return None
        uk = ((d.get("responseData") or {}).get("translatedText") or "").strip()
        if not uk or uk.upper() == uk and len(uk) > 20 or "MYMEMORY WARNING" in uk.upper():
            _tr_pause[0] = time.time() + 3600
            return None
        core.db.x("INSERT OR REPLACE INTO kino_tr(src, uk, ts) VALUES(?,?,?)", (text, uk, int(time.time())))
        return uk
    except (httpx.HTTPError, ValueError):
        _tr_pause[0] = time.time() + 600
        return None
    finally:
        _tr_busy.discard(text)


async def tr_now(texts: list[str], timeout: float = 6) -> dict[str, str]:
    """Перекласти зараз (з кешу або запитом), чекаючи не довше timeout. → {оригінал: переклад}."""
    have = tr_cached(texts)
    missing = [t for t in set(texts) if t and t not in have and needs_tr(t)]
    if missing and time.time() >= _tr_pause[0]:
        async def run():
            async with httpx.AsyncClient() as c:
                return await asyncio.gather(*(_tr_one(c, t) for t in missing))
        try:
            got = await asyncio.wait_for(asyncio.shield(asyncio.ensure_future(run())), timeout)
            have.update({t: u for t, u in zip(missing, got) if u})
        except asyncio.TimeoutError:
            pass                                 # доперекладеться у фоні й буде в кеші наступного разу
    return have


_bg: set = set()


def tr_later(texts: list[str]) -> None:
    """Перекласти у фоні (назви серій), не затримуючи сторінку."""
    missing = [t for t in set(texts) if t and needs_tr(t)]
    missing = [t for t in missing if t not in tr_cached(missing)]
    if not missing or time.time() < _tr_pause[0]:
        return

    async def run():
        async with httpx.AsyncClient() as c:
            for t in missing[:40]:
                if await _tr_one(c, t) is None and time.time() < _tr_pause[0]:
                    break
    task = asyncio.ensure_future(run())
    _bg.add(task)
    task.add_done_callback(_bg.discard)


# ─── HTML ───────────────────────────────────────────────────────────────────

def date_ua(d: str | None) -> str:
    try:
        x = dt.date.fromisoformat(d or "")
    except ValueError:
        return ""
    return f"{x.day} {MONTHS[x.month - 1]}" + ("" if x.year == dt.date.today().year else f" {x.year}")


def _dominant(data: bytes) -> str:
    """Головний колір постера, притемнений так, щоб на ньому добре читався білий текст (як на TMDB)."""
    import colorsys
    import io

    from PIL import Image
    im = Image.open(io.BytesIO(data)).convert("RGB")
    im.thumbnail((64, 64))
    q = im.quantize(colors=6, method=Image.Quantize.MEDIANCUT)
    pal = q.getpalette()
    best, score = (40, 40, 40), -1.0
    for count, idx in q.getcolors():
        r, g, b = pal[idx * 3: idx * 3 + 3]
        h, l, sat = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
        sc = count * (0.25 + sat) * (0.3 if l < 0.08 or l > 0.92 else 1)   # не чорне й не біле
        if sc > score:
            best, score = (r, g, b), sc
    h, l, sat = colorsys.rgb_to_hls(*(x / 255 for x in best))
    r, g, b = colorsys.hls_to_rgb(h, min(l, 0.24), min(sat, 0.55))
    return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


async def tint(url: str | None) -> str:
    if not url or not url.startswith(IMG):
        return "#24221f"
    small = url.replace("/w342/", "/w185/").replace("/w1280/", "/w300/")

    async def fetch(c: httpx.AsyncClient):
        r = await c.get(small, timeout=10)
        r.raise_for_status()
        return {"c": await asyncio.to_thread(_dominant, r.content)}
    try:
        d = await _cached("tint:" + small, 365 * 86400, fetch)
    except Exception:  # noqa: BLE001 — без кольору теж гарно
        d = None
    return (d or {}).get("c") or "#24221f"


def length_text(minutes: int, sp: str = " ") -> str:
    """«2 год 16 хв» чи «45 хв»; sp — чим відділяти (нерозривний пробіл не дає тривалості перенестися посередині)."""
    h, m = divmod(int(minutes), 60)
    return f"{h}{sp}год{sp}{m}{sp}хв" if h else f"{m}{sp}хв"


def _facts_parts(tm: dict, sp: str = " ") -> tuple[list[str], list[str]]:
    """Рядок під назвою: оцінка · вік · жанри · тривалість (перший список) і посилання на IMDb та TMDB (другий).
    Оцінка — IMDb; коли її не знаємо — TMDB («TMDB 7,8»)."""
    bits = []
    if tm.get("imdb_rating") is not None:
        r = f'{tm["imdb_rating"]:.1f}'.replace(".", ",")
        bits.append(f'<span class="k-rate" title="Оцінка на IMDb">IMDb{sp}{r}</span>')
    elif tm.get("rating") and tm.get("votes", 0) >= 20:
        r = f'{tm["rating"]:.1f}'.replace(".", ",")
        bits.append(f'<span class="k-rate" title="Оцінка на TMDB, {tm["votes"]} голосів">TMDB{sp}{r}</span>')
    if tm.get("cert"):
        bits.append(f'<span class="k-cert" title="Вікове обмеження">{esc(tm["cert"])}</span>')
    if tm.get("genres"):
        bits.append(esc(", ".join(tm["genres"][:3]).lower()))
    if tm.get("runtime"):
        bits.append(length_text(tm["runtime"], sp) + (f"{sp}серія" if tm["kind"] == "series" else ""))
    links = []
    if tm.get("imdb"):
        links.append(f'<a href="https://www.imdb.com/title/{esc(tm["imdb"])}/" target="_blank" rel="noopener noreferrer" aria-label="IMDb (нова вкладка)">IMDb ↗</a>')
    links.append(f'<a href="https://www.themoviedb.org/{"tv" if tm["kind"] == "series" else "movie"}/{tm["id"]}" '
                 'target="_blank" rel="noopener noreferrer" aria-label="TMDB (нова вкладка)">TMDB ↗</a>')
    return bits, links


def facts(tm: dict | None) -> str:
    """Рядок під назвою: ★ рейтинг · жанри · тривалість · вік + посилання на IMDb і TMDB (сторінка роздачі й ТВ)."""
    if not tm:
        return ""
    bits, links = _facts_parts(tm)
    tag = f'<p class="k-tagline">«{esc(tm["tagline"])}»</p>' if tm.get("tagline") else ""
    pending = imdb_placeholder(tm)
    return (f'{tag}<p class="k-facts">{" · ".join(bits)}{pending}</p>'
            f'<p class="k-ext small">{" · ".join(links)}</p>')


def facts_film(tm: dict | None, quiet: list[str], *, year: int | None = None, seconds: float = 0,
               nobreak: bool = False) -> str:
    """Банер сторінки фільму (сайт): два рядки — «★ 7,8 · 16+ · жанри · 2 год 16 хв» і тихо «1080p · IMDb ↗ · TMDB ↗».
    Гасло звідси переїхало у вкладку «Про фільм». quiet — уже готові (екрановані) шматки перед посиланнями.
    Сторінка фільму, що в кінозалі, ще дає: year — рік, першим у рядку під назвою; seconds — тривалість файлу, її
    показуємо, коли TMDB тривалості не знає; nobreak — тривалість не переноситься посередині. Без них вихід як був."""
    sp = "\u00a0" if nobreak else " "
    first = [str(year)] if year else []
    length = [length_text(round(seconds / 60), sp)] if seconds >= 60 and not (tm or {}).get("runtime") else []
    if not tm:
        bits = first + list(quiet) + length
        return f'<p class="kn-meta2">{" · ".join(bits)}</p>' if bits else ""
    bits, links = _facts_parts(tm, sp)
    links = [l_.replace("<a ", '<a class="kn-ext" ', 1) for l_ in links]
    return (f'<p class="kn-f1">{" · ".join(first + bits)}{imdb_placeholder(tm)}</p>'
            f'<p class="kn-meta2">{" · ".join(list(quiet) + length + links)}</p>')


def imdb_placeholder(tm: dict | None) -> str:
    """Позначка для оновлення оцінки, коли фоновий запит завершиться."""
    if not tm or not tm.get("imdb_pending") or not re.fullmatch(r"tt[0-9]{1,12}", tm.get("imdb") or ""):
        return ""
    return f'<span data-imdb-rating="{tm["imdb"]}" hidden></span>'


def next_air(tm: dict | None) -> str:
    if not tm or tm.get("kind") != "series":
        return ""
    nx = tm.get("next")
    if nx and nx.get("date"):
        when = date_ua(nx["date"])
        ep = f"S{nx['s']:02d}E{nx['e']:02d}" if nx.get("s") and nx.get("e") else "Нова серія"
        nm = f" «{esc(nx['name'])}»" if nx.get("name") and not _generic(nx["name"], nx.get("e") or 0) else ""
        return f'<p class="k-next">📅 <b>{ep}</b>{nm} виходить <b>{when}</b></p>'
    if tm.get("status") in ("Ended", "Canceled"):
        return f'<p class="k-next muted">🏁 Серіал {"завершено" if tm["status"] == "Ended" else "закрили"}' + (
            f' · {tm["seasons"]} сезонів' if tm.get("seasons") else "") + "</p>"
    return ""


AUTO_NOTE = '<p class="muted small">🌐 автопереклад з англійської</p>'


def episode_block(ep: dict | None, label: str, watched: bool, auto: bool = False) -> str:
    """Поточна серія: кадр, назва, опис (схований під спойлер, поки не подивився)."""
    if not ep:
        return ""
    still = f'<img class="k-still" src="{esc(ep["still"])}" alt="" loading="lazy" decoding="async">' if ep.get("still") else ""
    when = f' · вийшла {date_ua(ep["date"])}' if ep.get("date") else ""
    ov = ""
    if ep.get("overview"):
        ov = (f'<details class="k-spoil"{" open" if watched else ""}><summary>Про що серія'
              f'{"" if watched else " — спойлер, натисни"}</summary><p class="small">{esc(ep["overview"])}</p>'
              f'{AUTO_NOTE if auto else ""}</details>')
    return (f'<section class="card k-ep">{still}<div><h2>{esc(label)} · {esc(ep.get("name") or "")}</h2>'
            f'<p class="muted small">{"★ " + str(ep["rating"]).replace(".", ",") if ep.get("rating") else ""}{when}</p>'
            f'{ov}</div></section>')


def trailer(tm: dict | None) -> str:
    if not tm or not tm.get("trailer"):
        return ""
    import kinonew                                      # тут, а не вгорі: kinonew сам імпортує цей модуль
    return (f'<section class="card k-trailer"><h2>Трейлер</h2>'
            f'<button type="button" class="k-tr" id="ktrailer" data-yt="{esc(tm["trailer"])}">'
            f'{kinonew.TRAILER_SPAN}</button>'
            f'<p class="muted small">Відкриється тут же, з YouTube.</p></section>')


def cast(tm: dict | None) -> str:
    if not tm or not tm.get("cast"):
        return ""
    li = []
    for p in tm["cast"]:
        ph = (f'<img src="{esc(p["photo"])}" alt="" loading="lazy" decoding="async">' if p.get("photo")
              else '<span class="k-noface" aria-hidden="true">👤</span>')
        eps = f'<span class="k-ceps">{_eps(p["eps"])}</span>' if p.get("eps") else ""
        pid = p.get("id")
        content = f'{ph}<div><b>{esc(p["name"] or "")}</b><span>{esc(p["role"])}</span>{eps}</div>'
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            content = f'<a href="/kino/person/{pid}">{content}</a>'
        li.append(f'<li>{content}</li>')
    series = tm.get("kind") == "series"
    url = f'https://www.themoviedb.org/{"tv" if series else "movie"}/{tm["id"]}/cast?language=uk'
    return (f'<section class="card"><h2>Акторський склад {"серіалу" if series else "фільму"}</h2>'
            f'<ul class="k-cast">{"".join(li)}</ul>'
            f'<p class="k-castall"><a href="{esc(url)}" target="_blank" rel="noopener noreferrer">'
            f'Уся знімальна група й акторський склад ↗</a></p></section>')


def similar(tm: dict | None, ours: dict[int, int]) -> str:
    """«Схоже на це»: якщо вже є в кінозалі — дивимось у нас, інакше — наша сторінка фільму (/kino/t/…)."""
    if not tm or not tm.get("similar"):
        return ""
    li = []
    for r in tm["similar"]:
        name = esc(r["title"]) + (f" ({r['year']})" if r.get("year") else "")
        if r["id"] in ours:
            href, attrs, badge = f"/kino/{ours[r['id']]}", "", '<span class="k-have">▶ є в кінозалі</span>'
        else:
            href = f"/kino/t/{'series' if r['kind'] == 'series' else 'movie'}/{r['id']}"   # наша сторінка, не TMDB
            attrs, badge = "", ""
        li.append(f'<li><a href="{esc(href)}"{attrs}><img src="{esc(r["poster"])}" alt="" loading="lazy" decoding="async">'
                  f'<span>{name}</span>{badge}</a></li>')
    return f'<section class="card"><h2>Схоже на це</h2><ul class="k-sim">{"".join(li)}</ul></section>'


async def _cached_with(c: httpx.AsyncClient, key: str, ttl: int, fetch) -> dict | None:
    """Як _cached, але з готовим клієнтом (один на всю добірку замість нового на кожен запит)."""
    row = core.db.q("SELECT data, ts FROM kino_tmdb WHERE key=?", (key,))
    if row and time.time() - row[0]["ts"] < ttl:
        return json.loads(row[0]["data"])
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        row = core.db.q("SELECT data, ts FROM kino_tmdb WHERE key=?", (key,))
        if row and time.time() - row[0]["ts"] < ttl:
            return json.loads(row[0]["data"])
        try:
            data = await asyncio.wait_for(fetch(c), 12)
        except (httpx.HTTPError, asyncio.TimeoutError, ValueError, KeyError, TypeError):
            data = None
        if data is None:
            return json.loads(row[0]["data"]) if row else None
        core.db.x("INSERT OR REPLACE INTO kino_tmdb(key, data, ts) VALUES(?,?,?)",
                  (key, json.dumps(data, ensure_ascii=False), int(time.time())))
        return data
