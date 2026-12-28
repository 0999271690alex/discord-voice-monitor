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
    if rows:
        avg = sum(s for _, s in rows) / len(rows)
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
    import kinonew
    back = "/kino/manage" if kinonew.on_tv() else "/kino/find"       # сайт: пошук і додавання — на «Пошуку»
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
    wid = core.db.x("INSERT INTO kino_wish(guild_id, uid, title, year, release, link, details, size, seeders, tags, ts, votes)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (W.guild_id(), user["id"], title, year, r.title, r.link, r.details, r.size, r.seeders,
                     " · ".join(kino.tags_for(r)), int(time.time()), json.dumps([user["id"]])))
    if kino.TMDB_TOKEN:
        _WP_COOL[wid] = time.monotonic() + 600
        K.spawn(wish_poster_fill([wid]))                 # постер — у фоні, без затримки відповіді
    K.flash(request, f"⭐ «{title}» у списку бажаного. Звідти можна качати одразу або покрутити рулетку." if kinonew.on_tv()
            else f"⭐ «{title}» додано в «Спільне». Звідти можна качати одразу або покрутити рулетку.")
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
    import kinonew
    if not kinonew.on_tv():                             # сайт: «Спільне» — вкладка «Улюбленого» (бот і закладки ведуть на /kino/wish)
        keep = {k: v for k, v in request.query_params.items() if k in ("won", "iid")}
        return RedirectResponse("/kino/fav?" + urlencode({"t": "wish", **keep}), status_code=303)
    return K.kpage("Список бажаного", await wish_body(request, user), user)


def wish_list(rows, uid: int, tok: str) -> str:
    """ТВ: список бажаного рядками (розмітка не змінюється)."""
    import kinonew
    ic = kinonew.bico
    items = []
    for w in rows:
        v = votes_of(w)
        mine = uid in v
        meta = " · ".join(x for x in [w["tags"], kino.gb(w["size"] or 0), f"{w['seeders'] or 0} сідів",
                                      f"додав(-ла) {W.dirs.name(w['uid'])}"] if x)
        tl = (f'<a class="k-tl" href="{esc(w["details"])}" target="_blank" rel="noopener noreferrer">{ic("link")}На Толоці</a>'
              if (w["details"] or "").startswith("https://toloka.to/") else "")
        can_del = uid == w["uid"] or is_admin(uid)
        items.append(
            f'<li class="k-rel"><div><b>{esc(w["title"])}{yr(w)}</b>'
            f'<span class="muted small">{esc(w["release"])}</span><span class="muted small">{esc(meta)}</span></div>'
            f'<div class="k-acts">'
            f'<form method="post" action="/kino/wish/{w["id"]}/vote"><input type="hidden" name="csrf" value="{esc(tok)}">'
            f'<button type="submit" class="k-vote{" on" if mine else ""}" aria-pressed="{"true" if mine else "false"}" '
            f'aria-label="Голос за «{esc(w["title"])}», голосів: {len(v)}">{ic("thumb")}{len(v)}</button></form>{tl}'
            f'<form method="post" action="/kino/wish/{w["id"]}/get" class="k-get"><input type="hidden" name="csrf" value="{esc(tok)}">'
            f'<button type="submit">{ic("dl")}Качати</button></form>'
            + (f'<form method="post" action="/kino/wish/{w["id"]}/del" class="k-del"><input type="hidden" name="csrf" value="{esc(tok)}">'
               f'<button type="submit" class="k-x" aria-label="Прибрати {esc(w["title"])}">{ic("trash", "")}</button></form>' if can_del else "")
            + "</div></li>")
    return ('<section class="card"><h2>Хочемо подивитись</h2>'
            + (f'<ul class="k-rels">{"".join(items)}</ul>' if items else
               W.empty("Поки порожньо. Знайди фільм у пошуку на Толоці й натисни «У бажане».", "⭐"))
            + "</section>")


# ─── Спільне (сайт): плитки ────────────────────────────────────────────────

_WP_COOL: dict[int, float] = {}         # id бажаного → до якого моменту (monotonic) не питати TMDB про постер
WP_PER_VIEW = 4                         # скільки постерів добирати за один показ сторінки


