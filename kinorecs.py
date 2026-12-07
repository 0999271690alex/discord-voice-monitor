"""Рекомендації кінозалу й особистий список «Подивитись пізніше».

Рекомендації: беремо те, що клубу (або тобі) сподобалось — оцінки ⭐ і перегляди — і збираємо «рекомендоване»
TMDB для цих фільмів і серіалів. Чого ще нема в кінозалі — шукаємо на Толоці з українською озвучкою.
Спільне для бота (щотижнева добірка в Discord) і сайту (/kino/recs): лише база, TMDB і Jackett, без web.
"""
from __future__ import annotations

import json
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
"""

_cache: dict[tuple[str, int], tuple[float, list]] = {}


def init(db) -> None:
    db.c.executescript(SCHEMA)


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


# ─── Подивитись пізніше ─────────────────────────────────────────────────────

def later_key(item_id: int | None, kind: str | None, tmdb_id: int | None) -> str:
    return f"k{item_id}" if item_id else f"{kind}:{tmdb_id}"


def later_has(db, uid: int, key: str) -> bool:
    return bool(db.q("SELECT 1 FROM kino_later WHERE uid=? AND key=?", (uid, key)))


def later_toggle(db, uid: int, key: str, **row) -> bool:
    """Додати або прибрати. → чи тепер у списку."""
    if later_has(db, uid, key):
        db.x("DELETE FROM kino_later WHERE uid=? AND key=?", (uid, key))
        return False
    db.x("INSERT OR REPLACE INTO kino_later(uid, key, item_id, kind, tmdb_id, title, year, poster, ts)"
         " VALUES(?,?,?,?,?,?,?,?,?)", (uid, key, row.get("item_id"), row.get("kind"), row.get("tmdb_id"),
                                        row.get("title"), row.get("year"), row.get("poster"), int(time.time())))
    return True


def later_list(db, gid: int, uid: int) -> list[dict]:
    """Мій список, новіші вгорі. Те, що з TMDB, а тепер уже є в кінозалі, — одразу з посиланням на перегляд."""
    ours = {(r["kind"] or "movie", r["tmdb_id"]): r["id"] for r in db.q(
        "SELECT id, kind, tmdb_id FROM kino_items WHERE guild_id=? AND state='ready' AND tmdb_id IS NOT NULL ORDER BY id",
        (gid,))}
    ready = {r["id"] for r in db.q("SELECT id FROM kino_items WHERE guild_id=? AND state='ready'", (gid,))}
    out = []
    for r in db.q("SELECT * FROM kino_later WHERE uid=? ORDER BY ts DESC", (uid,)):
        d = dict(r)
        d["iid"] = r["item_id"] if r["item_id"] in ready else ours.get((r["kind"], r["tmdb_id"]))
        out.append(d)
    return out
