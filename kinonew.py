"""Новий вигляд кінозалу (макет F): меню значками зліва, «Афіша», списки «Серіали» й «Роздаємо»,
пошук одразу «у нас + TMDB» і сторінка фільму, зібрана на льоту з TMDB (трейлер, актори, «Скачати нам»).

Старий вигляд лишається: вибір зберігається на людину в kino_ui (той самий і в програмі на ТВ/телефоні).
Хто ще не вибирав — бачить у старому вигляді пропозицію «Спробувати новий» (і «Пізніше» — тиждень тиші).
Підключається з kinoweb.kpage (оболонка) і kinoweb.kino_catalog (Афіша). Inline-стилів немає (CSP).
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import kino
import kino_engine
import kinotmdb
import kinoweb as K
import web as W
from web import app, core, esc

core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_ui(uid INTEGER PRIMARY KEY, v TEXT, light INTEGER DEFAULT 0, offer INTEGER DEFAULT 0);
""")
OFFER_AGAIN = 7 * 86400          # «Пізніше» / повернувся на старий — знову запропонуємо через тиждень


# ─── Вибір вигляду ─────────────────────────────────────────────────────────

def pref(uid: int) -> dict:
    r = core.db.q("SELECT * FROM kino_ui WHERE uid=?", (uid,)) if uid else []
    return dict(r[0]) if r else {"uid": uid, "v": None, "light": 0, "offer": 0}


def is_new(uid: int) -> bool:
    return bool(uid) and pref(uid)["v"] == "new"


def set_pref(uid: int, **kw) -> None:
    p = pref(uid)
    p.update(kw)
    core.db.x("INSERT OR REPLACE INTO kino_ui(uid, v, light, offer) VALUES(?,?,?,?)",
              (uid, p["v"], int(p["light"] or 0), int(p["offer"] or 0)))


def want_offer(uid: int) -> bool:
    p = pref(uid)
    return bool(uid) and p["v"] != "new" and time.time() - (p["offer"] or 0) > OFFER_AGAIN


def _safe_next(n: str) -> str:
    return n if n.startswith("/kino") and not n.startswith("//") and "\\" not in n else "/kino"


