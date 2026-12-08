"""Новий вигляд кінозалу (макет F): меню значками зліва, «Афіша», списки «Серіали» й «Роздаємо»,
пошук одразу «у нас + TMDB» і сторінка фільму, зібрана на льоту з TMDB (трейлер, актори, «Скачати нам»).

Старий вигляд лишається: вибір зберігається на людину в kino_ui (той самий і в програмі на ТВ/телефоні).
Хто ще не вибирав — бачить у старому вигляді пропозицію «Спробувати новий» (і «Пізніше» — тиждень тиші).
Підключається з kinoweb.kpage (оболонка) і kinoweb.kino_catalog (Афіша). Inline-стилів немає (CSP).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import re
import time
from urllib.parse import quote_plus, urlencode

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import kino
import kino_engine
import kinofun
import kinorecs
import kinotmdb
import kinoweb as K
import web as W
from web import app, core, esc

core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_ui(uid INTEGER PRIMARY KEY, v TEXT, light INTEGER DEFAULT 0, offer INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS kino_report(id INTEGER PRIMARY KEY, uid INTEGER, ts INTEGER, path TEXT, title TEXT,
  kind TEXT, text TEXT, pos INTEGER, sent INTEGER DEFAULT 0);
""")
try:                             # «Мій список бачать усі» (Улюблене → Інших)
    core.db.c.execute("ALTER TABLE kino_ui ADD COLUMN pub INTEGER DEFAULT 0")
except Exception:  # noqa: BLE001 — колонка вже є
    pass
OFFER_AGAIN = 7 * 86400          # «Пізніше» / повернувся на старий — знову запропонуємо через тиждень


# ─── Вибір вигляду ─────────────────────────────────────────────────────────

def pref(uid: int) -> dict:
    r = core.db.q("SELECT * FROM kino_ui WHERE uid=?", (uid,)) if uid else []
    return dict(r[0]) if r else {"uid": uid, "v": None, "light": 0, "offer": 0, "pub": 0}


def is_new(uid: int) -> bool:
    return bool(uid) and pref(uid)["v"] == "new"


def set_pref(uid: int, **kw) -> None:
    p = pref(uid)
    p.update(kw)
    core.db.x("INSERT OR REPLACE INTO kino_ui(uid, v, light, offer, pub) VALUES(?,?,?,?,?)",
              (uid, p["v"], int(p["light"] or 0), int(p["offer"] or 0), int(p.get("pub") or 0)))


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
    elif v == "pub":
        set_pref(uid, pub=0 if pref(uid)["pub"] else 1)
    return RedirectResponse(_safe_next((form.get("next") or ["/kino"])[0]), status_code=303)


def _form(v: str, label: str, cls: str, nxt: str, inner: str = "", title: str = "") -> str:
    req = K.REQ.get()
    tok = K.csrf_token(req) if req is not None else ""
    return (f'<form method="post" action="/kino/ui" class="kn-f"><input type="hidden" name="csrf" value="{esc(tok)}">'
            f'<input type="hidden" name="v" value="{v}"><input type="hidden" name="next" value="{esc(nxt)}">'
            f'<button type="submit" class="{cls}"' + (f' title="{esc(title)}"' if title else "") + f'>{inner}{label}</button></form>')


# ─── Оболонка: меню зліва ───────────────────────────────────────────────────

def ico(d: str, size: int = 24) -> str:
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="{d}"/></svg>')