async def wish_poster_fill(ids: list[int]) -> None:
    """Постер із TMDB за назвою й роком → у колонку. Збій чи нема постера — плитка лишається градієнтною."""
    if not kino.TMDB_TOKEN:
        return
    async with httpx.AsyncClient() as c:
        for wid in ids:
            try:
                w = wish(wid)
                if not w or w["poster"] is not None:
                    continue
                found = [x for x in await kino.tmdb_search(w["title"], c)
                         if (x.get("poster") or "").startswith("https://image.tmdb.org/")]
                pick = next((x for x in found if w["year"] and x["year"] == w["year"]), None) \
                    or next((x for x in found if w["year"] and x["year"] and abs(x["year"] - w["year"]) <= 1), None) \
                    or (found[0] if found and not w["year"] else None)
                if pick:
                    core.db.x("UPDATE kino_wish SET poster=? WHERE id=? AND poster IS NULL", (pick["poster"], wid))
                else:
                    _WP_COOL[wid] = time.monotonic() + 6 * 3600     # TMDB не знає — не довбати щоразу
            except Exception:  # noqa: BLE001 — мережа/TMDB: спробуємо пізніше
                _WP_COOL[wid] = time.monotonic() + 600


def wish_tiles(rows, uid: int, tok: str) -> str:
    """Сайт: «Хочемо подивитись» плитками — постер, 👍, «Качати», голос, ⋯ (роздача, інші роздачі, прибрати)."""
    head = '<section class="card"><h2>Хочемо подивитись</h2>'
    if not rows:
        return (head + '<div class="empty kn-wempty"><span class="big" aria-hidden="true">⭐</span>'
                '<span>Поки порожньо. Знайди фільм у «Пошуку» і натисни «У бажане» біля потрібної роздачі.</span>'
                '<a class="kn-btn kn-pri" href="/kino/find">Знайти фільм</a>'
                '<a class="kn-all" href="/kino/fav?t=recs">або глянь «Що подивитись» <span aria-hidden="true">›</span></a></div></section>')
    hid = f'<input type="hidden" name="csrf" value="{esc(tok)}">'
    import kinonew
    ic = kinonew.bico
    cells = []
    for w in rows:
        v = votes_of(w)
        mine = uid in v
        title = w["title"]
        t = esc(title)
        find = "/kino/find?" + urlencode({"q": title})
        q = (w["tags"] or "").split(" · ")[0]
        wm = " ".join(x for x in (str(w["year"]) if w["year"] else "", f'<span class="k-q hd">{esc(q)}</span>' if q else "",
                                  esc(kino.gb(w["size"])) if w["size"] else "") if x)
        menu = (f'<div class="kn-mh"><b>{esc(w["release"])}</b>{w["seeders"] or 0} сідів</div>'
                + (f'<a class="kn-mi" role="menuitem" href="{esc(w["details"])}" target="_blank" rel="noopener noreferrer">'
                   f'{ic("link")}Роздача на Толоці</a>' if (w["details"] or "").startswith("https://toloka.to/") else "")
                + f'<a class="kn-mi" role="menuitem" href="{esc(find)}">{ic("search")}Інші роздачі</a>'
                + (f'<form method="post" action="/kino/wish/{w["id"]}/del" class="k-del" '
                   f'data-confirm="{esc(f"Прибрати «{title}» зі «Спільного»? Голоси за нього теж зникнуть. Додати знову можна через пошук.")}">{hid}'
                   f'<button type="submit" class="kn-mi kn-danger" role="menuitem">{ic("trash")}Прибрати зі «Спільного»</button></form>'
                   if uid == w["uid"] or is_admin(uid) else ""))
        lab = f"Голос за «{title}»"          # стан передає лише aria-pressed
        cells.append(
            f'<div class="kn-favc kn-wt"><a class="kn-card" href="{esc(find)}" aria-label="{esc(f"Інші роздачі: «{title}»")}"><span class="kn-pw">'
            + K.poster_html({"id": w["id"], "title": title, "poster": w["poster"]})
            + f'<span class="kn-tag">👍 {len(v)}</span></span><span class="kn-cn">{t}</span>'
            f'<span class="kn-cs kn-wm">{wm}</span>'
            f'<span class="kn-cs">додав(-ла) {esc(W.dirs.name(w["uid"]))}</span></a>'
            f'<details class="kn-dots"><summary class="kn-btn kn-ghost kn-round" aria-label="Ще дії: {t}">⋯</summary>'
            f'<div class="kn-menu" role="menu">{menu}</div></details>'
            f'<div class="kn-wact"><form method="post" action="/kino/wish/{w["id"]}/get" class="k-get">{hid}'
            f'<button type="submit" class="kn-btn kn-pri" aria-label="{esc(f"Качати «{title}»")}">Качати</button></form>'
            f'<form method="post" action="/kino/wish/{w["id"]}/vote">{hid}'
            f'<button type="submit" class="kn-btn kn-ghost kn-round{" kn-on" if mine else ""}" '
            f'aria-pressed="{"true" if mine else "false"}" aria-label="{esc(lab)}">{ic("thumb", "")}</button></form></div></div>')
    return (head + '<p class="kn-hint kn-wsort">Вгорі — ті, де більше 👍. Твій голос піднімає фільм і додає йому шансів у рулетці.</p>'
            f'<div class="kn-grid kn-wgrid">{"".join(cells)}</div></section>')