@app.post("/kino/ui")
async def kino_ui_set(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    if form is None:
        return RedirectResponse("/kino", status_code=303)
    v = (form.get("v") or [""])[0]
    uid = user["id"]
    now = int(time.time())
    if v in ("new", "old"):
        set_pref(uid, v=v, offer=now)
        core.log.info("kino: %s switched to %s look", uid, v)
    elif v == "later":
        set_pref(uid, offer=now)
    elif v == "theme":
        set_pref(uid, light=0 if pref(uid)["light"] else 1)
    return RedirectResponse(_safe_next((form.get("next") or ["/kino"])[0]), status_code=303)


def _form(v: str, label: str, cls: str, nxt: str, inner: str = "") -> str:
    req = K.REQ.get()
    tok = K.csrf_token(req) if req is not None else ""
    return (f'<form method="post" action="/kino/ui" class="kn-f"><input type="hidden" name="csrf" value="{esc(tok)}">'
            f'<input type="hidden" name="v" value="{v}"><input type="hidden" name="next" value="{esc(nxt)}">'
            f'<button type="submit" class="{cls}">{inner}{label}</button></form>')


# ─── Оболонка: меню зліва ───────────────────────────────────────────────────

def ico(d: str, size: int = 24) -> str:
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="{d}"/></svg>')


I = {
    "search": "M11 4a7 7 0 1 0 0 14a7 7 0 1 0 0-14zM20 20l-4-4",
    "home": "M3 11l9-7 9 7v9h-6v-6H9v6H3z",
    "series": "M3 6h18v13H3zM8 2l4 4 4-4",
    "seed": "M12 21V11M12 11c0-4 3-7 8-7 0 5-3 7-8 7zM12 14c0-3-2-5-7-5 0 4 2 5 7 5z",
    "hist": "M12 7v5l3 2M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0z",
    "add": "M12 5v14M5 12h14",
    "more": "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
    "rating": "M4 20V11M10 20V5M16 20v-6M2 20h20",
    "fav": "M12 20s-7-4.4-7-9.6A4 4 0 0 1 12 8a4 4 0 0 1 7 2.4C19 15.6 12 20 12 20z",
    "wish": "M12 3l2.8 5.7 6.2.9-4.5 4.4 1 6.2L12 17.3 6.5 20.2l1-6.2L3 9.6l6.2-.9z",
    "recs": "M12 3l2.4 6.6L21 12l-6.6 2.4L12 21l-2.4-6.6L3 12l6.6-2.4z",
    "dice": "M7 4h10a3 3 0 0 1 3 3v10a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3zM9 9h.01M15 15h.01",
    "quality": "M4 7h10M18 7h2M4 17h2M10 17h10M14 5v4M6 15v4",
    "app": "M3 5h18v11H3zM8 20h8M12 16v4",
    "old": "M9 14L4 9l5-5M4 9h11a5 5 0 0 1 0 10h-3",
    "sun": "M12 8a4 4 0 1 0 0 8a4 4 0 1 0 0-8zM12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4",
    "moon": "M21 13A9 9 0 1 1 11 3a7 7 0 0 0 10 10z",
    "play": "M7 4l13 8-13 8z",
    "stats": "M3 3v18h18M7 15l4-4 3 3 6-6",
    "out": "M15 4h4v16h-4M10 8l-4 4 4 4M6 12h11",
}
RAIL = [("/kino/find", "search", "Пошук"), ("/kino", "home", "Афіша"), ("/kino/series", "series", "Серіали"),
        ("/kino/seeds", "seed", "Роздаємо"), ("/kino/history", "hist", "Історія"), ("/kino/manage", "add", "Додати фільм")]
MORE = [("/kino/torrents", "rating", "Рейтинг роздач", "що роздаємо, скільки роздали"),
        ("/kino/later", "fav", "Улюблене", "мій список «подивитись пізніше»"),
        ("/kino/wish", "wish", "Спільне бажане", "що хочемо всі, з голосами"),
        ("/kino/recs", "recs", "Що подивитись", "підбірки під тебе"),
        ("/kino/wish#kroll", "dice", "Рулетка", "випадковий фільм на вечір"),
        ("/kino/quality", "quality", "Якість і стиснення", "що ми робимо з файлами"),
        ("/kino/app", "app", "Програма для ТВ і телефону", "завантажити й оновити")]


def _active(path: str) -> str:
    if path == "/kino":
        return "/kino"
    for pre, key in (("/kino/find", "/kino/find"), ("/kino/t/", "/kino/find"), ("/kino/series", "/kino/series"),
                     ("/kino/seed", "/kino/seeds"), ("/kino/history", "/kino/history"), ("/kino/manage", "/kino/manage")):
        if path.startswith(pre):
            return key
    return ""


def shell(body: str, uid: int) -> str:
    path = W._path.get().split("?")[0]
    full = W._path.get()
    act = _active(path)
    light = bool(pref(uid)["light"])
    items = "".join(f'<a class="kn-i{" on" if href == act else ""}" href="{href}" aria-label="{name}"'
                    f'{" aria-current=page" if href == act else ""}{" data-kn=search" if key == "search" else ""}>'
                    f'{ico(I[key])}<span class="kn-l">{name}</span></a>' for href, key, name in RAIL)
    more_on = any(path.startswith(h.split("#")[0]) for h, *_ in MORE)
    fly = "".join(f'<a class="kn-fi" role="menuitem" href="{href}"><span class="kn-fic">{ico(I[key])}</span>'
                  f'<span class="kn-ft"><b>{name}</b><small>{sub}</small></span></a>' for href, key, name, sub in MORE)
    fly += (f'<a class="kn-fi kn-fold" href="/">{ico(I["stats"]).replace("<svg", "<svg class=kn-fic", 1)}'
            f'Статистика серверу</a><a class="kn-fi" href="/logout">{ico(I["out"]).replace("<svg", "<svg class=kn-fic", 1)}'
            f'Вийти · {esc(W.dirs.name(uid))}</a>')
    fly += _form("old", "Повернути старий вигляд", "kn-fi", full,
                 f'<span class="kn-fic">{ico(I["old"])}</span>')
    theme = _form("theme", f'<span class="kn-l">{"Темна тема" if light else "Світла тема"}</span>', "kn-i kn-theme", full,
                  ico(I["moon" if light else "sun"]))
    return (f'<div class="kn">'
            f'<nav class="kn-rail" aria-label="Меню кінозалу"><div class="kn-rin">'
            f'<a class="kn-logo" href="/kino" aria-label="Кінозал — на Афішу"><span class="kn-k">К</span>'
            f'<span class="kn-l">Кінозал</span></a>{items}<hr class="kn-hr">'
            f'<details class="kn-more"><summary class="kn-i{" on" if more_on else ""}" aria-label="Ще: рейтинг, улюблене, рулетка, програма">{ico(I["more"])}'
            f'<span class="kn-l">Ще</span><span class="kn-l kn-arr" aria-hidden="true">›</span></summary>'
            f'<div class="kn-fly"><div class="kn-box" role="menu">{fly}</div></div></details>'
            f'{theme}</div></nav>'
            f'<div class="kn-main">{body}</div></div>'
            '<div class="kn-sov" id="knsov" hidden><div class="kn-sbg" data-close="1"></div>'
            '<div class="kn-sbox" role="dialog" aria-label="Пошук"><form class="kn-sin" method="get" action="/kino/find">'
            f'{ico(I["search"])}<input name="q" id="knq" autocomplete="off" placeholder="Назва фільму чи серіалу — у нас і на TMDB" '
            'aria-label="Що шукаємо"><span class="kn-shint">у нас + TMDB</span>'
            '<button type="button" class="kn-x" data-close="1" aria-label="Закрити пошук">✕</button></form>'
            '<div id="knres" class="kn-res" aria-live="polite"><p class="kn-hint">Почни вводити назву — покажу, що є в нас, '
            'а чого нема — знайду на TMDB зі сторінкою, трейлером і кнопкою «Скачати нам».</p></div></div></div>')


def offer(nxt: str) -> str:
    """Пропозиція в старому вигляді — карткою вгорі сторінки (не поверх плеєра)."""
    return ('<aside class="kn-offer" aria-label="Новий вигляд кінозалу"><div class="kn-otx"><b>🎬 Новий вигляд кінозалу</b>'
            '<span>Меню зліва, пошук одразу в нас і на TMDB зі сторінкою й трейлером, окремі списки серіалів і роздач. '
            'Повернутись на старий можна будь-коли — у меню «Ще».</span></div><div class="kn-oact">'
            + _form("new", "Спробувати", "kn-btn kn-pri", nxt) + _form("later", "Пізніше", "kn-btn kn-ghost", nxt)
            + '</div></aside>')


def wrap(doc: str, body_new: bool, uid: int) -> str:
    """Підміна в готовому HTML сторінки: стилі/скрипт нового вигляду, клас для теми й повної ширини."""
    extra = (f'<link rel="stylesheet" href="{W.asset("kino2.css")}">'
             f'<script src="{W.asset("kino2.js")}" defer></script>')
    doc = doc.replace("</head>", extra + "\n</head>", 1)
    if body_new:
        cls = "kn-body kn-light" if pref(uid)["light"] else "kn-body"
        doc = doc.replace("<body>", f'<body class="{cls}">', 1).replace('<main id="main"', '<main id="main" class="knm"', 1)
    return doc


# ─── Дані для карток ────────────────────────────────────────────────────────

def _backdrop(it) -> str | None:
    """Фон з кешу TMDB (без запиту в мережу)."""
    if not it["tmdb_id"]:
        return None
    r = core.db.q("SELECT data FROM kino_tmdb WHERE key=?", (f"{it['kind'] or 'movie'}:{it['tmdb_id']}:3",))
    try:
        return json.loads(r[0]["data"]).get("backdrop") if r else None
    except (ValueError, AttributeError):
        return None


def _ready_groups(gid: int, kind: str | None = None) -> list[tuple[dict, list]]:
    rows = core.db.q("SELECT * FROM kino_items WHERE guild_id=? AND state='ready' ORDER BY COALESCE(ready_ts, ts) DESC",
                     (gid,))
    groups: dict = {}
    order = []
    for it in rows:
        gk = kino_engine.group_key(it)
        if gk not in groups:
            order.append(gk)
        groups.setdefault(gk, []).append(it)
    out = [(groups[gk][0], groups[gk]) for gk in order]
    return [x for x in out if kind is None or (x[0]["kind"] or "movie") == kind]


def _seen_counts() -> dict[int, set]:
    seen: dict[int, set] = {}
    for r in core.db.q("SELECT DISTINCT item_id, uid FROM kino_watch"):
        seen.setdefault(r["item_id"], set()).add(r["uid"])
    return seen


def card(href: str, it, tag: str = "", sub: str = "", extra: str = "") -> str:
    name = it["title"] + (f" ({it['year']})" if it["year"] else "")
    return (f'<a class="kn-card" href="{esc(href)}" data-name="{esc(name.lower())}"><span class="kn-pw">{K.poster_html(it)}'
            f'{f"<span class=kn-tag>{tag}</span>" if tag else ""}{extra}</span>'
            f'<span class="kn-cn">{esc(it["title"])}</span><span class="kn-cs">{esc(sub)}</span></a>')


def item_card(it, grp: list, seen: dict) -> str:
    files = [f for x in grp for f in K.meta_of(x).get("files", [])]
    tag = ""
    if any("2160" in (K.quality(f) or "") or (f.get("height") or 0) >= 2000 for f in files):
        tag = "4K"
    elif (it["kind"] or "") == "series":
        tag = f"{len(files)} сер."
    n_seen = len(set().union(*(seen.get(x["id"], set()) for x in grp)))
    sub = " · ".join(b for b in (str(it["year"] or ""), "серіал" if it["kind"] == "series" else "",
                                 f"👁 {n_seen}" if n_seen else "") if b)
    return card(f"/kino/{it['id']}", it, tag, sub)


async def seeds() -> list[dict]:
    if not kino_engine.SEED_ON:
        return []
    c = K._seed_cache
    if time.monotonic() - c["ts"] > 60:
        try:
            c["list"] = await asyncio.wait_for(kino_engine.seed_list(core.db), 8)
        except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError, ValueError):
            pass
        c["ts"] = time.monotonic()
    return c["list"]