I = {
    "search": "M11 4a7 7 0 1 0 0 14a7 7 0 1 0 0-14zM20 20l-4-4",
    "home": "M3 11l9-7 9 7v9h-6v-6H9v6H3z",
    "series": "M4 4h16v16H4zM8 4v16M16 4v16M4 9h4M4 15h4M16 9h4M16 15h4",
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
RAIL = [("/kino/find", "search", "Пошук"), ("/kino", "home", "Афіша"), ("/kino/catalog", "series", "Каталог"),
        ("/kino/seeds", "seed", "Роздаємо"), ("/kino/history", "hist", "Історія"), ("/kino/manage", "add", "Додати фільм")]
MORE = [("/kino/rating", "rating", "Рейтинг роздач", "що роздаємо, скільки роздали"),
        ("/kino/fav", "fav", "Улюблене", "моє, спільне бажане й інших"),
        ("/kino/recs", "recs", "Що подивитись", "підбірки під тебе"),
        ("/kino/wish#kroll", "dice", "Рулетка", "випадковий фільм на вечір"),
        ("/kino/quality", "quality", "Якість і стиснення", "що ми робимо з файлами"),
        ("/kino/app", "app", "Програма для ТВ і телефону", "завантажити й оновити")]


def _active(path: str) -> str:
    if path == "/kino":
        return "/kino"
    for pre, key in (("/kino/find", "/kino/find"), ("/kino/t/", "/kino/find"), ("/kino/catalog", "/kino/catalog"),
                     ("/kino/seed", "/kino/seeds"), ("/kino/history", "/kino/history"), ("/kino/manage", "/kino/manage")):
        if path.startswith(pre):
            return key
    return ""


_RE_BACK = re.compile(r'<p>\s*<a class="(?:k-btn|btn)" href="/kino[^"]*">←[^<]*</a>\s*</p>|'
                      r'<a(?: class="(?:k-btn|btn)")? href="/kino[^"]*">←[^<]*</a>(?:\s*·\s*)?')
_RE_H1 = re.compile(r'<div class="head"><div><h1>(?:[^\w<&]{1,4}\s+)?')
_RE_CARDH1 = re.compile(r'<section class="card"><h1(?: class="k-h1")?>(?:[^\w<&]{1,4}\s+)?(.*?)</h1>')


def legacy(body: str) -> str:
    """Старі сторінки всередині нового меню: заголовок без емодзі в стилі нового, без «← до кінозалу» (є меню зліва).
    Решту (картки, кнопки, таблиці) підтягує kino2.css під .kn-main."""
    body = _RE_BACK.sub("", body)
    body = _RE_CARDH1.sub(r'<div class="head kn-lh"><div><h1>\1</h1></div></div><section class="card">', body, count=1)
    return _RE_H1.sub('<div class="head kn-lh"><div><h1>', body)


def shell(body: str, uid: int) -> str:
    body = legacy(body)
    path = W._path.get().split("?")[0]
    if path in ("/kino/wish", "/kino/later"):         # старі сторінки — тепер вкладки «Улюбленого»
        body = fav_tabs("common" if path == "/kino/wish" else "mine") + body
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


# ─── Улюблене: Моє · Спільне · Інших ────────────────────────────────────────

FAV_TABS = [("mine", "Моє", "/kino/fav"), ("common", "Спільне", "/kino/wish"), ("others", "Інших", "/kino/fav?t=others")]


def fav_tabs(cur: str) -> str:
    return ('<nav class="kn-pills kn-favtabs" aria-label="Улюблене">' + "".join(
        f'<a href="{h}"{" aria-current=page class=on" if k == cur else ""}>{v}</a>' for k, v, h in FAV_TABS) + "</nav>")


def _fav_card(r: dict, n: int) -> str:
    if r["iid"]:
        href, tag = f"/kino/{r['iid']}", "▶ є в нас"
    elif r.get("tmdb_id") and r.get("kind") in ("movie", "series"):
        href, tag = f"/kino/t/{r['kind']}/{r['tmdb_id']}", ""
    else:
        href, tag = "/kino/find?" + urlencode({"q": r["title"]}), ""
    it = {"id": r["iid"] or n, "title": r["title"], "year": r["year"], "poster": r["poster"]}
    sub = " · ".join(b for b in (str(r["year"] or ""), "серіал" if r.get("kind") == "series" else "") if b)
    return card(href, it, tag, sub)


@app.get("/kino/fav", response_class=HTMLResponse)
async def kino_fav(request: Request, t: str = "mine"):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    uid, gid = user["id"], W.guild_id()
    if t != "others":
        rows = kinorecs.later_list(core.db, gid, uid)
        tok = K.csrf_token(request)
        cells = "".join(
            f'<div class="kn-favc">{_fav_card(r, i)}<form method="post" action="/kino/later" class="kn-favx">'
            f'<input type="hidden" name="csrf" value="{esc(tok)}"><input type="hidden" name="key" value="{esc(r["key"])}">'
            f'<input type="hidden" name="back" value="/kino/fav"><button type="submit" class="kn-mini" '
            f'aria-label="Прибрати {esc(r["title"])} з мого списку">✕ Прибрати</button></form></div>'
            for i, r in enumerate(rows))
        pub = bool(pref(uid)["pub"])
        toggle = _form("pub", ("👁 Мій список бачать усі" if pub else "🔒 Бачу лише я"), "kn-btn kn-ghost", "/kino/fav")
        body = (fav_tabs("mine") + _head("Мій список", plural(len(rows), "фільм", "фільми", "фільмів") if rows else "", toggle)
                + '<p class="kn-hint">Що збираєшся подивитись. Додається кнопкою «🕓 Подивитись пізніше» в ⋯ на сторінці '
                  'фільму чи в «Що подивитись». ' + ("Інші бачать цей список у вкладці «Інших»." if pub else
                  "Зараз його бачиш лише ти — перемикач угорі відкриє його для всіх.") + '</p>'
                + (f'<div class="kn-grid">{cells}</div>' if cells else
                   '<p class="muted">Поки порожньо. Відкрий фільм → ⋯ → «🕓 Подивитись пізніше».</p>'))
        return K.kpage("Улюблене", body, user)
    people = [r["uid"] for r in core.db.q("SELECT uid FROM kino_ui WHERE pub=1 AND uid<>?", (uid,))]
    secs = []
    for p in people:
        rows = kinorecs.later_list(core.db, gid, p)
        if rows:
            cards = "".join(_fav_card(r, i) for i, r in enumerate(rows[:24]))
            secs.append(f'<section class="kn-sec"><div class="kn-sh"><h2>{esc(W.dirs.name(p))}</h2>'
                        f'<span class="kn-hs">{plural(len(rows), "фільм", "фільми", "фільмів")}</span></div>'
                        f'<div class="kn-grid">{cards}</div></section>')
    body = (fav_tabs("others") + _head("Списки інших", "хто відкрив свій «Мій список»")
            + ("".join(secs) or '<p class="muted">Поки ніхто не відкрив свій список. У вкладці «Моє» є перемикач '
                                '«Бачу лише я / бачать усі» — можеш бути першим.</p>'))
    return K.kpage("Улюблене", body, user)


# ─── Рейтинг роздач ─────────────────────────────────────────────────────────

PERIODS = [("week", "Тиждень", 7), ("month", "Місяць", 30), ("all", "Весь час", 0)]


def _snaps() -> dict:
    out = {}
    for r in core.db.q("SELECT key, value FROM meta WHERE key LIKE 'upday:%' ORDER BY key"):
        try:
            out[r["key"][6:]] = json.loads(r["value"])
        except ValueError:
            pass
    return out


def _seedlog() -> dict:
    out = {}
    for r in core.db.q("SELECT key, value FROM meta WHERE key LIKE 'seedlog:%'"):
        try:
            out[r["key"][8:]] = json.loads(r["value"])
        except ValueError:
            pass
    return out


@app.get("/kino/rating", response_class=HTMLResponse)
async def kino_rating(request: Request, p: str = "week"):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    p = p if p in {k for k, *_ in PERIODS} else "week"
    days = next(d for k, _, d in PERIODS if k == p)
    q = kino_engine.qbit()
    st, ts, tl = {}, [], {}
    async with httpx.AsyncClient() as c:
        try:
            st = (await asyncio.wait_for(q.call("GET", "/sync/maindata"), 8)).json().get("server_state", {})
            ts = await asyncio.wait_for(q.all(), 8)
        except (kino.KinoError, httpx.HTTPError, ValueError, asyncio.TimeoutError):
            pass
        try:
            tl = await asyncio.wait_for(kino.worker("GET", "/toloka_me", c), 6)
        except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError):
            tl = {}
    mine = [t for t in ts if kino_engine.SEED_TAG in (t.get("tags") or "").split(", ")]
    today = time.strftime("%Y-%m-%d")
    snaps = _snaps()
    if st and today not in snaps:                 # перший раз за день — одразу знімок, не чекаючи роздавача
        kino_engine.snap_uploads(core.db, mine, st)
        snaps = _snaps()
    log = _seedlog()
    for t in mine:                               # живі цифри — свіжіші за журнал
        log[t["hash"]] = {**log.get(t["hash"], {}), "name": t.get("name") or "?", "up": t.get("uploaded") or 0,
                          "size": t.get("size") or 0, "added": int(t.get("added_on") or 0), "gone": 0,
                          "pct": t.get("progress") or 0}
    start_ts = time.time() - days * 86400 if days else 0
    base, since = None, ""
    if days and snaps:
        want = time.strftime("%Y-%m-%d", time.localtime(start_ts))
        older = [d for d in snaps if d <= want]
        key = older[-1] if older else min(snaps)
        base = snaps[key]
        if not older:
            since = key
    ul_now, dl_now = st.get("alltime_ul") or 0, st.get("alltime_dl") or 0
    ul = ul_now - (base["ul"] if base else 0) if st else 0
    dl = dl_now - (base["dl"] if base else 0) if st else 0
    rows = []
    for h, r in log.items():
        if days and r.get("gone") and r["gone"] < start_ts:
            continue
        up = r.get("up") or 0
        if base:
            up -= (base.get("t") or {}).get(h, 0) if (r.get("added") or 0) < start_ts or h in (base.get("t") or {}) else 0
        rows.append((max(0, up), h, {**r, "per": max(0, up)}))
    if not any(u for u, *_ in rows):              # історії ще нема (перший день) — сортуємо й малюємо за «усього»
        rows = [(r.get("up") or 0, h, r) for _, h, r in rows]
    rows.sort(key=lambda x: -x[0])
    adopted = {r["hash"]: r["id"] for r in core.db.q(
        "SELECT id, hash, ts FROM kino_items WHERE state NOT IN ('removed','error') AND hash IS NOT NULL")
        if r["hash"] in log and (not days or (r["ts"] or 0) >= start_ts)}
    seeding_size = sum(t.get("size") or 0 for t in mine)
    ratio = f"{ul / dl:.2f}" if dl > 2**20 else "—"
    tl_ratio = (tl.get("ratio") or "").split("(")[0].strip() if tl and "error" not in tl else ""
    kv = (f'<div class="kn-kv kn-rkv"><span><small>Роздали{" за " + PERIODS[[k for k, *_ in PERIODS].index(p)][1].lower() if days else ""}</small>'
          f'{kino.gb(ul) if st else "—"}</span>'
          f'<span><small>Скачали</small>{kino.gb(dl) if st else "—"}</span>'
          f'<span><small>Роздано / скачано</small>{ratio}</span>'
          f'<span><small>Рейтинг на Толоці</small>{esc(tl_ratio) or "—"}</span>'
          f'<span><small>Роздаємо зараз</small>{len(mine)} · {kino.gb(seeding_size)}</span>'
          f'<span><small>Забрали в кінозал</small>{len(adopted)}</span></div>')
    note = ""
    if since:
        note = f'<p class="kn-hint">Історію почали збирати {esc(since)} — до повного періоду цифри будуть меншими.</p>'
    if not st:
        note += '<p class="kn-hint">qBittorrent зараз не відповідає — показую лише журнал.</p>'
    peak = max((u for u, *_ in rows), default=0) or 1
    items = []
    for i, (u, h, r) in enumerate(rows[:60], 1):
        if h in adopted:
            href, state = f"/kino/{adopted[h]}", "✓ у кінозалі"
        elif not r.get("gone"):
            pct = int(100 * (r.get("pct") or 0))
            href, state = f"/kino/seed/{h}", ("🌱 роздаємо" if pct >= 100 else f"⬇ {pct}%")
        else:
            href, state = "", "прибрали " + time.strftime("%d.%m", time.localtime(r["gone"]))
        try:                                     # постер і назва — з того самого кешу, що й сторінка роздачі
            meta = json.loads(core.db.meta(f"autoseed_tmdb3:{r.get('tid')}") or "{}") if r.get("tid") else {}
        except ValueError:
            meta = {}
        it, _ = K.seed_item({"hash": h, "name": r.get("name") or "?", "meta": meta})
        title = esc(it["title"]) + (f' <span class="kn-ry">{it["year"]}</span>' if it.get("year") else "")
        link = f'<a href="{href}">{title}</a>' if href else title
        per = (f'за {PERIODS[[k for k, *_ in PERIODS].index(p)][1].lower()} <b>{kino.gb(r["per"])}</b> · ' if days else "")
        items.append(f'<li class="kn-hi kn-ri"><span class="kn-rpo">{K.poster_html(it, "kn-hpo")}<span class="kn-rk1">{i}</span></span>'
                     f'<div class="kn-hb"><div class="kn-ht">{link}</div>'
                     f'<div class="kn-hw">{per}усього <b>{kino.gb(r.get("up") or 0)}</b> · розмір {kino.gb(r.get("size") or 0)}</div>'
                     f'{W.bar(u, peak)}</div><span class="kn-rst">{state}</span></li>')
    table = (f'<ul class="kn-hl kn-rl">{"".join(items)}</ul>' if items else
             '<p class="muted">Поки порожньо — роздач ще не було.</p>')
    body = (_head("Рейтинг роздач", "що роздаємо й скільки віддали", '<a class="kn-btn kn-ghost" href="/kino/torrents">'
                  'Детально (qBittorrent)</a>')
            + f'<div class="kn-sh">{_pills("/kino/rating", p, [(k, v) for k, v, _ in PERIODS], "p")}</div>'
            + kv + note + table + K.seed_why())
    return K.kpage("Рейтинг роздач", body, user)


