"""Кінозал для розваги: живі реакції й теплова карта серії, «Мій список» (перевірка роздач, ЛС і рулетка),
«що подивитись» з каталогу, і стан «хто зараз дивиться» для бота (статус і повідомлення в Discord).

Підключається в кінці kinoweb.py (`import kinofun`).
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time
from urllib.parse import urlencode

import httpx
from discord.utils import escape_markdown
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import kino
import kino_engine
import kinoweb as K
import web as W
from web import app, core, esc
import kino_imdb  # після web: kino_imdb сам імпортує web, а той — увесь кінозал

# Реакції: від милих до кончених. Порядок = порядок кнопок і клавіш 1–9.
REACTS = ["😂", "😱", "🔥", "💀", "😭", "🤡", "💩", "🤮", "🖕", "🍑", "🍆", "🗿", "👀", "😴", "🤯", "❤️", "👏", "🥴"]

core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_react(item_id INTEGER, n INTEGER, uid INTEGER, pos REAL, emoji TEXT, ts INTEGER);
CREATE INDEX IF NOT EXISTS kino_react_ep ON kino_react(item_id, n);
CREATE TABLE IF NOT EXISTS kino_live(item_id INTEGER, n INTEGER, uids TEXT, playing INTEGER, started INTEGER, ts INTEGER,
    PRIMARY KEY(item_id, n));
CREATE TABLE IF NOT EXISTS kino_wish(id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, uid INTEGER, title TEXT,
    year INTEGER, release TEXT, link TEXT, details TEXT, size INTEGER, seeders INTEGER, tags TEXT, ts INTEGER,
    state TEXT DEFAULT 'open', item_id INTEGER, votes TEXT DEFAULT '[]');
DELETE FROM kino_live;
""")
try:                             # постер бажаного (TMDB): NULL — ще не шукали
    core.db.c.execute("ALTER TABLE kino_wish ADD COLUMN poster TEXT")
except Exception as _e:  # noqa: BLE001
    if "duplicate column" not in str(_e).lower():   # колонка вже є — це нормально; інше (замок БД тощо) не ховаємо
        raise


# ─── Реакції ────────────────────────────────────────────────────────────────

def save_react(iid: int, n: int, uid: int, pos: float, e: str) -> None:
    core.db.x("INSERT INTO kino_react(item_id, n, uid, pos, emoji, ts) VALUES(?,?,?,?,?,?)",
              (iid, n, uid, round(pos, 1), e, int(time.time())))


# ─── Наша оцінка: 1–10 від кожного, середня сервера поруч з TMDB ────────────────
# Серіал оцінюємо по серіях (n), фільм — цілим (n = -1).
core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_rate(item_id INTEGER, n INTEGER, uid INTEGER, score INTEGER, ts INTEGER,
    PRIMARY KEY(item_id, n, uid));