def seed_card(grp: list) -> str:
    x = K.seed_main(grp)
    it, _ = K.seed_item(x)
    pct = int(100 * x["progress"])
    if any(v.get("iid") for v in grp):
        tag = "✓ у кінозалі"
    elif pct < 100:
        tag = f"⬇ {pct}%"
    else:
        tag = "🌱 " + K.seed_until(x)
    sub = " · ".join(b for b in (str(it["year"] or ""), f"{len(grp)} варіанти" if len(grp) > 1 else kino.gb(x["size"])) if b)
    return card(f"/kino/seed/{x['hash']}", it, tag, sub)


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} {few}"
    return f"{n} {many}"


def _head(title: str, sub: str = "", right: str = "") -> str:
    return (f'<header class="kn-h"><h1>{esc(title)}</h1>{f"<span class=kn-hs>{sub}</span>" if sub else ""}'
            f'<span class="kn-sp"></span>{right}</header>')


SEARCH_BOX = ('<form class="kn-hq" method="get" action="/kino/find" role="search">'
              + ico(I["search"], 18) + '<input name="q" placeholder="Пошук — у нас і на TMDB" aria-label="Пошук" '
              'data-kn="search"></form>')


def _busy_html(gid: int) -> str:
    busy = core.db.q("SELECT * FROM kino_items WHERE guild_id=? AND state IN ('meta','choosing','downloading','processing') "
                     "ORDER BY id DESC", (gid,))
    if not busy:
        return ""
    rows = []
    for it in busy:
        pct = int(100 * (it["pct"] or 0))
        what = {"downloading": "качається", "processing": "готую до перегляду",
                "choosing": "чекає вибору серій"}.get(it["state"], "готую торент")
        rows.append(f'<a class="kn-dl" href="/kino/manage/{it["id"]}"><b>{esc(it["title"])}</b>'
                    f'<span class="kn-cs">{what} · {esc(W.dirs.name(it["added_by"]))}</span>'
                    f'<span class="bar"><i class="w{pct}"></i></span><span class="kn-pct">{pct}%</span></a>')
    return f'<section class="kn-sec"><h2>Зараз готується</h2><div class="kn-dls">{"".join(rows)}</div></section>'


