"""Оцінки IMDb з відкритого некомерційного набору title.ratings.tsv.gz.

Набір (≈1,6 млн рядків) раз на добу качає фонова задача сайту й складає в окрему data/kino-imdb.db
(у пам'яті його не тримаємо). Коди IMDb для фільмів і серіалів беремо з TMDB external_ids теж у фоні й
запамʼятовуємо в основній базі: сторінка ніколи не чекає на мережу — поки коду чи набору нема, лишається оцінка TMDB.
Вимкнути обидві фонові задачі: KINO_IMDB=0.
"""
from __future__ import annotations

import asyncio
import gzip
import os
import re
import sqlite3
import time
from pathlib import Path

import httpx

import kino
from web import core

URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
HEADER = "tconst\taverageRating\tnumVotes"
MIN_ROWS = 500_000                  # менше — це обрізаний чи чужий файл: лишаємо попередні дані
MAX_BYTES = 200 * 1024 * 1024       # зараз архів ≈8 МБ
REFRESH = 86400                     # не частіше ніж раз на добу
RETRY = 6 * 3600                    # після невдачі
START_DELAY = 60                    # не заважаємо старту сайту (і коротким тестам)
ID_PAUSE = 0.3                      # ≈3 запити TMDB на секунду
ID_EMPTY_TTL = 14 * 86400           # TMDB ще не знає коду — перепитаємо пізніше
QUEUE_MAX = 2000