# ─── Каталог: усі фільми й серіали ──────────────────────────────────────────

SORTS_SER = [("new", "Нові"), ("az", "За назвою"), ("pop", "Найбільше дивились")]
KINDS = [("all", "Усе"), ("movie", "Фільми"), ("series", "Серіали")]


def _pills(base: str, cur: str, opts: list, key: str, keep: str = "") -> str:
    return f'<nav class="kn-pills" aria-label="{"Сортування" if key == "s" else "Що показувати"}">' + "".join(
        f'<a href="{base}?{key}={k}{keep}"{" aria-current=true class=on" if k == cur else ""}>{v}</a>' for k, v in opts) + "</nav>"


def _sort_pills(base: str, cur: str, opts: list) -> str:
    return _pills(base, cur, opts, "s")


@app.get("/kino/catalog", response_class=HTMLResponse)
async def kino_catalog_all(request: Request, s: str = "new", t: str = "all"):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    s = s if s in dict(SORTS_SER) else "new"
    t = t if t in dict(KINDS) else "all"
    groups = _ready_groups(W.guild_id(), None if t == "all" else t)
    seen = _seen_counts()
    if s == "az":
        groups.sort(key=lambda g: (g[0]["title"] or "").lower())
    elif s == "pop":
        groups.sort(key=lambda g: -len(set().union(*(seen.get(x["id"], set()) for x in g[1]))))
    n_mov = len(_ready_groups(W.guild_id(), "movie"))
    n_ser = len(_ready_groups(W.guild_id(), "series"))
    sub = f'{plural(n_mov, "фільм", "фільми", "фільмів")} · {plural(n_ser, "серіал", "серіали", "серіалів")}'
    parts = [_head("Каталог", sub, SEARCH_BOX), _continue_html(user["id"], "series" if t == "series" else None)]
    cards = "".join(item_card(x, g, seen) for x, g in groups)
    parts.append(f'<section class="kn-sec"><div class="kn-sh">{_pills("/kino/catalog", t, KINDS, "t", f"&s={s}")}'
                 f'<span class="kn-sp"></span>{_pills("/kino/catalog", s, SORTS_SER, "s", f"&t={t}")}</div>'
                 + (f'<div class="kn-grid">{cards}</div>' if cards else
                    '<p class="muted">Тут поки порожньо — знайди щось через «Пошук».</p>') + '</section>')
    return K.kpage("Каталог", "".join(parts), user)