def _continue_html(uid: int, kind: str | None = None) -> str:
    mine = core.db.q("SELECT w.*, k.title FROM kino_watch w JOIN kino_items k ON k.id=w.item_id "
                     "WHERE w.uid=? AND k.state='ready' AND w.pos>60 AND w.pos<w.dur*0.93 ORDER BY w.ts DESC LIMIT 12",
                     (uid,))
    cards = []
    for w in mine:
        it = K.item(w["item_id"])
        if not it or (kind and (it["kind"] or "movie") != kind) or len(cards) >= 6:
            continue
        f = next((x for x in K.meta_of(it).get("files", []) if x["n"] == w["n"]), {})
        ep = K.ep_label(f, w["n"]) + " · " if it["kind"] == "series" else ""
        pct = int(100 * w["pos"] / w["dur"]) if w["dur"] else 0
        cards.append(f'<a class="kn-cont" href="/kino/{it["id"]}?n={w["n"]}">{K.poster_html(it, "mini")}'
                     f'<span class="kn-ct"><b>{esc(it["title"])}</b><span class="kn-cs">{esc(ep)}продовжити з {K.fmt_time(w["pos"])}</span>'
                     f'<span class="bar k-thin"><i class="w{pct}"></i></span></span></a>')
    if not cards:
        return ""
    title = "Дивлюсь зараз" if kind == "series" else "Продовжити"
    return f'<section class="kn-sec"><h2>{title}</h2><div class="kn-row">{"".join(cards)}</div></section>'


# ─── Афіша ──────────────────────────────────────────────────────────────────

async def catalog(request: Request, user: dict) -> HTMLResponse:
    uid, gid = user["id"], W.guild_id()
    groups = _ready_groups(gid)
    seen = _seen_counts()
    parts = [K.take_flash(request), _head("Афіша", plural(len(groups), "назва", "назви", "назв"), SEARCH_BOX)]
    if not K.via_tailnet(request):
        parts.append(K.tailnet_note())
    if groups:                                         # мозаїка: найновіше велике + чотири поруч
        top = groups[:5]
        it, grp = top[0]
        bd = _backdrop(it)
        img = (f'<img class="kn-bd" src="{esc(bd)}" alt="" decoding="async">' if bd
               else K.poster_html(it, "kn-bdp"))
        meta = " · ".join(b for b in (str(it["year"] or ""), "серіал" if it["kind"] == "series" else "фільм") if b)
        small = "".join(item_card(x, g, seen) for x, g in top[1:])
        parts.append(f'<section class="kn-mosaic"><a class="kn-big" href="/kino/{it["id"]}">{img}<span class="kn-bigtx">'
                     f'<span class="kn-kick">Новинка</span><b>{esc(it["title"])}</b><span>{esc(meta)}</span>'
                     f'<span class="kn-btn kn-pri">▶ Дивитись разом</span></span></a><div class="kn-four">{small}</div></section>')
    parts.append(_continue_html(uid))
    parts.append(_busy_html(gid))
    if len(groups) > 5:
        cards = "".join(item_card(x, g, seen) for x, g in groups[5:])
        parts.append(f'<section class="kn-sec"><h2>Усе в кінозалі</h2><div class="kn-grid">{cards}</div></section>')
    elif not groups:
        parts.append(W.empty("Поки порожньо. Знайди щось через «Пошук» зліва.", "🍿"))
    lst = await seeds()
    if lst:
        grs = K.seed_groups(lst)
        cards = "".join(seed_card(g) for g in grs[:6])
        parts.append(f'<section class="kn-sec"><h2>Роздаємо <span class="kn-q" tabindex="0" aria-label="Що таке роздача">?'
                     '<span role="tooltip">Наш роздавач сам бере популярне з Толоки й роздає. Дивитись можна одразу; '
                     'через кілька днів роздача зникне, якщо не натиснути «Забрати назавжди».</span></span>'
                     f'<a class="kn-all" href="/kino/seeds">Усі {len(grs)} ›</a></h2><div class="kn-grid">{cards}</div></section>')
    return K.kpage("Кінозал", "".join(parts), user)


