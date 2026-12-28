"""Рекомендації кінозалу й «Мій список».

Рекомендації: беремо те, що клубу (або тобі) сподобалось — оцінки ⭐ і перегляди — і збираємо «рекомендоване»
TMDB для цих фільмів і серіалів. Чого ще нема в кінозалі — шукаємо на Толоці з українською озвучкою.
Спільне для бота (щотижнева добірка в Discord) і сайту (/kino/recs): лише база, TMDB і Jackett, без web.

«Мій список» (kino_later): стан фільму (kino_avail — чи є роздача з українською), кого повідомити (wait),
і «Усіх» — мій список, відкриті списки й записи, перенесені з колишнього «Бажаного» (shared).
"""
from __future__ import annotations

import json
import sqlite3
import time

import httpx

import kino

API = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/"
TTL_TMDB = 24 * 3600
MIN_YEAR = {"series": 1990, "movie": 1980}  # старіше не радимо

SCHEMA = """
CREATE TABLE IF NOT EXISTS kino_recs(guild_id INTEGER, kind TEXT, tmdb_id INTEGER, title TEXT, original TEXT,
    year INTEGER, poster TEXT, rating REAL, score REAL, because TEXT, rel TEXT, ts INTEGER,
    PRIMARY KEY(guild_id, kind, tmdb_id));
CREATE TABLE IF NOT EXISTS kino_later(uid INTEGER, key TEXT, item_id INTEGER, kind TEXT, tmdb_id INTEGER,
    title TEXT, year INTEGER, poster TEXT, ts INTEGER, PRIMARY KEY(uid, key));
CREATE TABLE IF NOT EXISTS kino_recs_post(guild_id INTEGER PRIMARY KEY, ts INTEGER);
CREATE TABLE IF NOT EXISTS kino_avail(key TEXT PRIMARY KEY, state TEXT, checked_ts INTEGER, found_ts INTEGER);
"""
# Колонки «Мого списку», додані пізніше: wait — написати в ЛС, коли зʼявиться; shared — видно в «Усіх», навіть якщо
# список власника закритий (перенесене з «Бажаного», воно й було спільним); notified — коли вже написали.
LATER_COLUMNS = ("wait", "shared", "notified")

_cache: dict[tuple[str, int], tuple[float, list]] = {}


def init(db) -> None:
    db.c.executescript(SCHEMA)
    have = {r[1] for r in db.c.execute("PRAGMA table_info(kino_later)").fetchall()}
    for col in LATER_COLUMNS:
        if col not in have:
            try:
                db.c.execute(f"ALTER TABLE kino_later ADD COLUMN {col} INTEGER DEFAULT 0")
            except sqlite3.OperationalError as e:        # бот і сайт стартують разом: другий бачить уже додану
                if "duplicate column" not in str(e).lower():
                    raise


# ─── Що нам подобається ─────────────────────────────────────────────────────

def seeds(db, gid: int, uid: int | None = None) -> list[dict]:
    """Фільми й серіали кінозалу з вагою «наскільки сподобалось»: середня оцінка (1–10) мінус 5,5;
    без оцінок — переглянуте (≥ 2 глядачі для клубу або сам(-а) для себе) з вагою 1."""
    items = {r["id"]: r for r in db.q("SELECT * FROM kino_items WHERE guild_id=? AND tmdb_id IS NOT NULL "
                                       "AND state NOT IN ('error')", (gid,))}
    by_tmdb: dict[tuple[str, int], dict] = {}
    q = "SELECT item_id, AVG(score) AS a, COUNT(*) AS n FROM kino_rate" + (" WHERE uid=?" if uid else "") + " GROUP BY item_id"
    rated = {r["item_id"]: r["a"] for r in db.q(q, (uid,) if uid else ())}
    q = ("SELECT item_id, COUNT(DISTINCT uid) AS n FROM kino_watch WHERE (pos>300 OR dur<600)"
         + (" AND uid=?" if uid else "") + " GROUP BY item_id")
    watched = {r["item_id"]: r["n"] for r in db.q(q, (uid,) if uid else ())}
    for iid, it in items.items():
        if iid in rated:
            w = rated[iid] - 5.5
        elif watched.get(iid, 0) >= (1 if uid else 2):
            w = 1.0
        else:
            continue
        key = (it["kind"] or "movie", it["tmdb_id"])
        cur = by_tmdb.get(key)
        if w > 0 and (not cur or w > cur["w"]):
            by_tmdb[key] = {"kind": key[0], "tmdb_id": key[1], "title": it["title"], "w": w}
    return sorted(by_tmdb.values(), key=lambda s: -s["w"])[:15]