@app.get("/kino/series")
async def kino_series(s: str = "new"):
    return RedirectResponse(f"/kino/catalog?t=series&s={s if s in dict(SORTS_SER) else 'new'}", status_code=303)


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
                   f'<a href="/kino/manage?q={quote_plus(q)}">пошукай одразу на Толоці</a>.</p>')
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
    lkey = kinorecs.later_key(None, kind, tid)
    later = kinofun.later_form(K.csrf_token(request), lkey, kinorecs.later_has(core.db, user["id"], lkey), f"/kino/t/{kind}/{tid}",
                               kind=kind, tmdb_id=tid, title=basic["title"], year=basic.get("year"), poster=basic.get("poster")
                               ).replace('class="k-btn k-later on"', 'class="kn-btn kn-ghost kn-on"').replace(
                                   'class="k-btn k-later"', 'class="kn-btn kn-ghost"').replace('class="k-laterf"', 'class="kn-f"')
    hero = (f'<section class="kn-hero" id="knhero">{img}<div class="kn-hshade"></div>'
            f'<a class="kn-back" href="/kino/find">‹ Пошук</a>'
            f'<div class="kn-htx"><span class="kn-pill">З TMDB · у кінозалі ще нема'
            '<span class="kn-q" tabindex="0" aria-label="Звідки ця сторінка">?<span role="tooltip">Сторінку зібрано щойно з TMDB: '
            'опис, актори, трейлер. Самого фільму на сервері ще нема — натисни «Скачати нам», вибери варіант із Толоки, '
            'і бот почне качати.</span></span></span>'
            f'<h1>{esc(basic["title"])}</h1><div class="kn-facts">{esc(facts_s)}</div>'
            + (f'<p class="kn-ov">{esc(basic["overview"])}</p>' if basic.get("overview") else "")
            + f'<div class="kn-acts"><a class="kn-btn kn-pri" href="#get">⬇ Скачати нам</a>{tr_btn}{later}</div></div>'
            '<div class="kn-trbox" id="kntrbox" hidden><button type="button" class="kn-btn kn-ghost kn-trx" id="kntrx">✕ Закрити трейлер</button></div>'
            '</section>')
    get = (f'<section class="kn-sec" id="get"><h2>Скачати нам</h2>'
           f'<p class="kn-lead">Варіанти з Толоки (з українською). Вибери — і бот почне качати; '
           f'{"серіал — спершу вибереш сезони й серії; " if series else ""}або «⭐ У бажане», якщо не зараз.</p>'
           f'<div id="knrels" class="kn-rels" data-q="{esc(q_find)}" data-y="{basic.get("year") or ""}">'
           f'<p class="kn-hint">Шукаю на Толоці…</p></div>'
           f'<noscript><a class="kn-btn kn-ghost" href="/kino/manage?q={quote_plus(q_find)}">Шукати на Толоці</a></noscript></section>')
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
            f'<p class="kn-hint">На Толоці поки нічого підходящого. Можна <a href="/kino/manage?q={quote_plus(q)}">пошукати вручну</a> '
            f'або вставити посилання на роздачу там же.</p>')
    return JSONResponse({"html": html}, headers={"Cache-Control": "no-store"})


# ─── Сторінка фільму / серіалу ──────────────────────────────────────────────

_RE_EMOJI_HEAD = re.compile(r'<(h2|dt)>(?:[^\w\s<&"]{1,3}\s+)')


def calm(body: str, bd: str | None = None) -> str:
    """Вкладки сторінки фільму в новому вигляді: без емодзі в заголовках і підписах, трейлер — на кадрі з фільму."""
    body = _RE_EMOJI_HEAD.sub(lambda m: f"<{m.group(1)}>", body)
    if bd:
        body = body.replace('class="k-tr" id="ktrailer"', 'class="k-tr kn-trbd" id="ktrailer"', 1).replace(
            '<span>▶ Дивитись трейлер</span>', f'<img class="kn-trimg" src="{esc(bd)}" alt="" decoding="async" loading="lazy">'
            '<span>▶ Дивитись трейлер</span>', 1)
    return body


def film_page(request: Request, it, *, name: str, tm: dict | None, f: dict, n: int, sub: list, player: str, ep_html: str,
              eps: str, qual: str, heat: str, who: str, rate: str, next_card: str, resume: float, color: str, extra: str,
              hold: bool, note: str, next_href: str, every: list) -> str:
    """Банер як у макеті A: ▶ відкриває плеєр на місці банера (сам плеєр і кімната — ті самі, з kinoweb і kino.js);
    під ним вкладки «Серії · Про фільм · Якість · Хто дивився»; другорядне — у «⋯»."""
    iid = it["id"]
    uid = K.VIEWER.get()
    tok = K.csrf_token(request)
    series = it["kind"] == "series"
    bd = (tm or {}).get("backdrop")
    if bd:
        img = f'<img class="kn-bd" src="{esc(bd)}" alt="" decoding="async">'
    elif it["poster"]:
        img = f'<img class="kn-bd kn-bdp" src="{esc(it["poster"])}" alt="" decoding="async">'
    else:
        img = ""
    ep = esc(sub[0]) + " · " if series and sub else ""
    play_label = (f"▶ Продовжити {ep}з {K.fmt_time(resume)}" if resume > 60 else f"▶ Дивитись разом{' · ' + ep[:-3] if ep else ''}")
    nxt = ""
    if next_href:
        nx_lbl = "Наступна серія ›" if series else "Далі ›"
        nxt = f'<a class="kn-btn kn-ghost" href="{esc(next_href)}">{nx_lbl}</a>'
    auto = ""
    if series:
        on = any(x["auto_new"] for x in kino_engine.group_items(core.db, it))
        auto = (f'<form method="post" action="/kino/{iid}/auto" class="kn-f"><input type="hidden" name="csrf" value="{esc(tok)}">'
                f'<input type="hidden" name="on" value="{0 if on else 1}"><button type="submit" class="kn-mi">'
                f'{"☑️" if on else "⬜"} Нові серії — качати самі</button></form>')
    menu = (f'<a class="kn-mi" href="/kino/vlc/{iid}/{n}.m3u" download="{esc(K.safe_name(name))}.m3u">📺 Відкрити у VLC</a>'
            + kinofun.later_button(uid, it, tok).replace('class="card k-latercard"', 'class="kn-later"')
            + auto
            + (f'<a class="kn-mi" href="/kino/seed/{esc(it["hash"])}">🌱 Сторінка роздачі</a>' if hold else "")
            + '<a class="kn-mi" href="/kino/quality">❔ Що означає якість</a>'
            + REPORT_BTN
            + K.del_form(it, tok, "/kino", "kn-mi kn-danger", "🗑️ Видалити з кінозалу"))
    pill = ('<span class="kn-pill kn-pills2">🌱 Ще й на роздачі</span>' if hold else "")
    facts = kinotmdb.facts(tm) if tm else ""
    hero = (f'<div class="kn-fhero" id="khero" data-tint="{esc(color)}">{img}<div class="kn-hshade"></div>'
            f'<a class="kn-back" href="/kino">‹ Афіша</a>'
            f'<div class="kn-htx">{pill}<h1>{esc(name)}</h1><div class="kn-ffacts">{facts}'
            f'<p class="kn-facts">{" · ".join(sub)}</p></div>'
            + (f'<p class="kn-ov">{esc(it["overview"])}</p>' if it["overview"] else "")
            + f'<div class="kn-acts"><button type="button" class="kn-btn kn-pri" id="knplay">{play_label}</button>{nxt}'
            f'<details class="kn-dots"><summary class="kn-btn kn-ghost kn-round" aria-label="Ще дії">⋯</summary>'
            f'<div class="kn-menu" role="menu">{menu}</div></details></div></div></div>')
    stage = (f'<section class="kn-stage" id="knstage">{hero}'
             f'<div class="kn-pl" id="knpl"><button type="button" class="kn-btn kn-ghost kn-plx" id="knplx">‹ До опису</button>'
             f'{player}{heat}</div></section>')
    n_who = who.count("<li>")
    tabs = []
    panes = []
    if series or eps:
        tabs.append(("eps", "Серії"))
        panes.append(("eps", next_card + ep_html + eps))
    about = ((f'<p class="kn-lead">{esc(it["overview"])}</p>' if it["overview"] else "")
             + rate + extra + f'<p class="kn-cs">Додав(-ла) {esc(W.dirs.name(it["added_by"]))}</p>')
    tabs.append(("about", "Про серіал" if series else "Про фільм"))
    panes.append(("about", about))
    tabs.append(("quality", "Якість"))
    panes.append(("quality", qual or '<p class="kn-hint">Даних про якість ще нема.</p>'))
    tabs.append(("who", f"Хто дивився{' · ' + str(n_who) if n_who else ''}"))
    panes.append(("who", who))
    log_html, _ = roomlog_html(iid, n)
    tabs.append(("log", "Журнал"))
    panes.append(("log", log_html))
    tab_html = ('<nav class="kn-tabs" role="tablist" aria-label="Розділи сторінки">' + "".join(
        f'<button type="button" role="tab" class="kn-tab" data-tab="{k}" id="kntab-{k}" aria-controls="knpane-{k}">{v}</button>'
        for k, v in tabs) + '</nav>')
    pane_html = calm("".join(f'<section class="kn-pane" role="tabpanel" id="knpane-{k}" data-pane="{k}" aria-labelledby="kntab-{k}">'
                             f'{v}</section>' for k, v in panes), bd)
    return f'{K.take_flash(request)}{note}{stage}{tab_html}<div class="kn-panes">{pane_html}</div>{report_dialog(name + (" · " + html.unescape(sub[0]) if series and sub else ""))}'