# ─── Серіали ────────────────────────────────────────────────────────────────

SORTS_SER = [("new", "Нові"), ("az", "За назвою"), ("pop", "Найбільше дивились")]


def _sort_pills(base: str, cur: str, opts: list) -> str:
    return '<nav class="kn-pills" aria-label="Сортування">' + "".join(
        f'<a href="{base}?s={k}"{" aria-current=true class=on" if k == cur else ""}>{v}</a>' for k, v in opts) + "</nav>"


@app.get("/kino/series", response_class=HTMLResponse)
async def kino_series(request: Request, s: str = "new"):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    s = s if s in dict(SORTS_SER) else "new"
    groups = _ready_groups(W.guild_id(), "series")
    seen = _seen_counts()
    if s == "az":
        groups.sort(key=lambda g: (g[0]["title"] or "").lower())
    elif s == "pop":
        groups.sort(key=lambda g: -len(set().union(*(seen.get(x["id"], set()) for x in g[1]))))
    parts = [_head("Серіали", plural(len(groups), "серіал", "серіали", "серіалів") + " у кінозалі", SEARCH_BOX), _continue_html(user["id"], "series")]
    cards = "".join(item_card(x, g, seen) for x, g in groups)
    parts.append(f'<section class="kn-sec"><div class="kn-sh"><h2>Усі серіали</h2>{_sort_pills("/kino/series", s, SORTS_SER)}</div>'
                 + (f'<div class="kn-grid">{cards}</div>' if cards else
                    '<p class="muted">Серіалів ще нема — знайди через «Пошук».</p>') + '</section>')
    return K.kpage("Серіали", "".join(parts), user)


# ─── Роздаємо ───────────────────────────────────────────────────────────────

SORTS_SEED = [("soon", "Скоро зникнуть"), ("new", "Нові"), ("pop", "Найпопулярніші")]


@app.get("/kino/seeds", response_class=HTMLResponse)
async def kino_seeds(request: Request, s: str = "new"):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    s = s if s in dict(SORTS_SEED) else "new"
    lst = await seeds()
    grs = K.seed_groups(lst)
    if s == "soon":
        grs.sort(key=lambda g: K.seed_main(g)["added"])
    elif s == "pop":
        grs.sort(key=lambda g: -sum(v["leech"] + v["seeds"] for v in g))
    total = sum(x["size"] for x in lst)
    up = sum(x["uploaded"] for x in lst)
    sub = f"{len(grs)} назв · {kino.gb(total)} · роздали {kino.gb(up)}" if lst else ""
    parts = [_head("Роздаємо", sub, '<a class="kn-btn kn-ghost" href="/kino/torrents">Рейтинг роздач ›</a>'),
             '<p class="kn-lead">Популярне з Толоки, яке наш роздавач зараз роздає. Дивитись можна одразу; '
             'сподобалось — на сторінці «Забрати назавжди», і воно лишиться в кінозалі.</p>']
    cards = "".join(seed_card(g) for g in grs)
    parts.append(f'<section class="kn-sec"><div class="kn-sh"><h2>Усі роздачі</h2>{_sort_pills("/kino/seeds", s, SORTS_SEED)}</div>'
                 + (f'<div class="kn-grid">{cards}</div>' if cards else
                    '<p class="muted">Зараз порожньо — роздавач візьме щось нове протягом кількох годин.</p>') + '</section>')
    parts.append(_busy_html(W.guild_id()))
    return K.kpage("Роздаємо", "".join(parts), user)


# ─── Пошук: у нас + TMDB ────────────────────────────────────────────────────

def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower().replace("ё", "е") if ch.isalnum() or ch == " ")