async def wish_body(request: Request, user: dict) -> str:
    import kinonew
    uid = user["id"]
    tok = K.csrf_token(request)
    rows = sorted(wish_rows(), key=lambda w: (-len(votes_of(w)), -w["ts"]))
    parts = [K.take_flash(request),
             W.head("⭐ Список бажаного" if kinonew.on_tv() else "Спільне: що хочемо подивитись разом", "Що хочемо подивитись — уже з вибраною роздачею. Голосуй 👍, качай одразу "
                    "або крути рулетку: що випаде, те й поставиться на скачку.",
                    (f'<a class="k-btn" href="/kino/manage">{kinonew.bico("search")}Знайти й додати</a>' if kinonew.on_tv() else
                     f'<a class="k-btn" href="/kino/find">{kinonew.bico("search")}Пошук</a>'))]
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
                     f'<p><a class="btn" href="/kino/manage/{won_iid}">{kinonew.bico("dl")}Вже качається — подивитись</a></p></section>')
    names = json.dumps([w["title"] for w in rows] or ([won["title"]] if won else []), ensure_ascii=False)
    if rows:
        parts.append(f'<section class="card k-roll" id="kroll"><div class="k-reel" id="kreel" data-names="{esc(names)}">'
                     f'<span>🎰<small>Крути — тут випаде фільм</small></span></div>'     # підпис зникає з першим же прокрутом (kino.js)
                     f'<form method="post" action="/kino/wish/roll" id="krollf"><input type="hidden" name="csrf" value="{esc(tok)}">'
                     f'<button type="submit" class="btn">{kinonew.bico("dice")}Крутити рулетку</button></form>'
                     f'<p class="muted small">Що випаде — одразу поставиться качатись. Більше 👍 — більший шанс.</p></section>')
    elif won:
        parts.append(f'<div class="k-reel" id="kreel" data-names="{esc(names)}" hidden></div>')
    if kinonew.on_tv():
        parts.append(wish_list(rows, uid, tok))
    else:
        need = [w["id"] for w in rows if w["poster"] is None and _WP_COOL.get(w["id"], 0) < time.monotonic()][:WP_PER_VIEW]
        if need and kino.TMDB_TOKEN:                      # постери старих записів — у фоні, не більше WP_PER_VIEW за показ
            for i in need:
                _WP_COOL[i] = time.monotonic() + 600
            K.spawn(wish_poster_fill(need))
        parts.append(wish_tiles(rows, uid, tok))
    taken = core.db.q("SELECT * FROM kino_wish WHERE guild_id=? AND state='taken' ORDER BY ts DESC LIMIT 15", (W.guild_id(),))
    if taken:
        lis = "".join(f'<li>{esc(w["title"])} <a href="/kino/manage/{w["item_id"]}" class="muted small">→ у кінозалі</a></li>'
                      for w in taken)
        parts.append(f'<section class="card"><h2>Уже взяли</h2><ul class="k-taken">{lis}</ul></section>')
    return "".join(parts)