# ─── Що подивитись (поради) ─────────────────────────────────────────────────

def _rec_card(kind: str, tid: int, title: str, year, poster, rating, because: list, rel) -> str:
    it = {"id": tid, "title": title, "year": year, "poster": poster}
    sub = " · ".join(b for b in (str(year or ""), "серіал" if kind == "series" else "",
                                 "є з українською" if rel else "") if b)
    extra = (f'<span class="kn-why">бо: {esc(", ".join(because[:2]))}</span>' if because else "")
    return card(f"/kino/t/{kind}/{tid}", it, f"★ {str(rating).replace('.', ',')}" if rating else "", sub, extra)


async def recs(request: Request, user: dict):
    uid, gid = user["id"], W.guild_id()
    last = kinorecs.last_refresh(core.db, gid)
    if (not last or time.time() - last > 3 * 86400) and not kinofun.RECS_BUSY["on"] and kino.TMDB_TOKEN:
        K.spawn(kinofun.recs_refresh_job())
    try:
        mine = await kinorecs.candidates(core.db, gid, uid, 18)
    except (httpx.HTTPError, ValueError):
        mine = []
    club_rows = kinorecs.club(core.db, gid)
    rel_of = {(r["kind"], r["tmdb_id"]): json.loads(r["rel"]) for r in club_rows if r["rel"]}
    busy = kinofun.RECS_BUSY["on"]
    tok = K.csrf_token(request)
    refresh = (f'<form method="post" action="/kino/recs/refresh" class="kn-f"><input type="hidden" name="csrf" value="{esc(tok)}">'
               f'<button type="submit" class="kn-btn kn-ghost"{" disabled" if busy else ""}>{"Оновлюю…" if busy else "↻ Оновити"}</button></form>')
    parts = [K.take_flash(request), _head("Що подивитись", "за вашими оцінками ⭐ і переглядами", refresh)]
    if mine:
        cards = "".join(_rec_card(p_["kind"], p_["tmdb_id"], p_["title"], p_["year"], p_["poster"], p_["rating"], p_["because"],
                                  rel_of.get((p_["kind"], p_["tmdb_id"]))) for p_ in mine)
        parts.append(f'<section class="kn-sec"><div class="kn-sh"><h2>Для тебе</h2>'
                     f'<span class="kn-hs">натисни — трейлер, опис і «Скачати нам»</span></div><div class="kn-grid">{cards}</div></section>')
    else:
        parts.append('<section class="kn-sec"><h2>Для тебе</h2><p class="kn-hint">Поки замало даних: оціни ⭐ кілька серій чи '
                     'фільмів, які подивився(-лась), — і тут зʼявляться поради саме для тебе.</p></section>')
    avail = [r for r in club_rows if r["rel"]][:18]
    if avail:
        cards = "".join(_rec_card(r["kind"], r["tmdb_id"], r["title"], r["year"], r["poster"], r["rating"],
                                  json.loads(r["because"] or "[]"), json.loads(r["rel"])) for r in avail)
        upd = time.strftime("%d.%m %H:%M", time.localtime(last)) if last else "—"
        parts.append(f'<section class="kn-sec"><div class="kn-sh"><h2>Для всього клубу</h2>'
                     f'<span class="kn-hs">є на Толоці з українською · перевірено {upd}</span></div>'
                     f'<div class="kn-grid">{cards}</div></section>')
    elif busy:
        parts.append('<p class="kn-hint">Шукаю поради для клубу на Толоці — хвилинка, онови сторінку.</p>')
    return K.kpage("Що подивитись", "".join(parts), user)


# ─── Історія: по днях, «Моя / Усіх», «Продовжити» ──────────────────────────