async def tmdb_recs(kind: str, tid: int, c: httpx.AsyncClient) -> list[dict]:
    """«Рекомендоване» TMDB для одного фільму чи серіалу (кеш на добу)."""
    hit = _cache.get((kind, tid))
    if hit and time.time() - hit[0] < TTL_TMDB:
        return hit[1]
    path = f"/{'tv' if kind == 'series' else 'movie'}/{tid}/recommendations"
    try:
        r = await c.get(API + path, params={"language": "uk-UA"}, timeout=12,
                        headers={"Authorization": f"Bearer {kino.TMDB_TOKEN}"})
        res = (r.json().get("results") or []) if r.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        res = []
    out = []
    for x in res:
        if not x.get("poster_path") or (x.get("vote_count") or 0) < 30:
            continue
        date = x.get("release_date") or x.get("first_air_date") or ""
        out.append({"kind": "series" if (x.get("media_type") or ("tv" if kind == "series" else "movie")) == "tv" else "movie",
                    "tmdb_id": x["id"], "title": (x.get("title") or x.get("name") or "").strip(),
                    "original": (x.get("original_title") or x.get("original_name") or "").strip(),
                    "year": int(date[:4]) if date[:4].isdigit() else None,
                    "poster": IMG + "w342" + x["poster_path"], "rating": round(x.get("vote_average") or 0, 1)})
    _cache[(kind, tid)] = (time.time(), out)
    return out


async def candidates(db, gid: int, uid: int | None = None, limit: int = 24) -> list[dict]:
    """Що порадити: «рекомендоване» TMDB для всього, що сподобалось, з балами. Без того, що вже є в кінозалі."""
    have = {(r["kind"] or "movie", r["tmdb_id"]) for r in db.q(
        "SELECT kind, tmdb_id FROM kino_items WHERE guild_id=? AND tmdb_id IS NOT NULL AND state!='removed'", (gid,))}
    pool: dict[tuple[str, int], dict] = {}
    async with httpx.AsyncClient() as c:
        for s in seeds(db, gid, uid):
            for i, r in enumerate(await tmdb_recs(s["kind"], s["tmdb_id"], c)):
                key = (r["kind"], r["tmdb_id"])
                if key in have or not r["year"] or r["year"] < MIN_YEAR[r["kind"]]:
                    continue
                p = pool.setdefault(key, {**r, "score": 0.0, "because": []})
                p["score"] += s["w"] * (1 - i / 25)
                if s["title"] not in p["because"]:
                    p["because"].append(s["title"])
    for p in pool.values():
        p["score"] += max(0.0, p["rating"] - 6) * 0.4 + 0.3 * (len(p["because"]) - 1)
    return sorted(pool.values(), key=lambda p: -p["score"])[:limit]


# ─── Чи є на Толоці з українською ───────────────────────────────────────────

async def best_release(p: dict, c: httpx.AsyncClient) -> dict | None:
    """Найкраща роздача з українською для рекомендації (або None)."""
    found: dict[str, kino.Release] = {}
    for q in dict.fromkeys(x for x in (p["title"], p["original"]) if x):
        try:
            for r in await kino.search(q, c, p["year"]):
                found.setdefault(r.title, r)
        except (kino.KinoError, httpx.HTTPError, ValueError):
            continue
    rels = [r for r in found.values() if r.ukr and r.seeders > 0 and not r.too_big_res and not r.is3d
            and (r.series if p["kind"] == "series" else not r.series)
            and (not p["year"] or not r.year or abs(r.year - p["year"]) <= 1 or r.series)]
    if not rels:
        return None
    best = max(rels, key=lambda r: r.score)
    await kino.fetch_voices([best], c, 1)
    return {"title": best.title, "link": best.link, "details": best.details, "size": best.size,
            "seeders": best.seeders, "tags": " · ".join(t for t in kino.tags_for(best) if not t.startswith("?")), "voices": best.voices}


async def refresh(db, gid: int, check: int = 14) -> int:
    """Перерахувати рекомендації клубу й перевірити перші `check` на Толоці. → скільки знайшлось з українською."""
    cands = await candidates(db, gid, None, 30)
    now = int(time.time())
    found = 0
    async with httpx.AsyncClient() as c:
        for i, p in enumerate(cands):
            rel = await best_release(p, c) if i < check else None
            found += bool(rel)
            p["rel"] = rel
    db.x("DELETE FROM kino_recs WHERE guild_id=?", (gid,))
    for p in cands:
        db.x("INSERT OR REPLACE INTO kino_recs(guild_id, kind, tmdb_id, title, original, year, poster, rating, score,"
             " because, rel, ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
             (gid, p["kind"], p["tmdb_id"], p["title"], p["original"], p["year"], p["poster"], p["rating"],
              round(p["score"], 3), json.dumps(p["because"][:3], ensure_ascii=False),
              json.dumps(p["rel"], ensure_ascii=False) if p["rel"] else None, now))
    return found