# ─── Що подивитись (рекомендації) і «Подивитись пізніше» ────────────────────

import kinorecs  # noqa: E402

kinorecs.init(core.db)
RECS_BUSY = {"on": False}


def _hidden(tok: str) -> str:
    return f'<input type="hidden" name="csrf" value="{esc(tok)}">'


def later_form(tok: str, key: str, on: bool, back: str, **row) -> str:
    """Кнопка «Пізніше» / «У моєму списку» (форма, без JS)."""
    import kinonew                                      # тут, а не вгорі: kinonew сам імпортує цей модуль
    fields = "".join(f'<input type="hidden" name="{k}" value="{esc(str(v))}">' for k, v in row.items() if v is not None)
    return (f'<form method="post" action="/kino/later" class="k-laterf">{_hidden(tok)}'
            f'<input type="hidden" name="key" value="{esc(key)}"><input type="hidden" name="back" value="{esc(back)}">{fields}'
            f'<button type="submit" class="k-btn k-later{" on" if on else ""}" aria-pressed="{"true" if on else "false"}">'
            f'{kinonew.bico("check" if on else "hist")}<span>{"У моєму списку" if on else "Подивитись пізніше"}</span></button></form>')


def later_button(uid: int, it, tok: str) -> str:
    """На сторінці фільму/серіалу."""
    key = kinorecs.later_key(it["id"], None, None)
    return ('<div class="card k-latercard">'
            + later_form(tok, key, kinorecs.later_has(core.db, uid, key), f"/kino/{it['id']}", item_id=it["id"],
                         kind=it["kind"], tmdb_id=it["tmdb_id"], title=it["title"], year=it["year"], poster=it["poster"])
            + '<a class="muted small" href="/kino/later">Мій список →</a></div>')


def _poster(url: str | None, title: str) -> str:
    img = (f'<img src="{esc(url)}" alt="" loading="lazy" decoding="async">'
           if (url or "").startswith("https://image.tmdb.org/") else "")
    return f'<div class="k-poster g{len(title) % 8 + 1} mini">{img}<span class="k-ttl">{esc(title)}</span></div>'


def later_row(uid: int) -> str:
    """У каталозі під «Продовжити»: мій список (до 8)."""
    rows = kinorecs.later_list(core.db, W.guild_id(), uid)[:8]
    if not rows:
        return ""
    cards = []
    for r in rows:
        name = r["title"] + (f" ({r['year']})" if r["year"] else "")
        href = f"/kino/{r['iid']}" if r["iid"] else "/kino/later"
        note = "▶ можна дивитись" if r["iid"] else "ще нема в кінозалі"
        cards.append(f'<a class="k-cont" href="{href}">{_poster(r["poster"], r["title"])}'
                     f'<span><b>{esc(name)}</b><span class="muted small">{note}</span></span></a>')
    return (f'<section class="card"><h2>🕓 Мій список <a class="muted small" href="/kino/later">усе →</a></h2>'
            f'<div class="k-conts">{"".join(cards)}</div></section>')


