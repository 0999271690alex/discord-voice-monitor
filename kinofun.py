"""Кінозал для розваги: живі реакції й теплова карта серії, список бажаного з торентами й рулетка,
«що подивитись» з каталогу, і стан «хто зараз дивиться» для бота (статус і повідомлення в Discord).

Підключається в кінці kinoweb.py (`import kinofun`).
"""
from __future__ import annotations

import json
import random
import time
from urllib.parse import urlencode

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import kino
import kino_engine
import kinoweb as K
import web as W
from web import app, core, esc

# Реакції: від милих до кончених. Порядок = порядок кнопок і клавіш 1–9.
REACTS = ["😂", "😱", "🔥", "💀", "😭", "🤡", "💩", "🤮", "🖕", "🍑", "🍆", "🗿", "👀", "😴", "🤯", "❤️", "👏", "🥴"]
HEAT_BUCKETS = 60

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


def num(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def rate_card(it, n: int, uid: int, tmdb: float | None = None) -> str:
    """Вміст картки «⭐ Наша оцінка» (без обгортки — JS підміняє його після голосу)."""
    k = rate_key(it, n)
    rows = core.db.q("SELECT uid, score FROM kino_rate WHERE item_id=? AND n=? ORDER BY score DESC, ts", (it["id"], k))
    mine = next((r["score"] for r in rows if r["uid"] == uid), None)
    what = "серія" if it["kind"] == "series" else "фільм"
    if rows:
        avg = sum(r["score"] for r in rows) / len(rows)
        cnt = len(rows)
        word = "оцінка" if cnt % 10 == 1 and cnt % 100 != 11 else (
            "оцінки" if 2 <= cnt % 10 <= 4 and not 12 <= cnt % 100 <= 14 else "оцінок")
        big = (f'<div class="k-rbig"><b>{num(avg)}</b><span>з 10 · {cnt} {word}</span>'
               + (f'<span class="k-rtmdb">TMDB {num(tmdb)}</span>' if tmdb else "") + "</div>")
    else:
        big = (f'<p class="muted small">Ще ніхто не оцінив — будь першим.'
               + (f' TMDB: {num(tmdb)}.' if tmdb else "") + "</p>")
    btns = "".join(f'<button type="button" data-s="{i}" aria-pressed="{"true" if mine == i else "false"}"'
                   f' class="{"on" if mine and i <= mine else ""}">{i}</button>' for i in range(1, 11))
    hint = (f'Твоя: <b>{mine}</b> · натисни ще раз, щоб прибрати' if mine else f'Як тобі {what}? Тисни від 1 до 10')
    lst = "".join(f'<li>{W.who(r["uid"], link=False)}<b class="k-rs s{r["score"]}">{r["score"]}</b></li>' for r in rows)
    return (f'<h2>⭐ Наша оцінка</h2>{big}<div class="k-rbtns" role="group" aria-label="Твоя оцінка від 1 до 10">{btns}</div>'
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
    old = core.db.q("SELECT score FROM kino_rate WHERE item_id=? AND n=? AND uid=?", (iid, k, int(uid)))
    if score == 0 or (old and old[0]["score"] == score):      # той самий бал ще раз — прибрати
        core.db.x("DELETE FROM kino_rate WHERE item_id=? AND n=? AND uid=?", (iid, k, int(uid)))
    else:
        core.db.x("INSERT OR REPLACE INTO kino_rate(item_id, n, uid, score, ts) VALUES(?,?,?,?,?)",
                  (iid, k, int(uid), score, int(time.time())))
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
    save_react(iid, n, int(uid), pos, e)
    return JSONResponse({"ok": True})


_solo_rate: dict[int, list[float]] = {}


def fmt_t(sec: float) -> str:
    sec = int(sec)
    h, m = divmod(sec // 60, 60)
    return f"{h}:{m:02d}:{sec % 60:02d}" if h else f"{m}:{sec % 60:02d}"


def heatmap(iid: int, n: int, dur: float) -> str:
    """Смужка під плеєром: де найбільше реагували (клік — перейти туди) і топ моменти."""
    dur = dur or 0
    rows = core.db.q("SELECT pos, emoji FROM kino_react WHERE item_id=? AND n=?", (iid, n)) if dur > 0 else []
    size = dur / HEAT_BUCKETS if dur else 1
    counts = [0] * HEAT_BUCKETS
    emo: list[dict[str, int]] = [{} for _ in range(HEAT_BUCKETS)]
    for r in rows:
        i = min(HEAT_BUCKETS - 1, max(0, int((r["pos"] or 0) / size)))
        counts[i] += 1
        emo[i][r["emoji"]] = emo[i].get(r["emoji"], 0) + 1
    peak = max(counts) or 1
    cells = []
    for i, c in enumerate(counts):
        lvl = 0 if not c else max(1, round(8 * c / peak))
        top = max(emo[i], key=emo[i].get) if emo[i] else ""
        t = int(i * size)
        tip = f"{fmt_t(t)}" + (" · " + " ".join(f"{e}×{k}" for e, k in sorted(emo[i].items(), key=lambda x: -x[1])[:4])
                               if c else " · тиша")
        cells.append(f'<button type="button" class="k-hb h{lvl}" data-t="{t}" data-c="{c}" title="{esc(tip)}" '
                     f'aria-label="{esc(tip)}"><i></i>{f"<span>{top}</span>" if lvl >= 6 else ""}</button>')
    best = sorted((i for i in range(HEAT_BUCKETS) if counts[i] >= 2), key=lambda i: -counts[i])[:3]
    moments = "".join(
        f'<button type="button" class="k-mom" data-t="{int(i * size)}">🔥 {fmt_t(i * size)} — '
        f'{esc(" ".join(f"{e}×{k}" for e, k in sorted(emo[i].items(), key=lambda x: -x[1])[:3]))}</button>'
        for i in sorted(best))
    note = (f'<span class="muted small">{core.plural(len(rows), "реакція", "реакції", "реакцій")}</span>' if rows
            else '<span class="muted small">Ще ніхто не реагував — тисни емодзі під час перегляду (або клавіші 1–9)</span>')
    return (f'<section class="card k-heatcard"><h2>🌡️ Теплова карта {note}</h2>'
            f'<div class="k-heat" id="kheat" data-dur="{int(dur)}" data-buckets="{HEAT_BUCKETS}">{"".join(cells)}</div>'
            + (f'<div class="k-moms">{moments}</div>' if moments else "") + "</section>")


def react_bar() -> str:
    btns = "".join(f'<button type="button" data-e="{e}" title="{e}{f" · клавіша {i + 1}" if i < 9 else ""}">{e}</button>'
                   for i, e in enumerate(REACTS))
    return (f'<div class="k-reacts" id="kreacts" role="group" aria-label="Реакції">{btns}'
            '<button type="button" class="k-fs" id="kfs" title="На весь екран — з реакціями">⛶</button></div>')


# ─── Хто зараз дивиться (для бота: статус і повідомлення з кнопкою «Приєднатись») ─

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


# ─── Старе посилання «🎲 Що подивитись?» — тепер рулетка живе в бажаному ──────────

@app.get("/kino/random")
async def kino_random(request: Request):
    return RedirectResponse("/kino/wish#kroll", status_code=303)


# ─── Список бажаного ───────────────────────────────────────────────────────

def wish_rows(state: str = "open") -> list:
    return core.db.q("SELECT * FROM kino_wish WHERE guild_id=? AND state=? ORDER BY ts DESC", (W.guild_id(), state))


def votes_of(w) -> list[int]:
    try:
        return [int(x) for x in json.loads(w["votes"] or "[]")]
    except (ValueError, TypeError):
        return []


async def start_wish(w, uid: int) -> int:
    """Поставити бажане на скачку. → id запису в кінозалі."""
    async with httpx.AsyncClient() as c:
        if w["details"] and kino_engine.RE_TOLOKA.match(w["details"]):
            src = await kino_engine.resolve(w["details"], c)          # свіжий .torrent зі сторінки Толоки
        else:
            torrent, magnet = await core.fetch_torrent(w["link"])
            src = {"torrent": torrent, "magnet": magnet}
        src["release"] = w["release"]
    iid = await kino_engine.add(core.db, W.guild_id(), uid, src)
    core.db.x("UPDATE kino_wish SET state='taken', item_id=? WHERE id=?", (iid, w["id"]))
    K.spawn(kino_engine.finish(core.db, iid))
    return iid


def wish(wid: int):
    r = core.db.q("SELECT * FROM kino_wish WHERE id=? AND guild_id=?", (wid, W.guild_id()))
    return r[0] if r else None


@app.post("/kino/wish/add")
async def wish_add(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    back = "/kino/manage"
    if form is None:
        return RedirectResponse(back, status_code=303)
    q = (form.get("q") or [""])[0][:100]
    back += "?" + urlencode({"q": q}) if q else ""
    hit = K._found.get((form.get("pick") or [""])[0])
    if not hit:
        K.flash(request, "❌ Результат пошуку застарів — пошукай ще раз.")
        return RedirectResponse(back, status_code=303)
    r = hit[2]
    if core.db.q("SELECT 1 FROM kino_wish WHERE guild_id=? AND release=? AND state='open'", (W.guild_id(), r.title)):
        K.flash(request, "⭐ Ця роздача вже є в списку бажаного.")
        return RedirectResponse(back, status_code=303)
    title, year = kino_engine.guess_title(r.title)
    core.db.x("INSERT INTO kino_wish(guild_id, uid, title, year, release, link, details, size, seeders, tags, ts, votes)"
              " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
              (W.guild_id(), user["id"], title, year, r.title, r.link, r.details, r.size, r.seeders,
               " · ".join(kino.tags_for(r)), int(time.time()), json.dumps([user["id"]])))
    K.flash(request, f"⭐ «{title}» у списку бажаного. Звідти можна качати одразу або покрутити рулетку.")
    return RedirectResponse(back, status_code=303)


@app.post("/kino/wish/{wid:int}/{act}")
async def wish_act(request: Request, wid: int, act: str):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    w = wish(wid)
    if form is None or not w:
        return RedirectResponse("/kino/wish", status_code=303)
    uid = user["id"]
    if act == "vote" and w["state"] == "open":
        v = votes_of(w)
        v = [x for x in v if x != uid] if uid in v else v + [uid]
        core.db.x("UPDATE kino_wish SET votes=? WHERE id=?", (json.dumps(v), wid))
    elif act == "del":
        if uid != w["uid"] and not is_admin(uid):
            K.flash(request, "🔒 Прибрати може той, хто додав, або адмін.")
        else:
            core.db.x("DELETE FROM kino_wish WHERE id=?", (wid,))
            K.flash(request, f"🗑️ «{w['title']}» прибрано зі списку.")
    elif act == "get" and w["state"] == "open":
        try:
            iid = await start_wish(w, uid)
        except kino.NoSpace as e:
            return K.no_space(request, e, "/kino/wish")
        except (kino.KinoError, httpx.HTTPError, ValueError, KeyError) as e:
            K.flash(request, f"❌ {e}")
            return RedirectResponse("/kino/wish", status_code=303)
        return RedirectResponse(f"/kino/manage/{iid}", status_code=303)
    return RedirectResponse("/kino/wish", status_code=303)


@app.post("/kino/wish/roll")
async def wish_roll(request: Request):
    """Рулетка: випадкове бажане (голоси підвищують шанс) — і одразу на скачку."""
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    rows = wish_rows()
    if form is None or not rows:
        return RedirectResponse("/kino/wish", status_code=303)
    w = random.choices(rows, weights=[1 + len(votes_of(r)) for r in rows])[0]
    try:
        iid = await start_wish(w, user["id"])
    except kino.NoSpace as e:
        return K.no_space(request, e, "/kino/wish")
    except (kino.KinoError, httpx.HTTPError, ValueError, KeyError) as e:
        K.flash(request, f"🎰 Випало «{w['title']}», але поставити не вийшло: {e}")
        return RedirectResponse("/kino/wish", status_code=303)
    return RedirectResponse(f"/kino/wish?{urlencode({'won': w['id'], 'iid': iid})}", status_code=303)


def yr(w) -> str:
    return f" ({w['year']})" if w["year"] else ""


def is_admin(uid: int) -> bool:
    m = W.dirs.members.get(uid)
    if not m:
        return False
    if uid == W.dirs.owner:
        return True
    perms = W.dirs.roles.get(W.guild_id(), 0)
    for r in m["roles"]:
        perms |= W.dirs.roles.get(r, 0)
    return bool(perms & W.ADMIN_BITS)


@app.get("/kino/wish", response_class=HTMLResponse)
async def wish_page(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    uid = user["id"]
    tok = K.csrf_token(request)
    rows = sorted(wish_rows(), key=lambda w: (-len(votes_of(w)), -w["ts"]))
    parts = [K.take_flash(request),
             W.head("⭐ Список бажаного", "Що хочемо подивитись — уже з вибраною роздачею. Голосуй 👍, качай одразу "
                    "або крути рулетку: що випаде, те й поставиться на скачку.",
                    '<a class="k-btn" href="/kino/manage">🔎 Знайти й додати</a>')]
    won = None
    try:
        won = wish(int(request.query_params.get("won", "0")))
        won_iid = int(request.query_params.get("iid", "0"))
    except ValueError:
        won_iid = 0
    if won:
        parts.append(f'<section class="card k-won" id="kwon" data-title="{esc(won["title"])}"><h2>🎰 Випало:</h2>'
                     f'<p class="k-wontitle">{esc(won["title"])}{yr(won)}</p>'
                     f'<p class="muted small">{esc(won["release"])}</p>'
                     f'<p><a class="btn" href="/kino/manage/{won_iid}">⬇️ Вже качається — подивитись</a></p></section>')
    names = json.dumps([w["title"] for w in rows] or ([won["title"]] if won else []), ensure_ascii=False)
    if rows:
        parts.append(f'<section class="card k-roll" id="kroll"><div class="k-reel" id="kreel" data-names="{esc(names)}">'
                     f'<span>🎰</span></div>'
                     f'<form method="post" action="/kino/wish/roll" id="krollf"><input type="hidden" name="csrf" value="{esc(tok)}">'
                     f'<button type="submit" class="btn">🎰 Крутити рулетку</button></form>'
                     f'<p class="muted small">Що випаде — одразу поставиться качатись. Більше 👍 — більший шанс.</p></section>')
    elif won:
        parts.append(f'<div class="k-reel" id="kreel" data-names="{esc(names)}" hidden></div>')
    items = []
    for w in rows:
        v = votes_of(w)
        mine = uid in v
        meta = " · ".join(x for x in [w["tags"], kino.gb(w["size"] or 0), f"{w['seeders'] or 0} сідів",
                                      f"додав(-ла) {W.dirs.name(w['uid'])}"] if x)
        tl = (f'<a class="k-tl" href="{esc(w["details"])}" target="_blank" rel="noopener noreferrer">🔗 На Толоці</a>'
              if (w["details"] or "").startswith("https://toloka.to/") else "")
        can_del = uid == w["uid"] or is_admin(uid)
        items.append(
            f'<li class="k-rel"><div><b>{esc(w["title"])}{yr(w)}</b>'
            f'<span class="muted small">{esc(w["release"])}</span><span class="muted small">{esc(meta)}</span></div>'
            f'<div class="k-acts">'
            f'<form method="post" action="/kino/wish/{w["id"]}/vote"><input type="hidden" name="csrf" value="{esc(tok)}">'
            f'<button type="submit" class="k-vote{" on" if mine else ""}" aria-pressed="{"true" if mine else "false"}">'
            f'👍 {len(v)}</button></form>{tl}'
            f'<form method="post" action="/kino/wish/{w["id"]}/get" class="k-get"><input type="hidden" name="csrf" value="{esc(tok)}">'
            f'<button type="submit">⬇️ Качати</button></form>'
            + (f'<form method="post" action="/kino/wish/{w["id"]}/del" class="k-del"><input type="hidden" name="csrf" value="{esc(tok)}">'
               f'<button type="submit" class="k-x" aria-label="Прибрати {esc(w["title"])}">🗑️</button></form>' if can_del else "")
            + "</div></li>")
    parts.append('<section class="card"><h2>Хочемо подивитись</h2>'
                 + (f'<ul class="k-rels">{"".join(items)}</ul>' if items else
                    W.empty("Поки порожньо. Знайди фільм у пошуку на Толоці й натисни «⭐ У бажане».", "⭐"))
                 + "</section>")
    taken = core.db.q("SELECT * FROM kino_wish WHERE guild_id=? AND state='taken' ORDER BY ts DESC LIMIT 15", (W.guild_id(),))
    if taken:
        lis = "".join(f'<li>{esc(w["title"])} <a href="/kino/manage/{w["item_id"]}" class="muted small">→ у кінозалі</a></li>'
                      for w in taken)
        parts.append(f'<section class="card"><h2>Уже взяли</h2><ul class="k-taken">{lis}</ul></section>')
    return K.kpage("Список бажаного", "".join(parts), user)