def club(db, gid: int) -> list:
    return db.q("SELECT * FROM kino_recs WHERE guild_id=? ORDER BY (rel IS NULL), score DESC", (gid,))


def last_refresh(db, gid: int) -> int:
    r = db.q("SELECT MAX(ts) AS t FROM kino_recs WHERE guild_id=?", (gid,))
    return (r[0]["t"] or 0) if r else 0


# ─── Мій список ─────────────────────────────────────────────────────────────
# Один фільм може бути під різними ключами: «movie:603» (зі сторінки TMDB), «k12» (з кінозалу), «w:5» (перенесене
# з «Бажаного», ще без TMDB). Тому фільм упізнаємо за film_id — ним групуємо й за ним лежить наявність (kino_avail).

def later_key(item_id: int | None, kind: str | None, tmdb_id: int | None) -> str:
    return f"k{item_id}" if item_id else f"{kind}:{tmdb_id}"


def film_id(key: str, kind: str | None, tmdb_id: int | None) -> str:
    return f"{kind or 'movie'}:{tmdb_id}" if tmdb_id else key


def later_find(db, uid: int, key: str, kind: str | None = None, tmdb_id: int | None = None) -> list:
    """Мої записи про цей фільм: за ключем або тим самим фільмом TMDB (додано зі сторінки TMDB, а тепер він уже
    в кінозалі — це той самий запис)."""
    if not tmdb_id:
        r = db.q("SELECT kind, tmdb_id FROM kino_later WHERE uid=? AND key=?", (uid, key))
        if r:
            kind, tmdb_id = r[0]["kind"], r[0]["tmdb_id"]
    if tmdb_id:
        return db.q("SELECT * FROM kino_later WHERE uid=? AND (key=? OR (tmdb_id=? AND COALESCE(kind,'movie')=?))",
                    (uid, key, tmdb_id, kind or "movie"))
    return db.q("SELECT * FROM kino_later WHERE uid=? AND key=?", (uid, key))


def later_add(db, uid: int, key: str, row: dict, wait: bool = False, shared: bool = False) -> bool:
    """Додати у список, якщо фільму там ще нема; wait — написати в ЛС, коли зʼявиться; shared — видно в «Усіх», навіть
    якщо список закритий («+ мені теж»: як голос у колишньому «Бажаному»). → чи додано тепер."""
    mine = later_find(db, uid, key, row.get("kind"), row.get("tmdb_id"))
    if mine:
        if wait:
            for r in mine:
                db.x("UPDATE kino_later SET wait=1, notified=0 WHERE uid=? AND key=?", (uid, r["key"]))
        return False
    db.x("INSERT OR REPLACE INTO kino_later(uid, key, item_id, kind, tmdb_id, title, year, poster, ts, wait, shared)"
         " VALUES(?,?,?,?,?,?,?,?,?,?,?)", (uid, key, row.get("item_id"), row.get("kind"), row.get("tmdb_id"),
                                            row.get("title"), row.get("year"), row.get("poster"), int(time.time()),
                                            int(wait), int(shared)))
    return True


def later_remove(db, uid: int, key: str, kind: str | None = None, tmdb_id: int | None = None) -> int:
    """Прибрати фільм зі свого списку (під усіма його ключами). → скільки записів прибрано."""
    rows = later_find(db, uid, key, kind, tmdb_id)
    for r in rows:
        db.x("DELETE FROM kino_later WHERE uid=? AND key=?", (uid, r["key"]))
    return len(rows)


def visible_row(db, uid: int, key: str, public: set[int]):
    """Запис під цим ключем, який людині можна бачити (свій, спільний або з відкритого списку) — для «+ мені теж»."""
    for r in db.q("SELECT * FROM kino_later WHERE key=? ORDER BY ts DESC", (key,)):
        if r["uid"] == uid or r["shared"] or r["uid"] in public:
            return r
    return None


def avail_state(db, film: str) -> str:
    """«found» — є роздача, «none» — нема, «» — ще не перевіряли."""
    r = db.q("SELECT state FROM kino_avail WHERE key=?", (film,))
    return (r[0]["state"] or "") if r else ""