async def find_html(q: str, uid: int) -> str:
    q = q.strip()[:100]
    if len(q) < 2:
        return '<p class="kn-hint">Введи хоча б дві літери.</p>'
    nq = _norm(q)
    gid = W.guild_id()
    ours, our_tm = [], set()
    for it, grp in _ready_groups(gid):
        our_tm.update((x["kind"] or "movie", x["tmdb_id"]) for x in grp if x["tmdb_id"])
        if nq in _norm(f'{it["title"]} {it["year"] or ""}'):
            ours.append(it)
    for it in core.db.q("SELECT kind, tmdb_id FROM kino_items WHERE guild_id=? AND state!='removed' AND tmdb_id", (gid,)):
        our_tm.add((it["kind"] or "movie", it["tmdb_id"]))
    seed_rows = []
    for grp in K.seed_groups(await seeds()):
        x = K.seed_main(grp)
        it, name = K.seed_item(x)
        if it["tmdb_id"]:
            our_tm.add((it["kind"], it["tmdb_id"]))
        if nq in _norm(name):
            seed_rows.append((x, it))
    tm = []
    try:
        async with httpx.AsyncClient() as c:
            tm = await asyncio.wait_for(kino.tmdb_search(q, c), 8)
    except (httpx.HTTPError, asyncio.TimeoutError, kino.KinoError, ValueError):
        pass
    tm = [t for t in tm if (t["kind"], t["id"]) not in our_tm]

    def row(href: str, poster: str | None, title: str, sub: str, right: str, cls: str = "kn-r") -> str:
        img = f'<img src="{esc(poster)}" alt="" loading="lazy">' if poster else ""
        return (f'<a class="{cls}" href="{esc(href)}"><span class="kn-rp">{img}</span><span class="kn-rt"><b>{esc(title)}</b>'
                f'<small>{esc(sub)}</small></span>{right}</a>')

    out = []
    if ours or seed_rows:
        rows = [row(f"/kino/{it['id']}", it["poster"], it["title"],
                    " · ".join(b for b in (str(it["year"] or ""), "серіал" if it["kind"] == "series" else "фільм") if b),
                    '<span class="kn-rb">у кінозалі</span><span class="kn-go">Відкрити ›</span>') for it in ours[:6]]
        rows += [row(f"/kino/seed/{x['hash']}", it["poster"], it["title"], str(it["year"] or ""),
                     f'<span class="kn-rb kn-rbs">роздаємо {esc(K.seed_until(x))}</span><span class="kn-go">Відкрити ›</span>')
                 for x, it in seed_rows[:4]]
        out.append(f'<div class="kn-rg"><h3>У нас — одразу дивитись</h3>{"".join(rows)}</div>')
    if tm:
        rows = [row(f"/kino/t/{t['kind']}/{t['id']}", t["poster"], t["title"],
                    " · ".join(b for b in (str(t["year"] or ""), "серіал" if t["kind"] == "series" else "фільм",
                                           t["original"] if t["original"] != t["title"] else "") if b),
                    '<span class="kn-go">сторінка й трейлер ›</span>') for t in tm[:6]]
        out.append(f'<div class="kn-rg"><h3>На TMDB — у нас ще нема</h3>{"".join(rows)}'
                   '<p class="kn-hint">Відкрий — там опис, актори, трейлер і «⬇ Скачати нам» з варіантами з Толоки.</p></div>')
    if not out:
        out.append(f'<p class="kn-hint">Нічого не знайшлося. Спробуй англійську назву або '
                   f'<a href="/kino/manage?q={esc(q)}">пошукай одразу на Толоці</a>.</p>')
    return "".join(out)


@app.get("/kino/api/find")
async def kino_api_find(request: Request, q: str = ""):
    user, deny = await K.kgate(request)
    if deny:
        return JSONResponse({"html": ""}, status_code=403)
    return JSONResponse({"html": await find_html(q, user["id"])}, headers={"Cache-Control": "no-store"})


@app.get("/kino/find", response_class=HTMLResponse)
async def kino_find(request: Request, q: str = ""):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    q = q.strip()[:100]
    box = ('<form class="kn-sin kn-sinp" method="get" action="/kino/find" role="search">' + ico(I["search"]) +
           f'<input name="q" value="{esc(q)}" placeholder="Назва фільму чи серіалу" aria-label="Що шукаємо" autofocus>'
           '<button type="submit" class="kn-btn kn-pri">Шукати</button></form>')
    res = await find_html(q, user["id"]) if q else '<p class="kn-hint">У нас і на TMDB одночасно.</p>'
    return K.kpage("Пошук", _head("Пошук") + box + f'<div class="kn-res kn-resp">{res}</div>', user)


# ─── Сторінка з TMDB ────────────────────────────────────────────────────────

COUNTRY = {"US": "США", "GB": "Велика Британія", "UA": "Україна", "FR": "Франція", "DE": "Німеччина", "CA": "Канада",
           "IT": "Італія", "ES": "Іспанія", "JP": "Японія", "KR": "Південна Корея", "AU": "Австралія", "NZ": "Нова Зеландія",
           "IE": "Ірландія", "DK": "Данія", "SE": "Швеція", "NO": "Норвегія", "PL": "Польща", "CN": "Китай", "IN": "Індія",
           "MX": "Мексика", "BE": "Бельгія", "NL": "Нідерланди", "HU": "Угорщина", "CZ": "Чехія"}


async def _fetch_basic(c: httpx.AsyncClient, kind: str, tid: int) -> dict | None:
    path = f"/{'tv' if kind == 'series' else 'movie'}/{tid}"
    x = await kinotmdb._get(c, path, language="uk-UA")
    if not x:
        return None
    ov = x.get("overview") or ""
    if not ov:
        en = await kinotmdb._get(c, path, language="en-US")
        ov = (en or {}).get("overview") or ""
    date = x.get("release_date") or x.get("first_air_date") or ""
    return {"title": x.get("title") or x.get("name") or "", "original": x.get("original_title") or x.get("original_name") or "",
            "year": int(date[:4]) if date[:4].isdigit() else None, "overview": ov,
            "poster": kinotmdb.IMG + "w342" + x["poster_path"] if x.get("poster_path") else None,
            "countries": [COUNTRY.get(c_.get("iso_3166_1"), c_.get("name")) for c_ in (x.get("production_countries") or [])][:2],
            "seasons": x.get("number_of_seasons"), "episodes": x.get("number_of_episodes")}