core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_imdb_ids(kind TEXT, tmdb_id INTEGER, imdb TEXT, ts INTEGER, PRIMARY KEY(kind, tmdb_id));
CREATE TABLE IF NOT EXISTS kino_imdb_state(k TEXT PRIMARY KEY, v REAL);
""")

_want: dict[tuple[str, int], None] = {}        # черга на коди IMDb (dict — щоб без повторів і по порядку)
_skip: dict[tuple[str, int], float] = {}       # TMDB не відповів — не смикаємо до цього часу
_tasks: list[asyncio.Task] = []


def db_path() -> str | None:
    main = getattr(core, "DB_PATH", None)
    return os.path.join(os.path.dirname(os.path.abspath(main)), "kino-imdb.db") if main else None


def _num(imdb) -> int | None:
    return int(imdb[2:]) if isinstance(imdb, str) and re.fullmatch(r"tt[0-9]{1,12}", imdb) else None


def by_imdb(codes) -> dict[str, tuple[float, int]]:
    """{«tt0111161»: (9.3, 2900000)} для тих кодів, що є в наборі."""
    nums = {n: c for c in codes if (n := _num(c)) is not None}
    path = db_path()
    if not nums or not path or not os.path.exists(path):
        return {}
    out, keys = {}, list(nums)
    try:
        # зʼєднання на один запит: файл раз на добу підміняється цілим
        c = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            for i in range(0, len(keys), 500):
                part = keys[i:i + 500]
                for n, r, v in c.execute("SELECT id, rating, votes FROM r WHERE id IN (%s)" % ",".join("?" * len(part)), part):
                    out[nums[n]] = (r / 10, v)
        finally:
            c.close()
    except sqlite3.Error as e:
        core.log.warning("kino imdb: база оцінок не читається: %s", e)
    return out


def remember(kind: str, tid: int, imdb: str | None) -> None:
    if kind not in ("movie", "series") or not isinstance(tid, int) or tid <= 0 or _num(imdb) is None:
        return
    row = core.db.q("SELECT imdb FROM kino_imdb_ids WHERE kind=? AND tmdb_id=?", (kind, tid))
    if not row or row[0]["imdb"] != imdb:
        core.db.x("INSERT OR REPLACE INTO kino_imdb_ids(kind, tmdb_id, imdb, ts) VALUES(?,?,?,?)",
                  (kind, tid, imdb, int(time.time())))


def lookup(pairs) -> dict[tuple[str, int], tuple[float, int]]:
    """{(kind, tmdb_id): (оцінка, голоси)}. Чого коду ще не знаємо — стає в чергу до фонової задачі."""
    pairs = {(k, t) for k, t in pairs if k in ("movie", "series") and isinstance(t, int) and t > 0}
    if not pairs:
        return {}
    known: dict[tuple[str, int], str] = {}
    now = time.time()
    ids = sorted({t for _, t in pairs})
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in core.db.q("SELECT kind, tmdb_id, imdb, ts FROM kino_imdb_ids WHERE kind IN ('movie','series') AND tmdb_id IN (%s)"
                           % ",".join("?" * len(part)), tuple(part)):
            if r["imdb"] or now - r["ts"] < ID_EMPTY_TTL:
                known[(r["kind"], r["tmdb_id"])] = r["imdb"]
    for key in pairs - known.keys():
        if len(_want) < QUEUE_MAX and _skip.get(key, 0) <= now:
            _want[key] = None
    found = by_imdb(known.values())
    return {key: found[c] for key, c in known.items() if key in pairs and c in found}


def apply(items: list[dict], id_key: str = "id") -> list[dict]:
    """Копії записів карток, де відома оцінка IMDb: rating і votes — від IMDb, imdb=True. Решта без змін."""
    found = lookup((x.get("kind"), x.get(id_key)) for x in items)
    out = []
    for x in items:
        hit = found.get((x.get("kind"), x.get(id_key)))
        out.append({**x, "rating": hit[0], "votes": hit[1], "imdb": True} if hit else x)
    return out


# ─── Набір оцінок ───────────────────────────────────────────────────────────

def _rows(f):
    if f.readline().rstrip("\r\n") != HEADER:
        raise ValueError("несподіваний заголовок набору IMDb")
    for line in f:
        parts = line.rstrip("\r\n").split("\t")
        try:
            yield int(parts[0][2:]), round(float(parts[1]) * 10), int(parts[2])
        except (ValueError, IndexError):
            continue


def build(archive: str, path: str) -> int:
    """tsv.gz → нова база поруч → атомарна підміна. Будь-яка помилка лишає попередню базу. Працює в потоці."""
    new = path + ".new"
    if os.path.exists(new):
        os.remove(new)
    try:
        c = sqlite3.connect(new)
        try:
            c.execute("PRAGMA journal_mode=OFF")
            c.execute("PRAGMA synchronous=OFF")          # обірветься — .new однаково викидаємо
            c.execute("CREATE TABLE r(id INTEGER PRIMARY KEY, rating INTEGER, votes INTEGER)")
            with gzip.open(archive, "rt", encoding="utf-8", newline="") as f:
                c.executemany("INSERT OR REPLACE INTO r VALUES(?,?,?)", _rows(f))
            n = c.execute("SELECT COUNT(*) FROM r").fetchone()[0]
            c.commit()
        finally:
            c.close()
        if n < MIN_ROWS:
            raise ValueError(f"замало рядків у наборі IMDb: {n}")
        with open(new, "rb+") as f:
            os.fsync(f.fileno())
        os.replace(new, path)
        return n
    finally:
        if os.path.exists(new):
            os.remove(new)


async def _download(c: httpx.AsyncClient, dest: str) -> None:
    size = 0
    async with c.stream("GET", URL, timeout=30) as r:
        if r.status_code != 200:
            raise ValueError(f"IMDb відповів {r.status_code}")
        with open(dest, "wb") as f:
            async for chunk in r.aiter_raw():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("набір IMDb завеликий")
                f.write(chunk)


def _state(k: str) -> float:
    row = core.db.q("SELECT v FROM kino_imdb_state WHERE k=?", (k,))
    return row[0]["v"] if row else 0.0


def due(now: float) -> bool:
    path = db_path()
    if not path or now - _state("try") < RETRY:
        return False
    return not os.path.exists(path) or now - _state("ok") >= REFRESH


async def refresh() -> int:
    path = db_path()
    part = path + ".gz.part"
    core.db.x("INSERT OR REPLACE INTO kino_imdb_state(k, v) VALUES('try', ?)", (time.time(),))
    try:
        async with httpx.AsyncClient() as c:
            await asyncio.wait_for(_download(c, part), 600)
        n = await asyncio.to_thread(build, part, path)
    finally:
        if os.path.exists(part):
            os.remove(part)
    core.db.x("INSERT OR REPLACE INTO kino_imdb_state(k, v) VALUES('ok', ?)", (time.time(),))
    return n


# ─── Коди IMDb з TMDB ───────────────────────────────────────────────────────

async def resolve(c: httpx.AsyncClient, kind: str, tid: int) -> bool:
    """Дізнатись і запамʼятати код IMDb (порожній — у TMDB його нема). False — TMDB не відповів."""
    r = await c.get(f"https://api.themoviedb.org/3/{'tv' if kind == 'series' else 'movie'}/{tid}/external_ids",
                    headers={"Authorization": f"Bearer {kino.TMDB_TOKEN}"}, timeout=10)
    if r.status_code not in (200, 404):
        return False
    code = r.json().get("imdb_id") if r.status_code == 200 else None
    core.db.x("INSERT OR REPLACE INTO kino_imdb_ids(kind, tmdb_id, imdb, ts) VALUES(?,?,?,?)",
              (kind, tid, code if _num(code) is not None else "", int(time.time())))
    return True


async def _resolve_next(c: httpx.AsyncClient) -> None:
    key = next(iter(_want))
    ok = False
    try:
        ok = await resolve(c, *key)
    except Exception as e:  # noqa: BLE001 — фонова задача не має вмирати
        core.log.warning("kino imdb: код для %s/%s не взято: %s", *key, type(e).__name__)
    finally:
        _want.pop(key, None)
        if not ok:
            _skip[key] = time.time() + 3600


async def _resolve_loop() -> None:
    async with httpx.AsyncClient() as c:
        while True:
            if not _want or not kino.TMDB_TOKEN:
                await asyncio.sleep(2)
                continue
            await _resolve_next(c)
            await asyncio.sleep(ID_PAUSE)


async def _refresh_loop() -> None:
    await asyncio.sleep(START_DELAY)
    while True:
        try:
            if due(time.time()):
                core.log.info("kino imdb: набір оновлено, %d оцінок", await refresh())
        except Exception as e:  # noqa: BLE001 — мережа, диск, зіпсований файл: лишаються попередні дані
            core.log.warning("kino imdb: набір не оновлено: %s: %s", type(e).__name__, e)
        await asyncio.sleep(3600)


async def _startup() -> None:
    if os.getenv("KINO_IMDB", "1") == "0" or any(not t.done() for t in _tasks):
        return
    loop = asyncio.get_running_loop()
    _tasks[:] = [loop.create_task(_refresh_loop()), loop.create_task(_resolve_loop())]


async def _shutdown() -> None:
    for t in _tasks:
        t.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)
    _tasks.clear()


def install(app) -> None:
    try:
        app.router.on_startup.append(_startup)
        app.router.on_shutdown.append(_shutdown)
    except AttributeError:
        app.add_event_handler("startup", _startup)
        app.add_event_handler("shutdown", _shutdown)