async def history(request: Request, user: dict):
    uid = user["id"]
    who_f = request.query_params.get("who", "me")
    who_f = who_f if who_f in ("me", "all") else "me"
    sql = ("SELECT w.uid, w.item_id, w.n, w.pos, w.dur, w.ts, k.id, k.title, k.year, k.kind, k.meta, k.state, k.poster "
           "FROM kino_watch w JOIN kino_items k ON k.id=w.item_id WHERE k.guild_id=?")
    args: tuple = (W.guild_id(),)
    if who_f == "me":
        sql += " AND w.uid=?"
        args += (uid,)
    rows = core.db.q(sql + " ORDER BY w.ts DESC", args)
    pills = _pills("/kino/history", who_f, [("me", "Моя"), ("all", "Усіх")], "who")

    def secs(r) -> float:
        return max(0.0, min(r["pos"] or 0, r["dur"] or 0))

    def done(r) -> bool:
        return bool(r["dur"]) and r["pos"] >= r["dur"] * 0.93

    head = _head("Історія", "що дивились і скільки часу")
    if not rows:
        return K.kpage("Історія", head + f'<div class="kn-sh">{pills}</div>'
                       + '<p class="muted">Ще нічого не дивились — саме час почати.</p>', user)
    total = sum(secs(r) for r in rows)
    eps_done = {(r["item_id"], r["n"]) for r in rows if done(r)}
    titles = {r["title"] for r in rows}
    people: dict = {}
    for r in rows:
        p = people.setdefault(r["uid"], {"secs": 0.0, "done": 0, "last": 0})
        p["secs"] += secs(r)
        p["done"] += done(r)
        p["last"] = max(p["last"], r["ts"])
    kv = (f'<div class="kn-kv kn-rkv"><span><small>Переглянуто{"" if who_f == "me" else " разом"}</small>{K.fmt_hours(total)}</span>'
          f'<span><small>Досмотрено</small>{plural(len(eps_done), "серія чи фільм", "серії чи фільми", "серій і фільмів")}</span>'
          f'<span><small>Різних назв</small>{len(titles)}</span>'
          + (f'<span><small>Глядачів</small>{len(people)}</span>' if who_f == "all" else "") + '</div>')
    parts = [head, f'<div class="kn-sh">{pills}</div>', kv]
    if who_f == "all":
        peak = max(p["secs"] for p in people.values()) or 1
        trs = "".join(
            f'<tr><td class="kn-rn">{i}</td><td><b>{esc(W.dirs.name(u))}</b>{W.bar(p["secs"], peak)}</td>'
            f'<td class="kn-num">{K.fmt_hours(p["secs"])}</td><td class="kn-num">{p["done"]}</td>'
            f'<td class="kn-num">{W.when(p["last"])}</td></tr>'
            for i, (u, p) in enumerate(sorted(people.items(), key=lambda kv: -kv[1]["secs"]), 1))
        parts.append('<details class="kn-sec kn-who2"><summary><h2>Хто скільки дивився</h2></summary><div class="kn-tw">'
                     '<table class="kn-tbl"><thead><tr><th scope="col">#</th><th scope="col">Хто</th>'
                     '<th scope="col" class="kn-num">Годин</th><th scope="col" class="kn-num">Досмотрено</th>'
                     f'<th scope="col" class="kn-num">Востаннє</th></tr></thead><tbody>{trs}</tbody></table></div></details>')
    days: dict = {}
    for r in rows:
        day = W.when(r["ts"], "%Y-%m-%d")
        g = days.setdefault(day, {}).setdefault((r["item_id"], r["n"]), {"r": r, "who": []})
        g["who"].append(r)
    today = dt.datetime.now(core.TZ).date()
    for day in sorted(days, reverse=True)[:45]:
        d = dt.datetime.strptime(day, "%Y-%m-%d").date()
        label = "Сьогодні" if d == today else "Учора" if (today - d).days == 1 else f"{d.day} {MONTHS[d.month - 1]}"
        day_secs = sum(secs(x) for g in days[day].values() for x in g["who"])
        items = []
        for (iid, n), g in sorted(days[day].items(), key=lambda kv: -max(x["ts"] for x in kv[1]["who"])):
            r = g["r"]
            ep = ""
            if r["kind"] == "series":
                f = next((x for x in K.meta_of(r).get("files", []) if x["n"] == n), {"src": ""})
                ep = K.ep_label(f, n)
            ready = r["state"] == "ready"
            mine = next((x for x in g["who"] if x["uid"] == uid), None)
            pct = int(100 * min(1.0, (mine["pos"] or 0) / mine["dur"])) if mine and mine["dur"] else 0
            if ready and mine and not done(mine):
                act = (f'<a class="kn-btn kn-pri kn-hgo" href="/kino/{iid}?n={n}">▶ Продовжити з {K.fmt_time(mine["pos"] or 0)}</a>')
            elif ready:
                act = f'<a class="kn-btn kn-ghost kn-hgo" href="/kino/{iid}?n={n}">Ще раз</a>'
            else:
                act = '<p class="kn-hint kn-hgone">Уже прибрали з кінозалу</p>'
            who = ", ".join(f'{esc(W.dirs.name(x["uid"]))} · {K.fmt_hours(secs(x))}{" ✓" if done(x) else ""}'
                            for x in sorted(g["who"], key=lambda x: -secs(x)))
            together = '<span class="kn-pill">👥 разом</span>' if len(g["who"]) > 1 else ""
            title = esc(r["title"]) + (f" ({r['year']})" if r["year"] else "")
            link = f'<a href="/kino/{iid}?n={n}">{title}</a>' if ready else title
            bar = W.bar(pct, 100) if mine and pct else ""
            items.append(f'<li class="kn-hi">{K.poster_html(r, "kn-hpo")}<div class="kn-hb"><div class="kn-ht">{link}{together}</div>'
                         + (f'<div class="kn-he">{esc(ep)}</div>' if ep else "")
                         + f'<div class="kn-hw">{who}</div>{bar}</div>{act}</li>')
        parts.append(f'<section class="kn-sec"><h3 class="kn-logd">{label} · {K.fmt_hours(day_secs)}</h3>'
                     f'<ul class="kn-hl">{"".join(items)}</ul></section>')
    return K.kpage("Історія", "".join(parts), user)


# ─── Журнал кімнати (вкладка на сторінці серії / фільму) ────────────────────

MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня",
          "листопада", "грудня"]
LOG_WORDS = {"join": ("👋", "зайшов(-ла)", "на"), "leave": ("🚪", "вийшов(-ла)", "на"), "play": ("▶", "запустив(-ла)", "з"),
             "pause": ("⏸", "поставив(-ла) на паузу", "()"), "seek": ("⏩", "перемотав(-ла)", "на"),
             "next": ("⏭", "увімкнув(-ла) наступну серію", "")}


SESSION_GAP = 30 * 60        # кімната стояла порожня довше за 30 хв — далі вже нова сесія перегляду
SESSION_MAX_IDLE = 4 * 3600  # жодної події 4 год — нова сесія, навіть якщо по журналу хтось «ще в кімнаті»
#                              (вихід не пишеться при перезапуску сайту, тож лічильник присутності може брехати)


def current_session(rows: list) -> list:
    """Рядки журналу (новіші першими) → лише поточна сесія, теж новіші першими.
    Сесія — безперервний час, коли в кімнаті був хоч хтось. Присутність кожної людини — так/ні: join → є, leave → нема
    (лічильник вкладок брехав: повторний join без leave після обриву «тримав» людину в кімнаті назавжди);
    будь-яка інша дія людини означає, що вона в кімнаті.
    Ріжемо там, де після виходу, який спорожнив кімнату, була тиша > SESSION_GAP, або де тиша > SESSION_MAX_IDLE."""
    seq = sorted(rows, key=lambda r: (r["ts"], r["id"]))
    here: dict = {}
    cut = 0
    for i, r in enumerate(seq):
        if i and r["ts"] - seq[i - 1]["ts"] > SESSION_GAP and (
                not any(here.values()) or r["ts"] - seq[i - 1]["ts"] > SESSION_MAX_IDLE):
            cut = i
            here = {}
        u = r["uid"]
        here[u] = r["t"] != "leave"
    return seq[cut:][::-1]