""")


def rate_key(it, n: int) -> int:
    return n if it["kind"] == "series" else -1


def rate_rows(it, k: int) -> list[tuple[int, int]]:
    """(людина, бал), вищі спершу. Фільм оцінюють один раз на всі версії (у них спільні й прогрес, і кімната):
    читаємо по всіх, на людину — найновіший бал. Серія — завжди лише свого запису."""
    ids = K.group_ids(it["id"])
    last: dict[int, tuple[int, int]] = {}
    for r in core.db.q("SELECT uid, score, ts FROM kino_rate WHERE n=? AND item_id IN (%s) ORDER BY ts DESC"
                       % ",".join("?" * len(ids)), (k, *ids)):
        last.setdefault(r["uid"], (r["score"], r["ts"]))
    return [(u, s) for u, (s, _) in sorted(last.items(), key=lambda x: (-x[1][0], x[1][1]))]


def num(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def rate_card(it, n: int, uid: int, tmdb: float | None = None) -> str:
    """Вміст картки «⭐ Наша оцінка» (без обгортки — JS підміняє його після голосу)."""
    k = rate_key(it, n)
    rows = rate_rows(it, k)
    mine = next((s for u, s in rows if u == uid), None)
    what = "серія" if it["kind"] == "series" else "фільм"
    # фільм — оцінка IMDb, коли знаємо; серія — оцінка саме серії з TMDB
    hit = None
    if it["kind"] != "series" and it["tmdb_id"]:
        hit = kino_imdb.lookup([("movie", it["tmdb_id"])]).get(("movie", it["tmdb_id"]))
    other = f"IMDb {num(hit[0])}" if hit else f"{'серія на ' if it['kind'] == 'series' else ''}TMDB {num(tmdb)}" if tmdb else ""
    if rows:
        avg = sum(s for _, s in rows) / len(rows)
        cnt = len(rows)
        word = "оцінка" if cnt % 10 == 1 and cnt % 100 != 11 else (
            "оцінки" if 2 <= cnt % 10 <= 4 and not 12 <= cnt % 100 <= 14 else "оцінок")
        big = (f'<div class="k-rbig"><b>{num(avg)}</b><span>з 10 · {cnt} {word}</span>'
               + (f'<span class="k-rtmdb">{other}</span>' if other else "") + "</div>")
    else:
        big = (f'<p class="muted small">Ще ніхто не оцінив — будь першим.'
               + (f' {": ".join(other.rsplit(" ", 1))}.' if other else "") + "</p>")
    btns = "".join(f'<button type="button" data-s="{i}" aria-pressed="{"true" if mine == i else "false"}"'
                   f' class="{"on" if mine and i <= mine else ""}">{i}</button>' for i in range(1, 11))
    hint = (f'Твоя: <b>{mine}</b> · натисни ще раз, щоб прибрати' if mine else f'Як тобі {what}? Тисни від 1 до 10')
    lst = "".join(f'<li>{W.who(u, link=False)}<b class="k-rs s{s}">{s}</b></li>' for u, s in rows)
    return (f'<h2>Наша оцінка</h2>{big}<div class="k-rbtns" role="group" aria-label="Твоя оцінка від 1 до 10">{btns}</div>'
            f'<p class="muted small">{hint}</p>' + (f'<ul class="k-rlist">{lst}</ul>' if rows else ""))


def rate_section(it, n: int, uid: int, tmdb: float | None = None) -> str:
    return (f'<section class="card k-rate" id="krate" data-iid="{it["id"]}" data-n="{n}" data-tmdb="{tmdb or ""}">'
            f'{rate_card(it, n, uid, tmdb)}</section>')


@app.post("/kino/api/rate")
async def kino_rate(request: Request):
    uid = request.session.get("uid")
    if not uid or not K.same_origin(request) or not K.kino_ok(int(uid)):
        return JSONResponse({"ok": False}, status_code=403)
    try:
        d = json.loads(await request.body())
        iid, n, score = int(d["iid"]), int(d["n"]), int(d["s"])
        tmdb = float(d.get("tmdb") or 0) or None
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"ok": False}, status_code=400)
    it = K.item(iid)
    if not it or not 0 <= score <= 10 or n < 0:
        return JSONResponse({"ok": False}, status_code=400)
    k = rate_key(it, n)
    ids = K.group_ids(iid)
    old = next((s for u, s in rate_rows(it, k) if u == int(uid)), None)
    core.db.x("DELETE FROM kino_rate WHERE n=? AND uid=? AND item_id IN (%s)" % ",".join("?" * len(ids)),
              (k, int(uid), *ids))
    if score and score != old:                                # той самий бал ще раз — прибрати
        core.db.x("INSERT OR REPLACE INTO kino_rate(item_id, n, uid, score, ts) VALUES(?,?,?,?,?)",
                  (min(ids), k, int(uid), score, int(time.time())))
    return JSONResponse({"ok": True, "html": rate_card(it, n, int(uid), tmdb)})


@app.post("/kino/api/react")
async def kino_react(request: Request):
    """Реакція без спільного перегляду (режим «Сам») — лише записуємо для теплової карти."""
    uid = request.session.get("uid")
    if not uid or not K.same_origin(request) or not K.kino_ok(int(uid)):
        return JSONResponse({"ok": False}, status_code=403)
    try:
        d = json.loads(await request.body())
        iid, n, pos, e = int(d["iid"]), int(d["n"]), float(d["pos"]), str(d["e"])
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"ok": False}, status_code=400)
    if e not in REACTS or not K.item(iid) or not 0 <= pos <= 6 * 3600:
        return JSONResponse({"ok": False}, status_code=400)
    now = time.monotonic()
    st = _solo_rate.setdefault(uid, [])
    st[:] = [t for t in st if now - t < 5]
    if len(st) >= 12:
        return JSONResponse({"ok": False}, status_code=429)
    st.append(now)
    save_react(K.primary_id(iid, n), n, int(uid), pos, e)      # версії однакової тривалості — один перегляд
    return JSONResponse({"ok": True})


_solo_rate: dict[int, list[float]] = {}


def live_update(iid: int, n: int, room, force: bool = False) -> None:
    uids = list(dict.fromkeys(room.peers.values()))
    now = int(time.time())
    if not uids:
        core.db.x("DELETE FROM kino_live WHERE item_id=? AND n=?", (iid, n))
        return
    if not force and now - getattr(room, "live_ts", 0) < 20:
        return
    room.live_ts = now
    if not getattr(room, "started", 0):
        room.started = now
    core.db.x("INSERT INTO kino_live(item_id, n, uids, playing, started, ts) VALUES(?,?,?,?,?,?) "
              "ON CONFLICT(item_id, n) DO UPDATE SET uids=excluded.uids, playing=excluded.playing, ts=excluded.ts",
              (iid, n, json.dumps(uids), int(room.playing), room.started, now))


# ─── «Мій список» ───────────────────────────────────────────────────────────
# Колишнє «Бажане» злите з «Моїм списком»: одна кнопка «У мій список», біля роздач — лише «Качати», а бот сам
# пише в ЛС, коли зʼявиться роздача з українською. Спільне — перемикач «Усіх» (там і рулетка).

import kinorecs  # noqa: E402

kinorecs.init(core.db)
RECS_BUSY = {"on": False}


def votes_of(w) -> list[int]:
    try:
        return [int(x) for x in json.loads(w["votes"] or "[]")]
    except (ValueError, TypeError):
        return []


def migrate_wishes() -> int:
    """Відкриті записи «Бажаного» → у «Мій список» того, хто додав, і кожного, хто голосував (shared: їх бачили
    всі). Ідемпотентно — перенесене позначаємо state='moved'. → скільки фільмів перенесено."""
    rows = core.db.q("SELECT * FROM kino_wish WHERE state='open'")
    if not rows:
        return 0
    core.db.c.execute("BEGIN IMMEDIATE")
    try:
        for w in rows:
            poster = w["poster"] if (w["poster"] or "").startswith("https://image.tmdb.org/") else None
            kind = "series" if kino.parse_release(w["release"] or "")["series"] else "movie"
            for uid in dict.fromkeys([w["uid"], *votes_of(w)]):
                if uid:
                    core.db.x("INSERT OR IGNORE INTO kino_later(uid, key, kind, title, year, poster, ts, shared)"
                              " VALUES(?,?,?,?,?,?,?,1)",
                              (uid, f"w:{w['id']}", kind, w["title"], w["year"], poster, w["ts"] or int(time.time())))
            core.db.x("UPDATE kino_wish SET state='moved' WHERE id=?", (w["id"],))
        core.db.c.execute("COMMIT")
    except Exception:
        core.db.c.execute("ROLLBACK")
        raise
    core.log.warning("kino: перенесено з «Бажаного» в «Мій список»: %s", len(rows))
    return len(rows)


def _migrate_safe() -> None:
    try:
        migrate_wishes()
    except Exception:  # noqa: BLE001 — сайт має піднятись; спробуємо ще раз при наступній перевірці роздач
        core.log.exception("kino: перенесення «Бажаного» не вдалось")


_migrate_safe()


def public_uids() -> set[int]:
    """Хто відкрив свій «Мій список» усім (перемикач «бачать усі»)."""
    return {r["uid"] for r in core.db.q("SELECT uid FROM kino_ui WHERE pub=1")}


# ─── «Є роздача» ────────────────────────────────────────────────────────────
# Одне визначення для сторінки (/kino/api/trels) і фонової перевірки: роздача з сідами й українською (у назві чи
# серед озвучок в описі на Толоці) того самого року ±1. Серіалам рік не фільтр: нові сезони виходять пізніше.

def year_ok(title: str, year: int | None) -> bool:
    if not year:
        return True
    ry = kino.parse_release(title).get("year")
    return not ry or abs(ry - year) <= 1


def film_query(title: str, year: int | None, kind: str | None) -> tuple[str, int | None]:
    """Запит і рік-фільтр — ті самі, що на сторінці фільму з TMDB."""
    return (f"{title} {year}" if year else title)[:100], (year if kind != "series" else None)


def ua_audio(r) -> bool:
    """Українська в назві чи озвучка в описі (оригінальна доріжка там — порожній рядок, не рахується)."""
    return bool(r.ukr or kino.voices_text(r.voices))


async def has_ua(rels: list) -> bool:
    """Чи є серед роздач жива українська. Описи не прочитались (воркер мовчить) — KinoError: «не знаємо»."""
    live = [r for r in rels if r.seeders > 0]
    if any(ua_audio(r) for r in live):
        return True
    ask = [t for t in (kino.toloka_id(r.details) for r in live) if t][:10]
    if not ask:
        return False
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient() as c:
        async def voices(t: int):
            async with sem:
                return (await kino.worker("POST", "/toloka_info", c, json={"t": t})).get("voices")
        got = await asyncio.gather(*(voices(t) for t in ask), return_exceptions=True)
    if any(kino.voices_text(v) for v in got if not isinstance(v, BaseException)):
        return True
    if any(isinstance(v, BaseException) for v in got):
        raise kino.KinoError("не вдалось прочитати описи роздач на Толоці")
    return False


async def film_available(title: str, year: int | None, kind: str | None) -> bool:
    q, y = film_query(title, year, kind)
    return await has_ua([r for r in await K.search_releases(q) if year_ok(r.title, y)])


# ─── Фонова перевірка: чи зʼявилась роздача, і ЛС тим, хто чекає ─────────────
CHECK_FIRST = 180            # с після старту сайту
CHECK_EVERY = 30 * 60
CHECK_AGAIN = 6 * 3600       # той самий фільм — не частіше
CHECK_GAP = 5                # пауза між пошуками, щоб не довбати Толоку
CHECK_PER_PASS = 10          # фільмів за прохід: Толока вже відповідає 429 на часті запити
RETRY_FAILED = 3600          # фільм, що не перевірився, — знову не раніше ніж за годину
CHECKER: dict = {"task": None}


async def avail_loop() -> None:
    await asyncio.sleep(CHECK_FIRST)
    while True:
        try:
            await avail_pass()
        except Exception:  # noqa: BLE001 — цикл не має померти
            core.log.exception("kino: перевірка роздач для «Мого списку» впала")
        await asyncio.sleep(CHECK_EVERY)


async def avail_pass() -> None:
    _migrate_safe()
    if kino.JACKETT_URL and kino.JACKETT_KEY:
        await check_films()
    await notify_waiting()


async def check_films() -> None:
    """Фільми зі списків, яких ще нема в кінозалі й для яких ще не знайшли роздачу."""
    db, now = core.db, int(time.time())
    lib = kinorecs.library(db, W.guild_id())
    seen = {r["key"]: r for r in db.q("SELECT key, state, checked_ts FROM kino_avail")}

    def due() -> dict[str, list]:
        """Фільм → його записи: лише ті, що пора перевіряти (щойно перевірені й знайдені — ні)."""
        films: dict[str, list] = {}
        for r in db.q("SELECT * FROM kino_later ORDER BY ts DESC"):
            films.setdefault(kinorecs.film_id(r["key"], r["kind"], r["tmdb_id"]), []).append(dict(r))
        return {f: rows for f, rows in films.items()
                if not (f in seen and (seen[f]["state"] == "found" or now - (seen[f]["checked_ts"] or 0) < CHECK_AGAIN))
                and not any(kinorecs.in_library(lib, r) for r in rows)}    # уже в кінозалі — шукати нема чого

    for film, rows in due().items():       # спершу перенесеним з «Бажаного» знайти фільм на TMDB — однакові зіллються
        if not rows[0]["tmdb_id"]:
            await match_tmdb_rows(film, rows)
    films = due()
    errors = 0
    queue = sorted(films, key=lambda f: (seen[f]["checked_ts"] or 0) if f in seen else 0)   # ще не перевірені — першими
    for film in queue[:CHECK_PER_PASS]:
        r = films[film][0]
        try:
            found = await asyncio.wait_for(film_available(r["title"], r["year"], r["kind"]), 90)
        except Exception as e:  # noqa: BLE001 — Толока/Jackett/воркер: нічого не міняємо, спробуємо пізніше
            core.log.warning("kino: «%s» — роздачі не перевірились: %r", r["title"], e)
            kinorecs.postpone_avail(db, film, int(time.time()) - CHECK_AGAIN + RETRY_FAILED)   # не застрягати на ньому
            errors += 1
            if errors >= 3:                                # пошук лежить — не чекати таймаут на кожному фільмі
                break
            continue
        errors = 0
        kinorecs.save_avail(db, film, "found" if found else "none")
        await asyncio.sleep(CHECK_GAP)
    mark_waiting(lib)


def mark_waiting(lib: dict) -> None:
    """На Толоці фільму нема — тим, хто має його в списку (і ще не отримував ЛС), напишемо, коли зʼявиться."""
    db = core.db
    missing = {r["key"] for r in db.q("SELECT key FROM kino_avail WHERE state='none'")}
    for r in db.q("SELECT * FROM kino_later WHERE wait=0 AND notified=0"):
        if kinorecs.film_id(r["key"], r["kind"], r["tmdb_id"]) in missing and not kinorecs.in_library(lib, r):
            db.x("UPDATE kino_later SET wait=1 WHERE uid=? AND key=?", (r["uid"], r["key"]))


def pick_tmdb(title: str, year: int | None, kind: str | None, results: list[dict]) -> dict | None:
    """Той самий фільм серед результатів TMDB: назва (чи оригінальна) дослівно, той самий тип, рік ±1."""
    def norm(s):
        return re.sub(r"[\W_]+", "", (s or "").casefold())
    t, kind = norm(title), kind or "movie"
    hits = [x for x in results if t and x["kind"] == kind and t in (norm(x.get("title")), norm(x.get("original")))]
    if not year:
        return hits[0] if len(hits) == 1 else None         # без року серед однойменних не вгадуємо
    if kind != "series":                                   # серіал: у роздачі рік сезону, не прем'єри
        hits = [x for x in hits if x.get("year") and abs(x["year"] - year) <= 1]
    hits.sort(key=lambda x: abs((x.get("year") or 0) - year))
    return hits[0] if hits else None


async def match_tmdb_rows(film: str, rows: list) -> None:
    """Записи без TMDB (перенесені з «Бажаного») — знайти фільм на TMDB і переписати ключ на «kind:id»,
    щоб у них зʼявились сторінка фільму, постер і спільний стан."""
    if not kino.TMDB_TOKEN:
        return
    r = rows[0]
    try:
        async with httpx.AsyncClient() as c:
            hit = pick_tmdb(r["title"], r["year"], r["kind"], await kino.tmdb_search(r["title"], c))
    except (httpx.HTTPError, ValueError, KeyError) as e:
        core.log.warning("kino: TMDB не відповів для «%s»: %r", r["title"], e)
        return
    if not hit:
        return
    db, new = core.db, f"{hit['kind']}:{hit['id']}"
    poster = hit["poster"] if (hit.get("poster") or "").startswith("https://image.tmdb.org/") else None
    for r in rows:
        have = kinorecs.later_find(db, r["uid"], new, hit["kind"], hit["id"])
        if have:                                           # у людини цей фільм уже є — злити (про вже написане — мовчимо)
            db.x("UPDATE kino_later SET shared=MAX(COALESCE(shared,0),?), "
                 "wait=CASE WHEN COALESCE(notified,0)>0 THEN wait ELSE MAX(COALESCE(wait,0),?) END, "
                 "notified=MAX(COALESCE(notified,0),?) WHERE uid=? AND key=?",
                 (r["shared"] or 0, r["wait"] or 0, r["notified"] or 0, r["uid"], have[0]["key"]))
            db.x("DELETE FROM kino_later WHERE uid=? AND key=?", (r["uid"], r["key"]))
        else:
            db.x("UPDATE kino_later SET key=?, kind=?, tmdb_id=?, title=?, year=?, poster=COALESCE(?, poster) "
                 "WHERE uid=? AND key=?", (new, hit["kind"], hit["id"], hit["title"] or r["title"],
                                          hit.get("year") or r["year"], poster, r["uid"], r["key"]))
    db.x("DELETE FROM kino_avail WHERE key=?", (film,))


def dm_text(d: dict) -> str:
    kind = d["kind"] or "movie"
    if d["status"] == "ready":
        line, path = "уже можна дивитись.", f"/kino/{d['iid']}"
    else:
        line = "на Толоці зʼявилась роздача з українською. Відкрий і тисни «Качати»."
        path = f"/kino/t/{kind}/{d['tmdb_id']}" if d["tmdb_id"] else "/kino/find?" + urlencode({"q": d["title"] or ""})
    year = f" ({d['year']})" if d["year"] else ""
    what = "серіал" if kind == "series" else "фільм"
    return (f"🍿 **{escape_markdown(d['title'] or '')}**{year}: {line}\n<{W.WEB_URL}{path}>\n"
            f"-# Цей {what} у твоєму списку на сайті.")


async def send_dm(uid: int, text: str) -> bool | None:
    """True — надіслано; False — цій людині писати не можна (закриті ЛС); None — тимчасовий збій, пізніше."""
    if not core.TOKEN:
        return None
    try:
        async with httpx.AsyncClient(timeout=10, headers={"Authorization": f"Bot {core.TOKEN}"}) as c:
            r = await c.post(f"{W.API}/users/@me/channels", json={"recipient_id": str(uid)})
            if r.status_code == 200:
                r = await c.post(f"{W.API}/channels/{r.json()['id']}/messages",
                                 json={"content": text, "allowed_mentions": {"parse": []}})
    except (httpx.HTTPError, ValueError, KeyError) as e:
        core.log.warning("kino: ЛС про роздачу не надіслалась: %r", e)
        return None
    if r.status_code in (200, 201):
        return True
    core.log.warning("kino: ЛС про роздачу — Discord відповів %s", r.status_code)
    return False if r.status_code in (400, 403, 404) else None


async def notify_waiting() -> None:
    """ЛС тим, хто чекає: зʼявилась роздача або фільм уже в кінозалі. Про той самий фільм двічі не пишемо."""
    db = core.db
    rows = [dict(r) for r in db.q("SELECT * FROM kino_later WHERE wait=1")]
    groups: dict[tuple[int, str], list] = {}
    for d in kinorecs.decorate(db, W.guild_id(), rows):
        groups.setdefault((d["uid"], d["film"]), []).append(d)
    for (uid, _film), rs in groups.items():
        d = max(rs, key=lambda x: (x["status"] == "ready", x["status"] == "found", bool(x["tmdb_id"])))
        if d["status"] not in ("ready", "found"):
            continue
        sent_at = int(time.time())
        for x in rs:                       # спершу позначаємо: краще не дописати, ніж написати двічі
            db.x("UPDATE kino_later SET wait=0, notified=? WHERE uid=? AND key=?", (sent_at, uid, x["key"]))
        if await send_dm(uid, dm_text(d)) is None:         # мережа чи ліміт Discord — наступним разом
            for x in rs:
                db.x("UPDATE kino_later SET wait=1, notified=0 WHERE uid=? AND key=? AND notified=?",
                     (uid, x["key"], sent_at))
        await asyncio.sleep(1)


async def _start_avail_checker() -> None:
    if not CHECKER["task"] or CHECKER["task"].done():
        CHECKER["task"] = asyncio.create_task(avail_loop())


try:                                                  # сумісно зі старим і новим FastAPI/Starlette
    app.router.on_startup.append(_start_avail_checker)
except AttributeError:
    app.add_event_handler("startup", _start_avail_checker)


# ─── Кнопка списку: додати, прибрати, «+ мені теж» ───────────────────────────

def _hidden(tok: str) -> str:
    return f'<input type="hidden" name="csrf" value="{esc(tok)}">'


def _fields(key: str, back: str, op: str, row: dict) -> str:
    return "".join(f'<input type="hidden" name="{k}" value="{esc(str(v))}">'
                   for k, v in {"key": key, "back": back, "op": op, **row}.items() if v is not None)


def later_form(tok: str, key: str, on: bool, back: str, **row) -> str:
    """Кнопка «У мій список» / «У моєму списку» (форма, без JS)."""
    import kinonew                                      # тут, а не вгорі: kinonew сам імпортує цей модуль
    return (f'<form method="post" action="/kino/later" class="k-laterf">{_hidden(tok)}'
            f'{_fields(key, back, "del" if on else "add", row)}'
            f'<button type="submit" class="k-btn k-later{" on" if on else ""}" aria-pressed="{"true" if on else "false"}">'
            f'{kinonew.bico("check" if on else "hist")}<span>{"У моєму списку" if on else "У мій список"}</span></button></form>')


def later_button(uid: int, it, tok: str) -> str:
    """На сторінці фільму/серіалу."""
    key = kinorecs.later_key(it["id"], None, None)
    on = bool(kinorecs.later_find(core.db, uid, key, it["kind"], it["tmdb_id"]))
    return ('<div class="card k-latercard">'
            + later_form(tok, key, on, f"/kino/{it['id']}", item_id=it["id"],
                         kind=it["kind"], tmdb_id=it["tmdb_id"], title=it["title"], year=it["year"], poster=it["poster"])
            + '<a class="muted small" href="/kino/fav">Мій список →</a></div>')


def hero_list_form(tok: str, key: str, back: str, *, on: bool, waiting: bool, missing: bool, **row) -> str:
    """Кнопка банера сторінки з TMDB. missing — на Толоці нема: замість «У мій список» — «Повідомити, коли зʼявиться».
    Коли відповість Толока, kino2.js перемикає ці два вигляди (лише поки фільму нема в списку)."""
    from kinonew import bico

    def look(cls: str, icon: str, long: str, short: str, hidden: bool = False) -> str:
        return (f'<span class="kn-face {cls}"{" hidden" if hidden else ""}>{bico(icon)}<span class="kn-lt-long">{long}</span>'
                f'<span class="kn-lt-short" aria-hidden="true">{short}</span></span>')
    if on:
        faces = (look("kn-face-in", "check", "У списку · повідомимо", "Повідомимо") if waiting
                 else look("kn-face-in", "check", "У моєму списку", "У списку"))
        label = "У списку, повідомимо — прибрати" if waiting else "У моєму списку — прибрати"
        extra, form_attr = "", ""
    else:
        faces = (look("kn-face-add", "hist", "У мій список", "У мій список", missing)
                 + look("kn-face-wait", "bell", "Повідомити, коли зʼявиться", "Повідомити", not missing))
        label = "Повідомити, коли зʼявиться" if missing else "У мій список"
        extra = f'<input type="hidden" name="wait" value="{1 if missing else ""}">'
        form_attr = ' data-knlist="add"'
    return (f'<form method="post" action="/kino/later" class="kn-f"{form_attr}>{_hidden(tok)}'
            f'{_fields(key, back, "del" if on else "add", row)}{extra}'
            f'<button type="submit" class="kn-btn kn-ghost kn-listbtn{" kn-on" if on else ""}" aria-label="{label}">'
            f'{faces}</button></form>')


@app.post("/kino/later")
async def later_post(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    f = {k: (v or [""])[0] for k, v in (form or {}).items()}
    back = f.get("back") or "/kino/fav"
    if not back.startswith("/kino"):
        back = "/kino/fav"
    key = f.get("key", "")[:40]
    if form is None or not key:
        return RedirectResponse(back, status_code=303)

    def num(k):
        try:
            return int(f.get(k) or 0) or None
        except ValueError:
            return None
    uid, db = user["id"], core.db
    row = {"item_id": num("item_id"), "kind": (f.get("kind") or "movie")[:10], "tmdb_id": num("tmdb_id"),
           "title": f.get("title", "")[:200], "year": num("year"), "poster": f.get("poster", "")[:300] or None}
    if row["item_id"] and not row["tmdb_id"] and (it := K.item(row["item_id"])):   # форма без tmdb_id: той самий фільм
        row["kind"], row["tmdb_id"] = it["kind"] or "movie", it["tmdb_id"]         # шукаємо і за ним, як кнопка
    op = f.get("op") or ("del" if kinorecs.later_find(db, uid, key, row["kind"], row["tmdb_id"]) else "add")
    if op == "del":
        waiting = any(r["wait"] for r in kinorecs.later_find(db, uid, key, row["kind"], row["tmdb_id"]))
        kinorecs.later_remove(db, uid, key, row["kind"], row["tmdb_id"])
        K.flash(request, "Прибрано з «Мого списку»" + (" — бот про нього більше не напише." if waiting else "."))
        return RedirectResponse(back, status_code=303)
    shared = False
    if not row["title"]:                                 # «+ мені теж»: поля — з видимого мені запису
        src = kinorecs.visible_row(db, uid, key, public_uids())
        shared = src is not None
        if src is None and row["item_id"] and (it := K.item(row["item_id"])):
            src = {"item_id": it["id"], "kind": it["kind"] or "movie", "tmdb_id": it["tmdb_id"],
                   "title": it["title"], "year": it["year"], "poster": it["poster"]}
        if src is None:
            K.flash(request, "Цього фільму вже нема в списках. Знайди його в «Пошуку» й натисни «У мій список».")
            return RedirectResponse(back, status_code=303)
        row = {k: src[k] for k in row}
    film = kinorecs.film_id(key, row["kind"], row["tmdb_id"])
    have = kinorecs.in_library(kinorecs.library(db, W.guild_id()), {"key": key, **row})
    asked = f.get("wait") == "1" and not have            # натиснуто «Повідомити, коли зʼявиться»
    stale = "found" if asked else "none" if f.get("wait") == "0" else ""   # сторінка щойно бачила протилежне
    if stale and kinorecs.avail_state(db, film) == stale:
        db.x("DELETE FROM kino_avail WHERE key=?", (film,))     # перевірити знову
    wait = asked or (not have and kinorecs.avail_state(db, film) == "none")
    kinorecs.later_add(db, uid, key, row, wait, shared)
    K.flash(request, ("🔔 Додано в «Мій список». Бот напише в Discord, коли зʼявиться роздача." if wait
                      else "🕓 Додано в «Мій список».") + (" Інші бачитимуть, що тобі теж цікаво." if shared else ""))
    return RedirectResponse(back, status_code=303)


# ─── Старі адреси ───────────────────────────────────────────────────────────

@app.get("/kino/later", response_class=HTMLResponse)
async def later_page(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    return RedirectResponse("/kino/fav", status_code=303)


@app.get("/kino/random")
async def kino_random(request: Request):
    return RedirectResponse("/kino/fav?t=all#kroll", status_code=303)


@app.get("/kino/wish")
async def wish_page(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    keep = {k: v for k, v in request.query_params.items() if k in ("won", "iid")}
    return RedirectResponse("/kino/fav?" + urlencode({"t": "all", **keep}), status_code=303)


@app.post("/kino/wish/add", include_in_schema=False)
@app.post("/kino/wish/{wid:int}/{act}", include_in_schema=False)
async def wish_gone(request: Request):
    """Форми колишнього «Бажаного» зі сторінок, відкритих до оновлення."""
    user, deny = await K.kgate(request)
    if deny:
        return deny
    K.flash(request, "«Бажане» тепер у «Моєму списку», тож стара кнопка не спрацювала. Відкрий потрібний фільм — "
                     "там його можна качати чи додати собі.")
    return RedirectResponse("/kino/fav?t=all", status_code=303)


# ─── Рулетка (у «Усіх») ─────────────────────────────────────────────────────

def yr(w) -> str:
    return f" ({w['year']})" if w["year"] else ""


def roulette_pool(uid: int) -> list[dict]:
    """Фільми з «Усіх», на які є роздача."""
    return [f for f in kinorecs.all_list(core.db, W.guild_id(), uid, public_uids()) if f["status"] == "found"]


def roulette_html(uid: int, tok: str, won_iid: int = 0) -> str:
    from kinonew import bico
    pool = roulette_pool(uid)
    won = K.item(won_iid) if won_iid else None
    names = esc(json.dumps([f["title"] for f in pool] or ([won["title"]] if won else []), ensure_ascii=False))
    out = ""
    if won:
        pick = won["kind"] == "series" and won["state"] in ("meta", "choosing")     # серіал качається після вибору серій
        out = (f'<section class="card k-won" id="kwon" data-title="{esc(won["title"] or "")}"><h2>🎰 Випало:</h2>'
               f'<p class="k-wontitle">{esc(won["title"] or "")}{yr(won)}</p>'
               f'<p><a class="btn" href="/kino/manage/{won_iid}">{bico("dl")}'
               f'{"Вибрати серії" if pick else "Вже качається — подивитись"}</a></p></section>')
    if not pool:
        if won:
            out += f'<div class="k-reel" id="kreel" data-names="{names}" hidden></div>'
        return out + ('<section class="card k-roll" id="kroll"><p class="kn-hint">🎰 Рулетка запрацює, коли тут буде '
                      'фільм, на який є роздача.</p></section>')
    return out + (f'<section class="card k-roll" id="kroll"><div class="k-reel" id="kreel" data-names="{names}">'
                  f'<span>🎰<small>Тут випаде фільм</small></span></div>'   # підпис зникає з першим прокрутом (kino.js)
                  f'<form method="post" action="/kino/wish/roll" id="krollf">{_hidden(tok)}'
                  f'<button type="submit" class="btn">{bico("dice")}Крутити рулетку</button></form>'
                  '<p class="muted small">Випадає фільм чи серіал із роздачею. Фільм качається одразу, а для серіалу '
                  'спершу вибери серії. Чим більше людей хочуть — тим більший шанс.</p></section>')


async def start_film(film: dict, uid: int) -> int | None:
    """Найкраща українська роздача фільму — на скачку, з тими самими лімітами, що «Качати». None — підхожої нема."""
    from kinonew import tmdb_page_data
    kind = film["kind"] or "movie"
    q, y = film_query(film["title"], film["year"], kind)
    rels = [r for r in await asyncio.wait_for(K.search_releases(q), 60) if year_ok(r.title, y)]
    async with httpx.AsyncClient() as c:
        await kino.fetch_voices([r for r in rels if r.seeders > 0], c, 10)
    if not await has_ua(rels):
        kinorecs.save_avail(core.db, film["film"], "none")          # роздача зникла — знову чекаємо
        return None
    good = [r for r in rels if r.seeders > 0 and ua_audio(r) and not r.too_big_res]
    if kind == "series":
        good = [r for r in good if r.series] or good
    else:
        good = [r for r in good if not r.series]
    if K.kino_limited(uid):
        good = [r for r in good if r.series or r.size <= W.KINOLOH_GB * 2**30]
    if not good:
        return None
    K.prioritize_uk_dubbing(good)                           # як на сторінці фільму: дубляж першим, далі за оцінкою
    r = good[0]
    torrent, magnet = await core.fetch_torrent(r.link)
    t = kino.toloka_id(r.details)
    src = {"torrent": torrent, "magnet": magnet, "release": r.title,
           "src": f"https://toloka.to/t{t}" if t else None, "voices": r.voices}
    tmdb = None
    if film["tmdb_id"]:
        basic = (await tmdb_page_data(kind, film["tmdb_id"]))[0] or {}
        tmdb = {"id": film["tmdb_id"], "kind": kind, "title": basic.get("title") or film["title"],
                "year": basic.get("year") or film["year"], "poster": basic.get("poster") or film["poster"],
                "overview": basic.get("overview")}
    iid = await kino_engine.add(core.db, W.guild_id(), uid, src, tmdb=tmdb)
    K.spawn(kino_engine.finish(core.db, iid))
    return iid


@app.post("/kino/wish/roll")
async def roll(request: Request):
    """Рулетка: випадковий фільм із «Усіх», на який є роздача (хто більше хоче — більший шанс), одразу на скачку."""
    user, deny = await K.kgate(request)
    if deny:
        return deny
    back = "/kino/fav?t=all"
    form = await K.post_form(request)
    pool = roulette_pool(user["id"]) if form is not None else []
    if not pool:
        return RedirectResponse(back, status_code=303)
    film = random.choices(pool, weights=[len(f["uids"]) for f in pool])[0]
    name = film["title"]
    try:
        iid = await start_film(film, user["id"])
    except kino.NoSpace as e:
        return K.no_space(request, e, back)
    except kino_engine.Duplicate as e:
        K.flash(request, f"🎰 Випало «{name}». {e}")
        return RedirectResponse(f"/kino/manage/{e.iid}", status_code=303)
    except Exception as e:  # noqa: BLE001 — Толока, Jackett, qBittorrent, зіпсований торент
        core.log.warning("kino roulette «%s»: %r", name, e)
        why = str(e) if isinstance(e, kino.KinoError) else "сервер чи Толока зараз не відповідають"
        K.flash(request, f"🎰 Випало «{name}», але почати качати не вийшло: {why}. Спробуй пізніше.")
        return RedirectResponse(back, status_code=303)
    if not iid:
        K.flash(request, f"🎰 Випало «{name}», але підхожої роздачі зараз нема. "
                         + ("Крути ще раз." if len(pool) > 1 else "Спробуй пізніше."))
        return RedirectResponse(back, status_code=303)
    it = K.item(iid)
    if it and (warn := kino.warn_2k(it["release"] or "")):
        K.flash(request, warn)
    return RedirectResponse(f"/kino/fav?{urlencode({'t': 'all', 'won': 1, 'iid': iid})}", status_code=303)


# ─── Що подивитись (рекомендації) ───────────────────────────────────────────

@app.get("/kino/recs", response_class=HTMLResponse)
async def recs_page(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    import kinonew                                     # імпорт тут: kinonew імпортує kinofun
    return await kinonew.recs(request, user)


async def recs_refresh_job() -> None:
    if RECS_BUSY["on"]:
        return
    RECS_BUSY["on"] = True
    try:
        await kinorecs.refresh(core.db, W.guild_id())
    finally:
        RECS_BUSY["on"] = False


@app.post("/kino/recs/refresh")
async def recs_refresh(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    if await K.post_form(request) is not None and not RECS_BUSY["on"]:
        K.spawn(recs_refresh_job())
        K.flash(request, "🔄 Шукаю свіжі поради на Толоці — це хвилина-дві. Онови сторінку трохи згодом.")
    return RedirectResponse("/kino/recs", status_code=303)