@app.post("/kino/later")
async def later_post(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    f = {k: (v or [""])[0] for k, v in (form or {}).items()}
    back = f.get("back") or "/kino/later"
    if not back.startswith("/kino"):
        back = "/kino/later"
    key = f.get("key", "")[:40]
    if form is None or not key:
        return RedirectResponse(back, status_code=303)

    def num(k):
        try:
            return int(f.get(k) or 0) or None
        except ValueError:
            return None
    on = kinorecs.later_toggle(core.db, user["id"], key, item_id=num("item_id"), kind=(f.get("kind") or "movie")[:10],
                               tmdb_id=num("tmdb_id"), title=f.get("title", "")[:200], year=num("year"),
                               poster=f.get("poster", "")[:300] or None)
    K.flash(request, "🕓 Додано в «Мій список»." if on else "Прибрано з «Мого списку».")
    return RedirectResponse(back, status_code=303)


@app.get("/kino/later", response_class=HTMLResponse)
async def later_page(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    import kinonew
    if kinonew.is_new(user["id"]):                      # у новому вигляді «Мій список» — вкладка «Улюблене»
        return RedirectResponse("/kino/fav", status_code=303)
    tok = K.csrf_token(request)
    rows = kinorecs.later_list(core.db, W.guild_id(), user["id"])
    items = []
    for r in rows:
        name = r["title"] + (f" ({r['year']})" if r["year"] else "")
        if r["iid"]:
            act = f'<a class="btn" href="/kino/{r["iid"]}">▶ Дивитись</a>'
        else:
            act = (f'<a class="k-btn" href="{kinonew.add_url(r["title"])}">🔎 Знайти на Толоці</a>')
        items.append(f'<li class="k-rec">{_poster(r["poster"], r["title"])}<div><b>{esc(name)}</b>'
                     f'<span class="muted small">{"є в кінозалі" if r["iid"] else "ще нема в кінозалі"}</span>'
                     f'<div class="k-acts">{act}{later_form(tok, r["key"], True, "/kino/later")}</div></div></li>')
    body = (K.take_flash(request)
            + W.head("🕓 Мій список", "Що збираєшся подивитись. Бачиш лише ти. Додається кнопкою «🕓 Подивитись пізніше» "
                     "на сторінці фільму чи в «💡 Що подивитись».", '<a class="k-btn" href="/kino/recs">💡 Що подивитись</a>')
            + (f'<section class="card"><ul class="k-recs">{"".join(items)}</ul></section>' if items else
               W.empty("Поки порожньо. Відкрий фільм і натисни «🕓 Подивитись пізніше».", "🕓")))
    return K.kpage("Мій список", body, user)


def rec_card(tok: str, uid: int, kind: str, tid: int, title: str, year, poster, rating, because: list, rel: dict | None,
             wish_ok: bool = False) -> str:
    name = title + (f" ({year})" if year else "")
    why = f'<span class="muted small">Бо сподобалось: {esc(", ".join(because[:3]))}</span>' if because else ""
    if rel:
        vt = kino.voices_text(rel.get("voices"))
        avail = (f'<span class="k-recrel">✅ Є на Толоці з українською: {esc(rel.get("tags") or "")} · {kino.gb(rel.get("size") or 0)}'
                 + (f' · 🎙 {esc(vt)}' if vt else "") + '</span>')
    else:
        avail = ""
    key = kinorecs.later_key(None, kind, tid)
    acts = later_form(tok, key, kinorecs.later_has(core.db, uid, key), "/kino/recs", kind=kind, tmdb_id=tid,
                      title=title, year=year, poster=poster)
    if rel and wish_ok:
        acts += (f'<form method="post" action="/kino/recs/{kind}/{tid}/wish">{_hidden(tok)}'
                 f'<button type="submit" class="k-btn">⭐ У бажане</button></form>')
    import kinonew
    acts += f'<a class="k-btn" href="{kinonew.add_url(title)}">🔎 Роздачі</a>'
    tm = f"https://www.themoviedb.org/{'tv' if kind == 'series' else 'movie'}/{tid}"
    return (f'<li class="k-rec">{_poster(poster, title)}<div><b>{esc(name)}</b>'
            f'<span class="small">{"📺 серіал" if kind == "series" else "🎬 фільм"} · ★ {str(rating).replace(".", ",")} · '
            f'<a href="{tm}" target="_blank" rel="noopener noreferrer">TMDB ↗</a></span>{why}{avail}'
            f'<div class="k-acts">{acts}</div></div></li>')


@app.get("/kino/recs", response_class=HTMLResponse)
async def recs_page(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    import kinonew                                     # новий вигляд — постерами (імпорт тут: kinonew імпортує kinofun)
    if kinonew.is_new(user["id"]):
        return await kinonew.recs(request, user)
    uid, gid = user["id"], W.guild_id()
    tok = K.csrf_token(request)
    last = kinorecs.last_refresh(core.db, gid)
    if (not last or time.time() - last > 3 * 86400) and not RECS_BUSY["on"] and kino.TMDB_TOKEN:
        K.spawn(recs_refresh_job())                              # давно не рахували — оновити у фоні
    try:
        mine = await kinorecs.candidates(core.db, gid, uid, 12)
    except (httpx.HTTPError, ValueError):
        mine = []
    club_rows = kinorecs.club(core.db, gid)
    rel_of = {(r["kind"], r["tmdb_id"]): json.loads(r["rel"]) for r in club_rows if r["rel"]}
    parts = [K.take_flash(request), W.head(
        "💡 Що подивитись", "Підбираю за тим, що вам сподобалось: оцінки ⭐ серій і фільмів та перегляди. "
        "Чим більше оцінок — тим точніше.",
        f'<a class="k-btn" href="/kino/later">🕓 Мій список</a>'
        f'<form method="post" action="/kino/recs/refresh" class="k-inl">{_hidden(tok)}'
        f'<button type="submit" class="k-btn"{" disabled" if RECS_BUSY["on"] else ""}>'
        f'{"⏳ Оновлюю…" if RECS_BUSY["on"] else "🔄 Оновити"}</button></form>')]
    if mine:
        cards = "".join(rec_card(tok, uid, p["kind"], p["tmdb_id"], p["title"], p["year"], p["poster"], p["rating"],
                                 p["because"], rel_of.get((p["kind"], p["tmdb_id"])), True) for p in mine)
        parts.append(f'<section class="card"><h2>Для тебе</h2><p class="muted small">За твоїми оцінками й переглядами.</p>'
                     f'<ul class="k-recs">{cards}</ul></section>')
    else:
        parts.append('<section class="card"><h2>Для тебе</h2><p class="muted">Поки замало даних: оціни ⭐ кілька серій '
                     'чи фільмів, які подивився(-лась), — і тут зʼявляться поради саме для тебе.</p></section>')
    if club_rows:
        avail = [r for r in club_rows if r["rel"]][:12]
        cards = "".join(rec_card(tok, uid, r["kind"], r["tmdb_id"], r["title"], r["year"], r["poster"], r["rating"],
                                 json.loads(r["because"] or "[]"), json.loads(r["rel"]), True) for r in avail)
        upd = time.strftime("%d.%m %H:%M", time.localtime(last)) if last else "—"
        parts.append(f'<section class="card"><h2>Для всього клубу · є на Толоці з українською</h2>'
                     f'<p class="muted small">Перевірено {upd}. Раз на тиждень бот кидає це в Discord.</p>'
                     + (f'<ul class="k-recs">{cards}</ul>' if cards else
                        '<p class="muted">Серед порад клубу поки нічого не знайшлось з українською на Толоці.</p>')
                     + '</section>')
    elif RECS_BUSY["on"]:
        parts.append('<section class="card"><p>⏳ Шукаю поради для клубу на Толоці — хвилинка, онови сторінку.</p></section>')
    return K.kpage("Що подивитись", "".join(parts), user)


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


@app.post("/kino/recs/{kind}/{tid:int}/wish")
async def recs_wish(request: Request, kind: str, tid: int):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    rows = core.db.q("SELECT * FROM kino_recs WHERE guild_id=? AND kind=? AND tmdb_id=?", (W.guild_id(), kind, tid))
    if form is None or not rows or not rows[0]["rel"]:
        K.flash(request, "❌ Не знайшов роздачу — натисни «🔎 Роздачі» й вибери сам(-а).")
        return RedirectResponse("/kino/recs", status_code=303)
    r, rel = rows[0], json.loads(rows[0]["rel"])
    if core.db.q("SELECT 1 FROM kino_wish WHERE guild_id=? AND release=? AND state='open'", (W.guild_id(), rel["title"])):
        K.flash(request, "⭐ Це вже є в списку бажаного.")
    else:
        core.db.x("INSERT INTO kino_wish(guild_id, uid, title, year, release, link, details, size, seeders, tags, ts, votes, poster)"
                  " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (W.guild_id(), user["id"], r["title"], r["year"], rel["title"], rel["link"], rel["details"],
                   rel["size"], rel["seeders"], rel["tags"], int(time.time()), json.dumps([user["id"]]),
                   r["poster"] if (r["poster"] or "").startswith("https://image.tmdb.org/") else None))
        K.flash(request, f"⭐ «{r['title']}» у списку бажаного — звідти качати або в рулетку.")
    return RedirectResponse("/kino/recs", status_code=303)