def roomlog_html(iid: int, n: int) -> tuple[str, int]:
    """Журнал лише поточної (останньої) сесії перегляду — див. current_session."""
    rows = core.db.q("SELECT * FROM kino_roomlog WHERE iid=? AND n=? ORDER BY ts DESC, id DESC LIMIT 200", (iid, n))
    if not rows:
        return ('<p class="kn-hint">Тут буде видно, хто й коли дивився цю серію разом: зайшов, поставив на паузу, '
                'перемотав. Поки порожньо.</p>'), 0
    sess = current_session(rows)
    today = dt.datetime.now(core.TZ).date()
    start = dt.datetime.fromtimestamp(sess[-1]["ts"], core.TZ)
    d = start.date()
    day = "Сьогодні" if d == today else "Учора" if (today - d).days == 1 else f"{d.day} {MONTHS[d.month - 1]}"
    out = [f'<h3 class="kn-logd">{day} · сесія з {start:%H:%M}</h3><ol class="kn-log">']
    for r in sess:
        t = dt.datetime.fromtimestamp(r["ts"], core.TZ)
        ic, word, prep = LOG_WORDS.get(r["t"], ("•", r["t"], ""))
        at = "" if not (prep and r["pos"]) else (
            f' ({K.fmt_time(r["pos"])})' if prep == "()" else f' {prep} {K.fmt_time(r["pos"])}')
        out.append(f'<li><time datetime="{t.isoformat()}">{t:%H:%M}</time><span aria-hidden="true">{ic}</span>'
                   f'<span><b>{esc(W.dirs.name(r["uid"]))}</b> {word}{at}</span></li>')
    return "".join(out) + "</ol>", len(sess)


# ─── «Повідомити про проблему» → ЛС власнику від бота ──────────────────────

REPORT_KINDS = {
    "sound": "🔇 Нема звуку або не та озвучка",
    "lag": "🐢 Гальмує, зависає, не вантажиться",
    "subs": "💬 Субтитри не ті або не в такт",
    "video": "🖼️ Картинка: чорний екран, квадратики",
    "wrong": "🎞️ Не та серія чи не той фільм",
    "other": "✏️ Інше",
}
REPORT_BTN = '<button type="button" class="kn-mi" data-kn="report">⚠️ Повідомити про проблему</button>'
REPORT_LIMIT = (3, 600)          # не більше 3 скарг за 10 хв від людини


def report_dialog(title: str) -> str:
    kinds = "".join(f'<label class="kn-rk"><input type="radio" name="kind" value="{k}"{" checked" if i == 0 else ""}>'
                    f'<span>{esc(v)}</span></label>' for i, (k, v) in enumerate(REPORT_KINDS.items()))
    return (f'<dialog class="kn-dlg" id="knrep" data-title="{esc(title)}" aria-labelledby="knrep-h">'
            f'<form method="dialog" id="knrepf"><h2 id="knrep-h">Що не так?</h2>'
            f'<p class="kn-hint">{esc(title)} — власник отримає це в Discord разом з хвилиною, де ти зараз.</p>'
            f'<fieldset class="kn-rks"><legend class="kn-sr">Що сталося</legend>{kinds}</fieldset>'
            f'<label class="kn-rt"><span>Деталі (можна не писати)</span>'
            f'<textarea name="text" maxlength="300" rows="3" placeholder="Напр.: з 20-ї хвилини звук відстає"></textarea></label>'
            f'<p class="kn-repmsg" id="knrepmsg" role="status" hidden></p>'
            f'<div class="kn-dlgb"><button type="submit" class="kn-btn kn-pri" value="send" id="knrepgo">Надіслати</button>'
            f'<button type="button" class="kn-btn kn-ghost" id="knrepx">Скасувати</button></div></form></dialog>')


async def _dm_owner(text: str) -> bool:
    owner = W.dirs.owner
    if not owner or not core.TOKEN:
        return False
    try:
        async with httpx.AsyncClient(timeout=10, headers={"Authorization": f"Bot {core.TOKEN}"}) as c:
            ch = (await c.post(f"{W.API}/users/@me/channels", json={"recipient_id": str(owner)})).json()
            if "id" not in ch:
                return False
            r = await c.post(f"{W.API}/channels/{ch['id']}/messages",
                             json={"content": text[:1900], "allowed_mentions": {"parse": []}})
            return r.status_code == 200
    except (httpx.HTTPError, ValueError):
        return False


@app.post("/kino/api/report")
async def kino_report(request: Request):
    uid = request.session.get("uid")
    if not uid or not K.same_origin(request) or not K.kino_ok(int(uid)):
        return JSONResponse({"ok": False, "msg": "Увійди в кінозал ще раз."}, status_code=403)
    uid = int(uid)
    try:
        d = json.loads(await request.body())
        kind = str(d.get("kind") or "other")
        text = " ".join(str(d.get("text") or "").split())[:300]
        path = str(d.get("path") or "")[:200]
        title = " ".join(str(d.get("title") or "").split())[:150]
        pos = max(0, min(int(float(d.get("pos") or 0)), 10 ** 6))
    except (ValueError, TypeError):
        return JSONResponse({"ok": False, "msg": "Щось не те з формою — онови сторінку."}, status_code=400)
    if kind not in REPORT_KINDS or not path.startswith("/kino/") or "//" in path:
        return JSONResponse({"ok": False, "msg": "Щось не те з формою — онови сторінку."}, status_code=400)
    now = int(time.time())
    n_recent = core.db.q("SELECT COUNT(*) AS c FROM kino_report WHERE uid=? AND ts>?", (uid, now - REPORT_LIMIT[1]))[0]["c"]
    if n_recent >= REPORT_LIMIT[0]:
        return JSONResponse({"ok": False, "msg": "Ти вже кілька разів писав(-ла) щойно — власник побачить. Спробуй пізніше."})
    rid = core.db.x("INSERT INTO kino_report(uid, ts, path, title, kind, text, pos) VALUES(?,?,?,?,?,?,?)",
                    (uid, now, path, title, kind, text, pos))
    ua = request.headers.get("user-agent", "")
    dev = "ТВ" if "kinotv" in ua.lower() else ("телефон" if "Mobile" in ua else "ПК")
    at = f" · на {K.fmt_time(pos)}" if pos else ""
    msg = (f"⚠️ **{W.dirs.name(uid)}** повідомляє про проблему в кінозалі ({dev})\n"
           f"🎞️ {title or path}{at}\n{REPORT_KINDS[kind]}"
           + (f"\n> {text}" if text else "") + f"\n{W.WEB_URL}{path}")
    ok = await _dm_owner(msg)
    if ok:
        core.db.x("UPDATE kino_report SET sent=1 WHERE id=?", (rid,))
    return JSONResponse({"ok": True, "msg": "Дякую! Власник отримав повідомлення." if ok
                         else "Записав. Discord зараз не відповідає — власник побачить пізніше."})


# ─── Сторінка роздачі ───────────────────────────────────────────────────────