async def tmdb_page_data(kind: str, tid: int) -> tuple[dict | None, dict | None]:
    if not kino.TMDB_TOKEN:
        return None, None
    basic, info = await asyncio.gather(
        kinotmdb._cached(f"basic:{kind}:{tid}", kinotmdb.TTL_INFO, lambda c: _fetch_basic(c, kind, tid)),
        kinotmdb._cached(f"{kind}:{tid}:3", kinotmdb.TTL_INFO, lambda c: kinotmdb._fetch_info(c, kind, tid)))
    return basic, info


@app.get("/kino/t/{kind}/{tid:int}", response_class=HTMLResponse)
async def kino_tmdb_page(request: Request, kind: str, tid: int):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    if kind not in ("movie", "series"):
        return RedirectResponse("/kino/find", status_code=303)
    gid = W.guild_id()
    have = core.db.q("SELECT id, state FROM kino_items WHERE guild_id=? AND state!='removed' AND tmdb_id=? "
                     "AND COALESCE(kind,'movie')=? ORDER BY state='ready' DESC, id DESC LIMIT 1", (gid, tid, kind))
    if have:                                           # уже є — на нашу сторінку
        h = have[0]
        return RedirectResponse(f"/kino/{h['id']}" if h["state"] == "ready" else f"/kino/manage/{h['id']}", status_code=303)
    for grp in K.seed_groups(await seeds()):
        x = K.seed_main(grp)
        it, _ = K.seed_item(x)
        if it["tmdb_id"] == tid and it["kind"] == kind:
            return RedirectResponse(f"/kino/seed/{x['hash']}", status_code=303)
    basic, info = await tmdb_page_data(kind, tid)
    if not basic:
        return K.kpage("Не знайшлося", W.empty("TMDB зараз не відповідає або такого запису нема. Спробуй ще раз за хвилину.", "🎞️"),
                       user, status=404)
    info = info or {}
    series = kind == "series"
    runtime = info.get("runtime")
    facts = [str(basic["year"] or ""), ", ".join(info.get("genres", [])[:3]).lower(),
             (f"{basic['seasons']} сез. · {basic['episodes']} сер." if series and basic.get("seasons") else
              K.fmt_hours(runtime * 60) if runtime else ""),
             f"★ {str(info['rating']).replace('.', ',')} TMDB" if info.get("rating") else "", info.get("cert") or ""]
    facts_s = " · ".join(f for f in facts if f)
    bd = info.get("backdrop")
    img = (f'<img class="kn-bd" src="{esc(bd)}" alt="" decoding="async">' if bd else
           f'<img class="kn-bd kn-bdp" src="{esc(basic["poster"])}" alt="" decoding="async">' if basic.get("poster") else "")
    tr = info.get("trailer")
    tr_btn = (f'<button type="button" class="kn-btn kn-ghost" id="kntr" data-yt="{esc(tr)}">▶ Трейлер</button>' if tr else "")
    q_find = basic["title"] + (f" {basic['year']}" if basic.get("year") else "")
    hero = (f'<section class="kn-hero" id="knhero">{img}<div class="kn-hshade"></div>'
            f'<a class="kn-back" href="/kino/find">‹ Пошук</a>'
            f'<div class="kn-htx"><span class="kn-pill">З TMDB · у кінозалі ще нема'
            '<span class="kn-q" tabindex="0" aria-label="Звідки ця сторінка">?<span role="tooltip">Сторінку зібрано щойно з TMDB: '
            'опис, актори, трейлер. Самого фільму на сервері ще нема — натисни «Скачати нам», вибери варіант із Толоки, '
            'і бот почне качати.</span></span></span>'
            f'<h1>{esc(basic["title"])}</h1><div class="kn-facts">{esc(facts_s)}</div>'
            + (f'<p class="kn-ov">{esc(basic["overview"])}</p>' if basic.get("overview") else "")
            + f'<div class="kn-acts"><a class="kn-btn kn-pri" href="#get">⬇ Скачати нам</a>{tr_btn}</div></div>'
            '<div class="kn-trbox" id="kntrbox" hidden><button type="button" class="kn-btn kn-ghost kn-trx" id="kntrx">✕ Закрити трейлер</button></div>'
            '</section>')
    get = (f'<section class="kn-sec" id="get"><h2>Скачати нам</h2>'
           f'<p class="kn-lead">Варіанти з Толоки (з українською). Вибери — і бот почне качати; '
           f'{"серіал — спершу вибереш сезони й серії; " if series else ""}або «⭐ У бажане», якщо не зараз.</p>'
           f'<div id="knrels" class="kn-rels" data-q="{esc(q_find)}" data-y="{basic.get("year") or ""}">'
           f'<p class="kn-hint">Шукаю на Толоці…</p></div>'
           f'<noscript><a class="kn-btn kn-ghost" href="/kino/manage?q={esc(q_find)}">Шукати на Толоці</a></noscript></section>')
    about = ""
    bits = []
    if info.get("tagline"):
        bits.append(f'<p class="kn-tagl">«{esc(info["tagline"])}»</p>')
    if basic.get("countries"):
        bits.append(f'<p class="kn-cs">Країна: {esc(", ".join(basic["countries"]))}'
                    + (f' · оригінальна назва: {esc(basic["original"])}' if basic.get("original") and basic["original"] != basic["title"] else "")
                    + "</p>")
    cast = info.get("cast") or []
    if cast:
        def face(p_: dict) -> str:
            if p_.get("photo"):
                return f'<img src="{esc(p_["photo"])}" alt="" loading="lazy">'
            return '<span class="kn-noface" aria-hidden="true">👤</span>'
        li = "".join(f'<li>{face(p_)}<b>{esc(p_.get("name") or "")}</b><small>{esc(p_.get("role") or "")}</small></li>'
                     for p_ in cast[:10])
        bits.append(f'<h2>Актори</h2><ul class="kn-cast">{li}</ul>')
    if bits:
        about = f'<section class="kn-sec">{"".join(bits)}</section>'
    sim = ""
    if info.get("similar"):
        ours = {r["tmdb_id"]: r["id"] for r in core.db.q(
            "SELECT id, tmdb_id FROM kino_items WHERE guild_id=? AND state='ready' AND tmdb_id", (gid,))}
        li = []
        for r in info["similar"][:10]:
            href = f"/kino/{ours[r['id']]}" if r["id"] in ours else f"/kino/t/{r['kind']}/{r['id']}"
            badge = '<span class="kn-tag">у нас</span>' if r["id"] in ours else ""
            li.append(f'<a class="kn-card" href="{href}"><span class="kn-pw"><span class="k-poster"><img src="{esc(r["poster"])}" '
                      f'alt="" loading="lazy"></span>{badge}</span><span class="kn-cn">{esc(r["title"])}</span>'
                      f'<span class="kn-cs">{r.get("year") or ""}</span></a>')
        sim = f'<section class="kn-sec"><h2>Схоже</h2><div class="kn-grid">{"".join(li)}</div></section>'
    return K.kpage(basic["title"], hero + get + about + sim, user)