def save_avail(db, film: str, state: str) -> None:
    now = int(time.time())
    db.x("INSERT OR REPLACE INTO kino_avail(key, state, checked_ts, found_ts) VALUES(?,?,?,?)",
         (film, state, now, now if state == "found" else None))


def postpone_avail(db, film: str, ts: int) -> None:
    """Перевірка не вдалась: стан не міняємо, лише відсуваємо наступну спробу (ts — «коли перевіряли»)."""
    db.x("INSERT INTO kino_avail(key, state, checked_ts) VALUES(?, NULL, ?) "
         "ON CONFLICT(key) DO UPDATE SET checked_ts=excluded.checked_ts", (film, ts))


def library(db, gid: int) -> dict[str, tuple[bool, int, str]]:
    """Що вже в кінозалі: «k{id}» і «movie:603» → (готове?, id запису, стан). Готове важливіше за те, що ще качається."""
    out: dict[str, tuple[bool, int, str]] = {}
    for r in db.q("SELECT id, kind, tmdb_id, state FROM kino_items WHERE guild_id=? AND state IN "
                  "('meta','choosing','downloading','processing','ready') ORDER BY state='ready', id", (gid,)):
        hit = (r["state"] == "ready", r["id"], r["state"])
        out[f"k{r['id']}"] = hit
        if r["tmdb_id"]:
            out[film_id("", r["kind"], r["tmdb_id"])] = hit
    return out


def in_library(lib: dict, r) -> tuple[bool, int, str] | None:
    """Запис списку → (готове?, id, стан) у кінозалі або None."""
    hits = [h for h in (lib.get(f"k{r['item_id']}") if r["item_id"] else None,
                        lib.get(film_id(r["key"], r["kind"], r["tmdb_id"]))) if h]
    return max(hits) if hits else None


def decorate(db, gid: int, rows: list[dict]) -> list[dict]:
    """Додати кожному запису film, iid (готовий у кінозалі), busy (ще качається) і status:
    ready · loading · found · none · «» (ще не перевіряли; хто чекає на ЛС — «none»)."""
    lib = library(db, gid)
    av = {r["key"]: r["state"] for r in db.q("SELECT key, state FROM kino_avail")}
    for d in rows:
        d["film"] = film_id(d["key"], d["kind"], d["tmdb_id"])
        hit = in_library(lib, d)
        d["iid"] = hit[1] if hit and hit[0] else None
        d["busy"] = hit[1] if hit and not hit[0] else None
        d["busy_state"] = hit[2] if d["busy"] else ""
        d["status"] = ("ready" if d["iid"] else "loading" if d["busy"]
                       else av.get(d["film"]) or ("none" if d.get("wait") else ""))
    return rows


def later_list(db, gid: int, uid: int) -> list[dict]:
    """Мій список, новіші вгорі. Те, що з TMDB, а тепер уже є в кінозалі, — одразу з посиланням на перегляд."""
    return decorate(db, gid, [dict(r) for r in db.q("SELECT * FROM kino_later WHERE uid=? ORDER BY ts DESC", (uid,))])


def all_list(db, gid: int, uid: int, public: set[int]) -> list[dict]:
    """«Усіх»: мій список, відкриті списки (public) і спільні записи — по фільму, з тими, хто хоче (uids, я перший).
    Спершу те, чого хочуть більше людей, далі новіше. Закриті чужі списки сюди не потрапляють."""
    rows = [dict(r) for r in db.q("SELECT * FROM kino_later ORDER BY ts DESC")
            if r["uid"] == uid or r["shared"] or r["uid"] in public]
    films: dict[str, dict] = {}
    for d in decorate(db, gid, rows):
        f = films.get(d["film"])
        if f is None:
            f = films[d["film"]] = dict(d, uids=[], mine=False)
        if d["uid"] == uid:                              # мій запис — головний (його ключ, назва й постер)
            f.update({k: d[k] for k in ("key", "item_id", "kind", "tmdb_id", "title", "year", "poster") if d[k] is not None})
            f["mine"] = True
        elif not f["poster"]:
            f["poster"] = d["poster"]
        if d["uid"] not in f["uids"]:
            f["uids"].insert(0 if d["uid"] == uid else len(f["uids"]), d["uid"])
        if d["status"] == "none" and not f["status"]:
            f["status"] = "none"
    return sorted(films.values(), key=lambda f: (-len(f["uids"]), -(f["ts"] or 0)))