def seed_page(request: Request, x: dict, it: dict, lst: list, *, name: str, tm: dict | None, sub: str, until: str, good: bool,
              gone: str, pct: int, player: str, qual: str, extra: str, voices: list, warn4k: str, up: str, vids: list,
              color: str, tok: str, vlc: str, can_drop: bool) -> str:
    """Як сторінка фільму: банер з «▶ Дивитись разом» і «Забрати назавжди», «тимчасово» — підказкою «?»,
    плеєр роздачі (той самий, з kino.js) на місці банера, решта — вкладки."""
    h = x["hash"]
    tl = (x.get("meta") or {}).get("toloka") or {}
    sub = sub.split(" · 🌱")[0]
    bd = (tm or {}).get("backdrop")
    if bd:
        img = f'<img class="kn-bd" src="{esc(bd)}" alt="" decoding="async">'
    elif it["poster"]:
        img = f'<img class="kn-bd kn-bdp" src="{esc(it["poster"])}" alt="" decoding="async">'
    else:
        img = ""
    if tm:
        facts = kinotmdb.facts(tm)
    else:
        bits = [esc(v) for v in (tl.get("genre", "").lower(), tl.get("country", ""), tl.get("runtime", "")) if v]
        facts = f'<p class="k-facts">{" · ".join(bits)}</p>' if bits else ""
    temp = ("поки її добре качають з Толоки" if good else f"приблизно до {gone}")
    tip = (f'Роздавач сам узяв це з Толоки й роздає. Дивитись можна одразу; у нас воно {temp}, потім зникне '
           '(а якщо забракне місця — то й раніше). ' + ("Цей фільм уже є в кінозалі — там він назавжди."
                                                        if x.get("iid") else "Хочеш, щоб лишився, — «Забрати назавжди»."))
    pill = (f'<span class="kn-pill kn-pseed">🌱 Роздача · у нас {esc(until)}<span class="kn-q" tabindex="0" '
            f'aria-label="Що таке роздача">?<span role="tooltip">{esc(tip)}</span></span></span>')
    if pct < 100:
        play = f'<span class="kn-btn kn-ghost">⬇ Качається · {pct}%</span>'
    else:
        play = '<button type="button" class="kn-btn kn-pri" id="knplay">▶ Дивитись разом</button>'
    if x.get("iid"):
        keep = f'<a class="kn-btn kn-ghost" href="/kino/{x["iid"]}">✓ Уже в кінозалі</a>'
    else:
        keep = (f'<form method="post" action="/kino/seed/{esc(h)}" class="kn-f"><input type="hidden" name="csrf" value="{esc(tok)}">'
                '<button class="kn-btn kn-ghost" type="submit">Забрати назавжди</button></form>')
    menu = ""
    if vlc:
        menu += f'<a class="kn-mi" href="{esc(vlc)}" download="rozdacha.m3u">📺 Відкрити у VLC (оригінал, 4K, DTS)</a>'
    if x.get("tid"):
        menu += f'<a class="kn-mi" href="https://toloka.to/t{esc(x["tid"])}" target="_blank" rel="noopener">🔗 Сторінка на Толоці ↗</a>'
    menu += '<a class="kn-mi" href="/kino/quality#seedwatch">❔ Що де працює</a>' + REPORT_BTN
    if can_drop:
        menu += (f'<form method="post" action="/kino/seed/{esc(h)}/drop" class="k-del k-seeddrop" data-confirm="'
                 + ("Прибрати з роздачі? У кінозалі фільм лишиться." if x.get("iid") else "Прибрати з роздачі? Файли зітруться.")
                 + f'"><input type="hidden" name="csrf" value="{esc(tok)}"><button type="submit" class="kn-mi kn-danger">'
                 f'🗑️ Прибрати з роздачі</button></form>')
    hero = (f'<div class="kn-fhero" id="khero" data-tint="{esc(color)}">{img}<div class="kn-hshade"></div>'
            f'<a class="kn-back" href="/kino/seeds">‹ Роздаємо</a>'
            f'<div class="kn-htx">{pill}<h1>{esc(name)}</h1><div class="kn-ffacts">{facts}<p class="kn-facts">{esc(sub)}</p></div>'
            + (f'<p class="kn-ov">{esc(it["overview"])}</p>' if it["overview"] else "")
            + f'<div class="kn-acts">{play}{keep}<details class="kn-dots"><summary class="kn-btn kn-ghost kn-round" '
            f'aria-label="Ще дії">⋯</summary><div class="kn-menu" role="menu">{menu}</div></details></div></div></div>')
    stage = (f'<section class="kn-stage kn-seedst" id="knstage">{hero}<div class="kn-pl" id="knpl">'
             f'<button type="button" class="kn-btn kn-ghost kn-plx" id="knplx">‹ До опису</button>{player}</div></section>')
    variants = K.seed_variants(x, lst)
    details = (f'<div class="kn-kv"><span><small>Стан</small>{"скачано, роздаємо" if pct >= 100 else f"качається {pct}%"}</span>'
               f'<span><small>Сідів</small>{x["seeds"]}</span><span><small>Качають</small>{x["leech"]}</span>'
               f'<span><small>Ми роздали</small>{kino.gb(x["uploaded"])}{esc(up)}</span>'
               f'<span><small>У нас</small>{esc(until)}</span></div>'
               + (f'<p>🔥 Добре роздається — тримаємо довше, ніж {kino_engine.SEED_DAYS} днів.</p>' if good else "")
               + f'<p class="kn-cs">📦 {esc(x["name"])}</p>' + K.seed_why())
    about = ((f'<p class="kn-lead">{esc(it["overview"])}</p>' if it["overview"] else "")
             + (f'<p class="kn-cs"><b>Режисер:</b> {esc(tl["director"])}</p>' if tl.get("director") else "")
             + (f'<p class="kn-cs"><b>У ролях:</b> {esc(tl["cast"])}</p>' if tl.get("cast") and not tm else "")
             + extra)
    q = (qual + warn4k + (f'<p>🎙 Озвучки: {esc(", ".join(voices[:6]))}</p>' if voices else ""))
    who = K.seed_who(h, vids)
    n_who = who.count("<li>")
    tabs = [("about", "Про фільм"), ("quality", "Якість"), ("who", f"Хто дивився{' · ' + str(n_who) if n_who else ''}"),
            ("details", "Деталі роздачі")]
    panes = {"about": about, "quality": q, "who": who, "details": details}
    tab_html = ('<nav class="kn-tabs" role="tablist" aria-label="Розділи сторінки">' + "".join(
        f'<button type="button" role="tab" class="kn-tab" data-tab="{k}" id="kntab-{k}" aria-controls="knpane-{k}">{v}</button>'
        for k, v in tabs) + '</nav>')
    pane_html = "".join(f'<section class="kn-pane" role="tabpanel" id="knpane-{k}" data-pane="{k}" aria-labelledby="kntab-{k}">'
                        f'{panes[k]}</section>' for k, _ in tabs)
    pane_html = calm(pane_html)
    return (f'{K.take_flash(request)}{stage}' + (f'<div class="kn-vars">{variants}</div>' if variants else "")
            + f'{tab_html}<div class="kn-panes">{pane_html}</div>{report_dialog(name + " · роздача")}')