@app.get("/kino/api/trels")
async def kino_api_trels(request: Request, q: str = "", y: int | None = None):
    """Варіанти з Толоки для сторінки з TMDB — ті самі кнопки, що на «Додати фільм» (pick → /kino/manage/add)."""
    user, deny = await K.kgate(request)
    if deny:
        return JSONResponse({"html": ""}, status_code=403)
    q = q.strip()[:100]
    try:
        rels = await asyncio.wait_for(K.search_releases(q), 25) if q else []
    except (kino.KinoError, httpx.HTTPError, ValueError, asyncio.TimeoutError) as e:
        return JSONResponse({"html": f'<p class="k-err">Пошук на Толоці не вдався: {esc(str(e) or "довго")}.</p>'})
    if y:
        def ok_year(r) -> bool:
            ry = kino.parse_release(r.title).get("year")
            return not ry or abs(ry - y) <= 1
        rels = [r for r in rels if ok_year(r)]
    if K.kino_limited(user["id"]):
        rels = [r for r in rels if r.series or r.size <= W.KINOLOH_GB * 2**30]
    rels = rels[:10]
    try:
        async with httpx.AsyncClient() as c:
            await asyncio.wait_for(kino.fetch_voices(rels, c, 10), 10)
    except (httpx.HTTPError, asyncio.TimeoutError, kino.KinoError):
        pass
    tok = K.csrf_token(request)
    now = time.time()
    for k in [k for k, v in K._found.items() if now - v[0] > 3600]:
        K._found.pop(k, None)
    rows = []
    for i, r in enumerate(rels):
        k = K.secrets.token_urlsafe(9)
        K._found[k] = (now, user["id"], r)
        tags = "".join(f'<span class="k-q">{esc(t)}</span>' for t in kino.tags_for(r))
        if i == 0:
            tags += '<span class="k-q k-best">⭐ найкраще</span>'
        seed_t = "мертва роздача" if r.seeders == 0 else f"{r.seeders} сідів"
        vt = kino.voices_text(r.voices)
        rows.append(f'<li class="k-rel"><div><b>{esc(r.title)}</b><span class="k-tags">{tags}</span>'
                    + (f'<span class="k-voices">🎙 {esc(vt)}</span>' if vt else "")
                    + f'<span class="muted small">{kino.gb(r.size)} · {seed_t}</span></div><div class="k-acts">'
                    f'<form method="post" action="/kino/wish/add"><input type="hidden" name="csrf" value="{esc(tok)}">'
                    f'<input type="hidden" name="pick" value="{k}"><input type="hidden" name="q" value="{esc(q)}">'
                    f'<button type="submit" class="k-wishb">⭐ У бажане</button></form>'
                    f'<form method="post" action="/kino/manage/add" class="k-get"><input type="hidden" name="csrf" value="{esc(tok)}">'
                    f'<input type="hidden" name="pick" value="{k}"><button type="submit">⬇ Качати</button></form></div></li>')
    html = (f'<ul class="k-rels">{"".join(rows)}</ul>' if rows else
            f'<p class="kn-hint">На Толоці поки нічого підходящого. Можна <a href="/kino/manage?q={esc(q)}">пошукати вручну</a> '
            f'або вставити посилання на роздачу там же.</p>')
    return JSONResponse({"html": html}, headers={"Cache-Control": "no-store"})
