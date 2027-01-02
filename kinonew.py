"""Новий вигляд кінозалу (макет F): меню значками зліва, «Афіша», списки «Серіали» й «Роздаємо»,
пошук одразу «у нас + TMDB» і сторінка фільму, зібрана на льоту з TMDB (трейлер, актори, «Скачати нам»).

Вигляд один (старий прибрано); на людину зберігаються лише тема й показ у «Спільному» (kino_ui).
Підключається з kinoweb.kpage (оболонка) і kinoweb.kino_catalog (Афіша). Inline-стилів немає (CSP).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import re
import secrets
import time
from urllib.parse import quote_plus, urlencode

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

import kino
import kino_auto_state
import kino_engine
import kinofun
import kinorecs
import kino_discover
import kino_posters
import kinotmdb
import kinoweb as K
import web as W
from web import app, core, esc
import kino_imdb  # після web: kino_imdb сам імпортує web, а той — увесь кінозал

core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_ui(uid INTEGER PRIMARY KEY, v TEXT, light INTEGER DEFAULT 0, offer INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS kino_report(id INTEGER PRIMARY KEY, uid INTEGER, ts INTEGER, path TEXT, title TEXT,
  kind TEXT, text TEXT, pos INTEGER, sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS kino_hidden(uid INTEGER, item_id INTEGER, ts INTEGER, PRIMARY KEY(uid, item_id));
""")
try:                             # «Мій список бачать усі» (Улюблене → «Усіх»)
    core.db.c.execute("ALTER TABLE kino_ui ADD COLUMN pub INTEGER DEFAULT 0")
except Exception:  # noqa: BLE001 — колонка вже є
    pass


# ─── Вибір вигляду ─────────────────────────────────────────────────────────

def pref(uid: int) -> dict:
    r = core.db.q("SELECT * FROM kino_ui WHERE uid=?", (uid,)) if uid else []
    return dict(r[0]) if r else {"uid": uid, "v": None, "light": 0, "offer": 0, "pub": 0}


def on_tv() -> bool:
    """Запит іде з програми на телевізорі (UA «KinoTV/… TV») — запит кладе kgate у K.REQ."""
    req = K.REQ.get()
    return bool(req is not None and app_ua(req)[1])


def is_new(uid: int) -> bool:
    """Вигляд один — новий (старий прибрано): для всіх, хто увійшов."""
    return bool(uid)


def set_pref(uid: int, **kw) -> None:
    p = pref(uid)
    p.update(kw)
    core.db.x("INSERT OR REPLACE INTO kino_ui(uid, v, light, offer, pub) VALUES(?,?,?,?,?)",
              (uid, p["v"], int(p["light"] or 0), int(p["offer"] or 0), int(p.get("pub") or 0)))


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
    if v == "theme":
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

def ico(d: str, size: int = 24, cls: str = "", fill: bool = False) -> str:
    c = f' class="{cls}"' if cls else ""
    return (f'<svg{c} width="{size}" height="{size}" viewBox="0 0 24 24" fill="{"currentColor" if fill else "none"}" stroke="currentColor" stroke-width="2" '
            f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="{d}"/></svg>')


def bico(key: str, cls: str = "kn-ic") -> str:
    """Значок у кнопці чи пункті меню (замість емодзі). kn-ic — перед підписом, відступ дає CSS; cls="" — без відступу."""
    return ico(I[key], 18, cls, key in ("play", "pause", "skip"))


def mode_switch(el_id: str = "") -> str:
    """«Разом / Сам(-а)»: обидва варіанти видно. Вибір живе в localStorage 'kino-solo' — кнопки data-room обслуговує kino.js."""
    attr = f' id="{el_id}"' if el_id else ""
    return (f'<div class="k-mode"{attr} role="group" aria-label="Як дивитись" title="Разом: пауза, перемотка й старт — у всіх однаково">'
            f'<button type="button" data-room="1" aria-pressed="true">{bico("people")}Разом</button>'
            f'<button type="button" data-room="0" aria-pressed="false">{bico("person")}Сам(-а)</button></div>')


I = {
    "search": "M11 4a7 7 0 1 0 0 14a7 7 0 1 0 0-14zM20 20l-4-4",
    "home": "M3 11l9-7 9 7v9h-6v-6H9v6H3z",
    "series": "M4 4h16v16H4zM8 4v16M16 4v16M4 9h4M4 15h4M16 9h4M16 15h4",
    "discover": "M4 5h16v14H4zM8 9h8M8 13h8M8 17h5",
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
    "sun": "M12 8a4 4 0 1 0 0 8a4 4 0 1 0 0-8zM12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4",
    "moon": "M21 13A9 9 0 1 1 11 3a7 7 0 0 0 10 10z",
    "play": "M7 4l13 8-13 8z",
    "stats": "M3 3v18h18M7 15l4-4 3 3 6-6",
    "out": "M15 4h4v16h-4M10 8l-4 4 4 4M6 12h11",
    "speed": "M4 18a8 8 0 1 1 16 0M12 18l4-5M12 18h.01",
    "dl": "M12 4v11M7 10l5 5 5-5M5 20h14",
    "check": "M5 12l5 5 9-10",
    "pause": "M7 5h3v14H7zM14 5h3v14h-3z",
    "skip": "M5 5l10 7-10 7zM19 5v14",
    "help": "M12 21a9 9 0 1 0 0-18a9 9 0 0 0 0 18zM9.5 9.5a2.5 2.5 0 0 1 4.9.7c0 1.7-2.4 2.1-2.4 3.8M12 17h.01",
    "flag": "M5 21V4h11l-2 4 2 4H5",
    "trash": "M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v5M14 11v5",
    "box": "M5 4h14a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1z",
    "boxon": "M5 4h14a1 1 0 0 1 1 1v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1zM8 12l3 3 5-6",
    "x": "M6 6l12 12M18 6L6 18",
    "link": "M14 4h6v6M20 4l-9 9M11 5H5v14h14v-6",
    "eye": "M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7-10-7-10-7zM12 15a3 3 0 1 0 0-6a3 3 0 0 0 0 6z",
    "lock": "M6 11h12v9H6zM8.5 11V8a3.5 3.5 0 0 1 7 0v3",
    "clip": "M20 11l-8 8a5 5 0 0 1-7-7l8.5-8.5a3.5 3.5 0 0 1 5 5L10 17a2 2 0 0 1-3-3l7.5-7.5",
    "head": "M4 15v-3a8 8 0 0 1 16 0v3M4 15h3v5H5a1 1 0 0 1-1-1zM20 15h-3v5h2a1 1 0 0 0 1-1z",
    "thumb": "M7 11v9H4v-9zM7 11l4-7a2 2 0 0 1 3 2l-1 4h5a2 2 0 0 1 2 2.4l-1.4 6A2 2 0 0 1 16.6 20H7",
    "people": "M9 11a3.5 3.5 0 1 0 0-7a3.5 3.5 0 0 0 0 7zM3 20v-1a5 5 0 0 1 5-5h2a5 5 0 0 1 5 5v1M16 4.5a3.5 3.5 0 0 1 0 6.5M18 14a5 5 0 0 1 3 4.6V20",
    "person": "M12 11.5a3.75 3.75 0 1 0 0-7.5a3.75 3.75 0 0 0 0 7.5zM5 20v-1a5 5 0 0 1 5-5h4a5 5 0 0 1 5 5v1",
    "swap": "M4 8h14l-3-3M20 16H6l3 3",
    "sound": "M4 9v6h4l5 4V5L8 9zM16 9a4 4 0 0 1 0 6M18.5 6.5a8 8 0 0 1 0 11",
    "sound_lo": "M4 9v6h4l5 4V5L8 9zM16 9a4 4 0 0 1 0 6",
    "sound_off": "M4 9v6h4l5 4V5L8 9zM16.5 9.5l5 5M21.5 9.5l-5 5",
    "subs": "M3 5h18v14H3zM7 15h4M13 15h4M7 11h2M11 11h6",
    "pip": "M3 5h18v14H3zM12 12h7v5h-7z",
    "full": "M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5",
    "mic": "M12 3a3 3 0 0 1 3 3v5a3 3 0 0 1-6 0V6a3 3 0 0 1 3-3zM5 11a7 7 0 0 0 14 0M12 18v3",
    "bell": "M6 9a6 6 0 0 1 12 0c0 6 2.5 7.5 2.5 7.5h-17S6 15 6 9zM10 20.5a2 2 0 0 0 4 0",
}
TRAILER_SPAN = f'<span>{bico("play")}Дивитись трейлер</span>'      # один рядок для kinotmdb.trailer і calm()
RAIL = [("/kino/find", "search", "Пошук"), ("/kino", "home", "Афіша"), ("/kino/catalog", "series", "Каталог"),
        ("/kino/discover", "discover", "Добірки"),
        ("/kino/seeds", "seed", "Роздаємо"), ("/kino/history", "hist", "Історія"), ("/kino/manage", "add", "Додати фільм")]
MORE = [("/kino/rating", "rating", "Статистика роздач", "скільки роздали, технічні деталі"),
        ("/kino/fav", "fav", "Мій список", "твій і друзів"),
        ("/kino/recs", "recs", "Що подивитись", "підбірки під тебе"),
        ("/kino/fav?t=all#kroll", "dice", "Рулетка", "випадковий фільм на вечір"),
        ("/kino/quality", "quality", "Якість і стиснення", "що ми робимо з файлами"),
        ("/kino/speed", "speed", "Тест швидкості", "чи вистачить інтернету на кіно"),
        ("/kino/app", "app", "Програма для ТВ і телефону", "завантажити й оновити")]
# Сайт (ПК, планшет, телефон): пошук тепер і додає, «Рулетка» й «Що подивитись» живуть у «Улюбленому» (RAIL/MORE — для ТВ, без змін)
RAIL_WEB = [r_ for r_ in RAIL if r_[0] != "/kino/manage"]
MORE_WEB = [("/kino/manage", "add", "Додати й керувати", "пошук і стан завантажень"),
            ("/kino/rating", "rating", "Статистика роздач", "скільки роздали, технічні деталі"),
            ("/kino/fav", "fav", "Мій список", "списки, що подивитись і рулетка"),
            ("/kino/quality", "quality", "Довідка", "якість, роздачі, на чому дивитись"),
            ("/kino/speed", "speed", "Тест швидкості", "чи вистачить інтернету на кіно"),
            ("/kino/app", "app", "Програма для ТВ і телефону", "завантажити й оновити")]


def _active(path: str, tv: bool = False) -> str:
    if path == "/kino":
        return "/kino"
    if tv and re.match(r"/kino/[0-9]+", path):          # ТВ: сторінка фільму належить «Каталогу» (підкреслений пункт смуги)
        return "/kino/catalog"
    for pre, key in (("/kino/find", "/kino/find"), ("/kino/t/", "/kino/find"), ("/kino/catalog", "/kino/catalog"),
                     ("/kino/discover", "/kino/discover"),
                     ("/kino/seed", "/kino/seeds"), ("/kino/history", "/kino/history"),
                     ("/kino/manage", "/kino/manage" if tv else "")):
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


def tv_sov() -> str:
    """Оверлей з екранною клавіатурою для ТВ (пошук, «Додати фільм», вхід за ніком) — один компонент."""
    return ('<div class="kn-sov" id="knsov" hidden><div class="kn-sbg" data-close="1"></div>'
           '<div class="kn-sbox kn-tvs" role="dialog" aria-label="Пошук"><form class="kn-sin" method="get" action="/kino/find">'
           f'{ico(I["search"])}<input name="q" id="knq" readonly tabindex="-1" autocomplete="off" placeholder="Почни набирати назву" '
           'aria-label="Що шукаємо"><span class="kn-caret" aria-hidden="true"></span>'
           '<button type="button" class="kn-x" data-close="1" tabindex="-1" aria-label="Закрити пошук">✕</button></form>'
           '<div class="kn-sbody"><div class="kn-kbd" role="group" aria-label="Екранна клавіатура"></div>'
           '<div id="knres" class="kn-res" aria-live="polite"></div></div>'
           '<p class="kn-skeys"><b>OK</b> — ввести літеру · <b>→</b> з правого краю — до результатів · <b>«Назад»</b> — закрити</p>'
           '</div></div>')


def shell_plain(body: str) -> str:
    """ТВ, сторінки без меню (вхід): лише вміст і екранна клавіатура — смуги меню нема (єдиний виняток із правила меню вгорі)."""
    logo = ('<a class="kn-plainlogo" href="/kino" aria-label="Кінозал"' + (' tabindex="-1"' if on_tv() else '')
            + '><span class="kn-k">К</span><span>Кінозал</span></a>')
    if on_tv():                                        # на ТВ — лише знак «К» (текст ховає CSS)
        return f'<div class="kn kn-plain"><div class="kn-main">{logo}{body}</div></div>' + tv_sov()
    return f'<div class="kn kn-plain"><div class="kn-main">{logo}{body}</div></div>'


def tv_state(icon: str, title: str, text: str, actions: list, extra: str = "") -> str:
    """Помилка / порожнеча для пульта (макети tv/11-*): одна зрозуміла дія, головна кнопка — початковий фокус.
    actions — [(підпис, href, головна)]."""
    btns = "".join(f'<a class="kn-btn {"kn-pri" if i == 0 else "kn-ghost"}" href="{esc(h)}"{" data-start" if i == 0 else ""}>{esc(t)}</a>'
                   for i, (t, h, _m) in enumerate(actions))
    return (f'<div class="kn-empty"><span class="kn-eic">{icon}</span><h2>{esc(title)}</h2><p>{text}</p>{extra}'
            f'<div class="kn-eact">{btns}</div></div>')


def login_tv(csrf: str, err: str, people: list, tail: bool) -> str:
    """Вхід (макети tv/10-login): аватарки (лише в tailnet) + «Ввести нік» з екранною клавіатурою. Меню нема."""
    who = ""
    if tail and people:
        who = (f'<form method="post" action="/kino/login" class="kn-who" aria-label="Хто дивиться"><input type="hidden" name="csrf" value="{esc(csrf)}">'
               + "".join(f'<button type="submit" name="uid" value="{u}" class="kn-av" data-u="{u}">{W.avatar_img(u, 64)}'
                         f'<span>{esc(W.dirs.name(u))}</span></button>' for u in people) + '</form>')
    sub = ("Вибери себе — mon надішле тобі в Discord кнопку «Так, це я»." if who
           else "Введи свій нік у Discord — mon надішле тобі кнопку «Так, це я».")
    note = "" if tail else '<p class="kn-lnote">Tailscale на цьому пристрої вимкнений — увійти можна, але відео йтиме повільно.</p>'
    return (f'<div class="kn-login"><header class="kn-lh"><span class="kn-lk">К</span><b>Кінозал</b></header>'
            f'<h1>Хто дивиться?</h1><p class="kn-lsub">{sub}</p>{err}{who}'
            f'<div class="kn-lact"><button type="button" class="kn-btn {"kn-ghost" if who else "kn-pri"}" data-kbd="post" data-action="/kino/login" '
            f'data-field="nick" data-csrf="{esc(csrf)}" data-lang="en" data-label="Увійти"{"" if who else " data-start"}>Ввести нік</button></div>{note}</div>')


def wait_tv(r, back: str, nick: str, csrf: str, ttl: int, hint: str = "") -> str:
    """Очікування підтвердження входу (макети tv/10-login-wait, -expired). Код — головний шлях; QR не робимо."""
    left = int(r["ts"] + ttl - time.time())
    since = int(time.time() - r["ts"])
    exp = r["state"] in ("no", "used") or left <= 0
    code = f'<div class="kn-lcode"><small>Код на екрані</small><b class="k-code">{esc(r["code"])}</b><span>має збігатися з кодом у ЛС</span></div>'
    if r["state"] == "no":
        st = '<p class="kn-lst kn-bad" id="kwaitmsg">Вхід відхилено в Discord. Нових запитів не буде 10&nbsp;хвилин.</p>'
    elif exp:
        st = '<p class="kn-lst kn-bad" id="kwaitmsg">Час вийшов — запит більше не дійсний</p>'
    else:
        st = f'<p class="kn-lst" id="kwaitmsg">Чекаю підтвердження · ще <span data-ttl="{left}">{left // 60}:{left % 60:02d}</span></p>'
    resend_in = 0 if exp else max(0, 60 - since)
    resend = (f'<form method="post" action="/kino/login" class="kn-rsf"><input type="hidden" name="csrf" value="{esc(csrf)}">'
              f'<input type="hidden" name="nick" value="{esc(nick)}"><button type="submit" class="kn-btn {"kn-pri" if exp else "kn-ghost"}"'
              f'{" data-start" if exp else ""}{f" disabled data-cd={resend_in}" if resend_in else ""}>Надіслати ще раз'
              f'{f" · <span data-cdt>0:{resend_in:02d}</span>" if resend_in else ""}</button></form>')
    again = exp and r["state"] != "no"      # після «Ні» повторити 10 хв не можна — головна тоді «Інший нік»
    other = f'<a class="kn-btn {"kn-ghost" if again else "kn-pri"}" href="{esc(back)}"{"" if again else " data-start"}>Інший нік</a>'
    acts = other if r["state"] == "no" else (resend + other) if again else (other + resend)
    steps = ('<ol class="kn-steps"><li><b>1</b><span>Відкрий <em>Discord</em> на телефоні</span></li>'
             '<li><b>2</b><span>У ЛС від <em>mon</em> натисни «Так, це я»</span></li>'
             '<li><b>3</b><span>ТВ увійде сам — нічого не тисни</span></li></ol>')
    note = f'<p class="kn-lnote">{esc(hint)}</p>' if hint else ""
    # kino.js опитує, лише поки є чого чекати («ok» під кінець строку теж): інакше «час вийшов» перезавантажував би себе без кінця
    poll = "" if exp and r["state"] != "ok" else ' id="kwait"'
    return (f'<div class="kn-login kn-wait"{poll}><header class="kn-lh"><span class="kn-lk">К</span><b>Кінозал</b></header>'
            f'<h1>Підтверди вхід у Discord</h1><div class="kn-wcols"><div class="kn-wl">{code}{st}<div class="kn-lact">{acts}</div></div>{steps}</div>{note}</div>')


def film_state_tv(it, user: dict):
    """/kino/{id} на ТВ, коли фільму нема, його прибрали або він ще не готовий (макети tv/11-gone). Головна кнопка — у фокусі."""
    if it and it["state"] not in ("removed", "ready"):
        pct = int(100 * (it["pct"] or 0))
        name = it["title"] + (f" ({it['year']})" if it["year"] else "")
        bar = f'<span class="bar kn-ebar"><i class="w{pct}"></i></span>'
        if it["state"] == "choosing":
            body = tv_state(ico(I["seed"], 34), name, "Серії ще не вибрані. Обери їх у кінозалі на телефоні чи комп'ютері.",
                            [("До кінозалу", "/kino", True)])
            return K.kpage(name, body, user, refresh=20)
        body = tv_state(ico(I["seed"], 34), name, f"Ще готується — {pct}%. Бот напише в Discord, коли можна дивитись.",
                        [("До кінозалу", "/kino", True)], bar)
        return K.kpage(name, body, user, refresh=20)
    if it:
        when = ""
        title = f"«{it['title']}» прибрали з кінозалу."
        body = tv_state(ico(I["home"], 34), "Цього фільму вже нема", f"{esc(title)} Можна знайти його знову або додати заново.{when}",
                        [(f"Шукати «{it['title'][:24]}»", "/kino/find?" + urlencode({"q": it["title"]}), True), ("На Афішу", "/kino", False)])
    else:
        body = tv_state(ico(I["home"], 34), "Такого фільму нема", "У кінозалі нема запису з таким номером.",
                        [("На Афішу", "/kino", True), ("Каталог", "/kino/catalog", False)])
    return K.kpage("Не знайдено", body, user, status=404)


async def kino_error(request: Request, code: int):
    """404/500 під /kino у стилі кінозалу. ТВ (макети tv/11-server) — лише для своїх, з однією зрозумілою дією;
    телефон і комп'ютер — картка з «На Афішу» (без доступу — без меню). None — звичайна сторінка помилки."""
    try:
        if request.url.path != "/kino" and not request.url.path.startswith("/kino/"):     # «/kinoo» — не кінозал
            return None
        tv = app_ua(request)[1]
        uid = request.session.get("uid")
        member = bool(uid) and K.kino_ok(uid)
        if tv and not member:
            return None
        user = await W.current_user(request) if member else None
        K.VIEWER.set(int(uid) if member else 0)
        K.REQ.set(request)
        W._path.set(request.url.path)          # 500 обробляється поза мідлварами — шляху для меню там нема
        code_line = ""
        if code != 404:
            ref = getattr(request.state, "err_ref", None) or secrets.token_hex(2).upper()
            core.log.error("kino %s 500 [%s] %s", "TV" if tv else "web", ref, request.url.path)
            now = dt.datetime.now(core.TZ)
            code_line = f'<p class="kn-ecode">Код помилки: {ref} · {now.day} {MONTHS[now.month - 1]}, {now:%H:%M}</p>'
        title = "Такої сторінки нема" if code == 404 else "Щось зламалось у нас"
        url = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        again = code != 404 and request.method == "GET"          # форму (POST) повторити посиланням не можна
        text = ("Посилання застаріло або сторінку прибрали." if code == 404 else
                "Помилку записано. Спробуй за хвилину. Повториться — скинь адміну код нижче." if again else
                "Помилку записано. Повернись назад і спробуй ще раз. Не допоможе — скинь адміну код нижче.")
        if tv:
            actions = ([("На Афішу", "/kino", True), ("Каталог", "/kino/catalog", False)] if code == 404 else
                       [("Спробувати ще раз", url, True), ("На Афішу", "/kino", False)] if again else
                       [("На Афішу", "/kino", True)])
            body = tv_state(ico(I["home"], 34), title, text, actions, code_line)
        else:
            retry = f'<a class="kn-btn kn-pri" href="{esc(url)}">Спробувати ще раз</a>' if again else ""
            body = (f'<div class="card center-card kn-err"><span class="big" aria-hidden="true">{"🕳️" if code == 404 else "🛠️"}</span>'
                    f'<h1>{title}</h1><p>{text}</p>{code_line}<div class="kn-eact">{retry}'
                    f'<a class="kn-btn {"kn-ghost" if retry else "kn-pri"}" href="/kino">На Афішу</a></div></div>')
        return K.kpage("Не знайдено" if code == 404 and not tv else "Помилка", body, user, status=code)
    except Exception:  # noqa: BLE001 — сторінка помилки не має сама падати
        core.log.exception("kino error page failed on %s", request.url.path)
        return None


def shell(body: str, uid: int) -> str:
    body = legacy(body)
    path = W._path.get().split("?")[0]
    full = W._path.get()
    tv = on_tv()
    act = _active(path, tv)
    light = bool(pref(uid)["light"])
    items = "".join(f'<a class="kn-i{" on" if href == act else ""}" href="{href}" aria-label="{name}"'
                    f'{" aria-current=page" if href == act else ""}{" data-kn=search" if key == "search" and tv else ""}>'
                    f'{ico(I[key])}<span class="kn-l">{name}</span></a>' for href, key, name in (RAIL if tv else RAIL_WEB))
    more_on = path in ("/kino/space", "/kino/net") or any(path.startswith(h.split("#")[0]) for h, *_ in (MORE if tv else MORE_WEB))
    stat = ""                                         # лише адмінам: статистика тестів швидкості (з IP) — одразу після «Тесту швидкості»
    if W.dirs.is_admin(W.guild_id(), uid):
        stat = (f'<a class="kn-fi" role="menuitem" href="/kino/speed/stats"><span class="kn-fic">{ico(I["speed"])}</span>'
                f'<span class="kn-ft"><b>Статистика швидкості</b>{"" if tv else "<small>хто й як качає, лише адміни</small>"}</span></a>')
    mine = ""                                         # власнику й ролям «Бох», «ГЕЙ БОХ»: хто дивиться і як підключений
    if not tv and W.dirs.can_see_net(uid):
        mine = (f'<a class="kn-fi" role="menuitem" href="/kino/net"><span class="kn-fic">{ico(I["people"])}</span>'
                '<span class="kn-ft"><b>Хто дивиться</b><small>підключення й підвисання</small></span></a>')
    if tv:                                            # ТВ: без описів, «Оновити програму» лише коли є що ставити, без «старого вигляду»
        v = K.app_version(K.REQ.get())
        rows = [m for m in MORE if m[1] != "app" or (v is not None and v < K.APP_LATEST)]
        fly = "".join(f'<a class="kn-fi" role="menuitem" href="{href}"><span class="kn-fic">{ico(I[key])}</span>'
                      f'<span class="kn-ft"><b>{"Оновити програму" if key == "app" else name}</b>'
                      f'{f"<small>{esc(K.app_name(K.APP_LATEST))}</small>" if key == "app" else ""}</span></a>'
                      + (stat if key == "speed" else "") for href, key, name, _sub in rows)
        fly += ('<hr class="kn-mhr">'
                f'<a class="kn-fi" role="menuitem" href="/logout"><span class="kn-fic">{ico(I["out"])}</span>'
                f'<span class="kn-ft"><b>Вийти</b><small>{esc(W.dirs.name(uid))}</small></span></a>')
    else:
        fly = "".join(f'<a class="kn-fi" role="menuitem" href="{href}"><span class="kn-fic">{ico(I[key])}</span>'
                      f'<span class="kn-ft"><b>{name}</b><small>{sub}</small></span></a>' + (stat if key == "speed" else "")
                      for href, key, name, sub in MORE_WEB)
        fly += mine
        req = K.REQ.get()
        if req is not None and req.scope.get("lan_client"):          # LAN-версія: назад на звичайний сайт
            fly += (f'<a class="kn-fi" href="{esc(W.WEB_URL)}/kino"><span class="kn-fic">{ico(I["home"])}</span>'
                    f'<span class="kn-ft"><b>Повернутись на звичайний сайт</b><small>через інтернет</small></span></a>')
        elif K.LAN_URL and W.dirs.has_lan_role(uid):                 # лише для ролі «Бох»: перейти на домашню адресу
            fly += (f'<a class="kn-fi" href="/kino/lan-go"><span class="kn-fic">{ico(I["seed"])}</span>'
                    f'<span class="kn-ft"><b>Локалка</b><small>напряму по домашній мережі</small></span></a>')
        if not (req is not None and req.scope.get("lan_client")):    # на LAN «Статистика» і «Вийти» недоступні (403)
            fly += (f'<a class="kn-fi kn-fold" href="/">{ico(I["stats"]).replace("<svg", "<svg class=kn-fic", 1)}'
                    f'Статистика серверу</a><a class="kn-fi" href="/logout">{ico(I["out"]).replace("<svg", "<svg class=kn-fic", 1)}'
                    f'Вийти · {esc(W.dirs.name(uid))}</a>')
    theme = _form("theme", f'<span class="kn-l">{"Темна тема" if light else "Світла тема"}</span>', "kn-i kn-theme", full,
                  ico(I["moon" if light else "sun"]))
    logo = (f'<a class="kn-logo" href="/kino"{" tabindex=-1" if tv else ""} aria-label="Кінозал — на Афішу"><span class="kn-k">К</span>'
            f'<span class="kn-l">Кінозал</span></a>')
    if tv:                                            # ТВ: власна клавіатура (її малює kino2.js), поле-«табло» не фокусується
        sov = tv_sov()
    else:
        sov = ('<div class="kn-sov" id="knsov" hidden><div class="kn-sbg" data-close="1"></div>'
               '<div class="kn-sbox" role="dialog" aria-label="Пошук"><form class="kn-sin" method="get" action="/kino/find">'
               f'{ico(I["search"])}<input name="q" id="knq" autocomplete="off" placeholder="Назва фільму чи серіалу — у нас і на TMDB" '
               'aria-label="Що шукаємо"><span class="kn-shint">у нас + TMDB</span>'
               '<button type="button" class="kn-x" data-close="1" aria-label="Закрити пошук">✕</button></form>'
               '<div id="knres" class="kn-res" aria-live="polite"><p class="kn-hint">Почни вводити назву — покажу, що є в нас, '
               'а чого нема — знайду на TMDB зі сторінкою, трейлером і кнопкою «Скачати нам».</p></div></div></div>')
    return (f'<div class="kn">'
            f'<nav class="kn-rail" aria-label="Меню кінозалу"><div class="kn-rin">'
            f'{logo}{items}<hr class="kn-hr">'
            f'<details class="kn-more"><summary class="kn-i{" on" if more_on else ""}" aria-label="Ще: {"статистика роздач, мій список, рулетка, програма" if tv else "статистика роздач, мій список, довідка, програма"}">{ico(I["more"])}'
            f'<span class="kn-l">Ще</span><span class="kn-l kn-arr" aria-hidden="true">›</span></summary>'
            f'<div class="kn-fly"><div class="kn-box" role="menu">{fly}</div></div></details>'
            f'{theme}</div></nav>'
            f'<div class="kn-main">{body}</div></div>' + sov)


def wrap(doc: str, body_new: bool, uid: int) -> str:
    """Підміна в готовому HTML сторінки: стилі/скрипт нового вигляду, клас для теми й повної ширини."""
    extra = (f'<link rel="stylesheet" href="{W.asset("kino2.css")}">'
             f'<script src="{W.asset("kino2.js")}" defer></script>')
    doc = doc.replace("</head>", extra + "\n</head>", 1)
    if on_tv():                                        # ТВ: клас одразу з сервера — без «стрибка» рейки зліва до смуги вгорі
        doc, n_sub = re.subn(r'<html([^>]*)>', lambda m: '<html' + m.group(1).replace(' class="', ' class="tv app ', 1)
                             + ('' if ' class="' in m.group(1) else ' class="tv app"') + '>', doc, count=1)
        if not n_sub:
            core.log.warning("kino.wrap: на ТВ не вдалося поставити клас tv на <html> — шаблон змінився?")
    if body_new:
        cls = "kn-body kn-light" if uid and pref(uid)["light"] else "kn-body"
        doc = doc.replace("<body>", f'<body class="{cls}">', 1).replace('<main id="main"', '<main id="main" class="knm"', 1)
    return doc


# ─── Дані для карток ────────────────────────────────────────────────────────

def _backdrop(it) -> str | None:
    """Фон з кешу TMDB (без запиту в мережу)."""
    if not it["tmdb_id"]:
        return None
    prefix = f"{it['kind'] or 'movie'}:{it['tmdb_id']}"
    r = core.db.q("SELECT data FROM kino_tmdb WHERE key IN (?,?,?,?) ORDER BY key DESC LIMIT 1",
                  (prefix + ":6", prefix + ":5", prefix + ":4", prefix + ":3"))
    try:
        return json.loads(r[0]["data"]).get("backdrop") if r else None
    except (ValueError, AttributeError):
        return None


def _ready_groups(gid: int, kind: str | None = None, loading: bool = False) -> list[tuple[dict, list]]:
    """Групи записів кінозалу. loading=True — додати й ті, що вже качаються/готуються (для Каталогу: з позначкою «качається»)."""
    states = "'ready','downloading','processing'" if loading else "'ready'"
    rows = core.db.q(f"SELECT * FROM kino_items WHERE guild_id=? AND state IN ({states}) ORDER BY COALESCE(ready_ts, ts) DESC",
                     (gid,))
    groups: dict = {}
    order = []
    for it in rows:
        gk = kino_engine.group_key(it)
        if gk not in groups:
            order.append(gk)
        groups.setdefault(gk, []).append(it)
    out = [(next((x for x in groups[gk] if x["state"] == "ready"), groups[gk][0]), groups[gk]) for gk in order]
    return [x for x in out if kind is None or (x[0]["kind"] or "movie") == kind]


def _seen_counts() -> dict[int, set]:
    seen: dict[int, set] = {}
    for r in core.db.q("SELECT DISTINCT item_id, uid FROM kino_watch"):
        seen.setdefault(r["item_id"], set()).add(r["uid"])
    # Версії фільму однакової тривалості — один перегляд: усі їхні картки показують однакове число,
    # а людина, що дивилась кілька версій, рахується один раз.
    movies = core.db.q("SELECT * FROM kino_items WHERE kind='movie' AND state='ready' AND tmdb_id IS NOT NULL")
    done: set = set()
    for it in movies:
        if it["id"] in done:
            continue
        grp = kino_engine.version_cluster(it, [r for r in movies if r["guild_id"] == it["guild_id"]
                                               and r["tmdb_id"] == it["tmdb_id"]])
        done.update(r["id"] for r in grp)
        if len(grp) > 1:
            union = set().union(*(seen.get(r["id"], set()) for r in grp))
            for r in grp:
                seen[r["id"]] = set(union)
    return seen


_RE_BRACKETS = re.compile(r"\s*[\(\[][^)\]]*[\)\]]\s*")


def series_key(it) -> str:
    """Назва серіалу без дужок («Неосяжна блакить (Сезон 3)» і «… (Сезон 2)» — один серіал)."""
    t = re.sub(r"\s+", " ", _RE_BRACKETS.sub(" ", (it["title"] or "")).casefold()).strip(" .-–:,")
    return t


def _title_year(it) -> str | None:
    m = re.search(r"[\(\[]\s*((?:19|20)\d\d)\s*[\)\]]", it["title"] or "")
    return m.group(1) if m else None


def same_series(known_tmdb: set, known_years: set, it) -> bool:
    """Чи можна додати запис до картки серіалу: інший TMDB або інший рік у дужках — це інший серіал."""
    if it["tmdb_id"] and known_tmdb and it["tmdb_id"] not in known_tmdb:
        return False
    year = _title_year(it)
    return not (year and known_years and year not in known_years)


def season_of(it) -> int | None:
    m = re.search(r"(?:сезон|season)\D{0,3}(\d{1,2})|\bS(\d{1,2})\b", it["release"] or "", re.I)
    return int(m.group(1) or m.group(2)) if m else None


_NAMED_SEASONS = re.compile(r"(?:сезон[иі]?|seasons?)\D{0,3}(\d{1,2})(?:[-–—](\d{1,2}))?(?!\d)"
                            r"|\bS(\d{1,2})(?:[-–—]S?(\d{1,2}))?\b", re.I)


def release_seasons(records) -> list[int]:
    """Сезони, які справді є в записах: за файлами, а поки їх нема — за назвою роздачі. Для підписів, за якими
    видаляють: збірка «Сезони 1-3» не має називатись «Сезон 1»."""
    found: set[int] = set()
    for r in records:
        names = [f.get("src") or "" for f in K.meta_of(r).get("files") or [] if isinstance(f, dict)]
        if r["state"] != "ready" or not names:     # у готового після видалення сезону його назви лишаються у files
            try:
                names += [f.get("name") or "" for f in json.loads(r["files"] or "[]")]
            except (ValueError, TypeError, AttributeError):
                pass
        seasons = {kino.episode_of(n)[0] for n in names} - {None}
        if not seasons:
            m = _NAMED_SEASONS.search(r["release"] or "")
            if m:
                first = int(m.group(1) or m.group(3))
                seasons = set(range(first, int(m.group(2) or m.group(4) or first) + 1)) or {first}
        found |= seasons
    return sorted(found)


def seasons_label(seasons: list[int]) -> str:
    if not seasons:
        return ""
    if len(seasons) == 1:
        return f"Сезон {seasons[0]}"
    first, last = seasons[0], seasons[-1]
    return f"Сезони {first}–{last}" if last - first + 1 == len(seasons) else "Сезони " + ", ".join(map(str, seasons))


def _catalog_groups(gid: int, kind: str | None = None, loading: bool = False) -> list[tuple[dict, list]]:
    """Фільми з однаковим TMDB і серіали з однаковою назвою (інші сезони, інші релізи) — одна картка."""
    grouped: list[tuple[dict, list]] = []
    movies: dict[tuple, int] = {}
    series: dict[tuple, int] = {}
    series_ids: dict[int, tuple[set, set]] = {}        # індекс картки → відомі TMDB і роки в дужках
    for it, items in _ready_groups(gid, kind, loading):
        if it["kind"] == "movie" and it["tmdb_id"]:
            key, bag = (it["guild_id"], it["tmdb_id"]), movies
        elif it["kind"] == "series" and series_key(it):
            key, bag = (it["guild_id"], series_key(it)), series
        else:
            key, bag = None, None
        if key is not None and key in bag and it["kind"] == "series":
            if not same_series(*series_ids[bag[key]], it):
                key = None                             # різні серіали з однаковою назвою — не склеюємо
        if key is None or key not in bag:
            if key is not None:
                bag[key] = len(grouped)
                if it["kind"] == "series":
                    series_ids[bag[key]] = ({it["tmdb_id"]} - {None}, {_title_year(it)} - {None})
            grouped.append((it, list(items)))
            continue
        index = bag[key]
        selected, existing = grouped[index]
        existing.extend(items)
        if it["kind"] == "series":                     # на картці — найновіший готовий запис; постер беремо з будь-якого
            ids_, years_ = series_ids[index]
            ids_.update({it["tmdb_id"]} - {None})
            years_.update({_title_year(it)} - {None})
            newer = (season_of(it) or 0, it["id"]) > (season_of(selected) or 0, selected["id"])
            pick = it if it["state"] == "ready" and (selected["state"] != "ready" or newer) else selected
            if not (pick["poster"] or "").strip():
                other = next((x["poster"] for x in existing if (x["poster"] or "").strip()), None)
                if other:
                    pick = {**dict(pick), "poster": other}
            grouped[index] = (pick, existing)
        elif selected["state"] != "ready" and it["state"] == "ready":
            grouped[index] = (it, existing)
    return grouped


def card(href: str, it, tag: str = "", sub: str = "", extra: str = "", foot: str = "") -> str:
    name = it["title"] + (f" ({it['year']})" if it["year"] else "")
    return (f'<a class="kn-card" href="{esc(href)}" data-name="{esc(name.lower())}"><span class="kn-pw">{K.poster_html(it)}'
            f'{f"<span class=kn-tag>{tag}</span>" if tag else ""}{extra}</span>'
            f'<span class="kn-cn">{esc(it["title"])}</span><span class="kn-cs">{esc(sub)}</span>{foot}</a>')


def item_card(it, grp: list, seen: dict, catalog_versions: bool = False) -> str:
    if it["state"] != "ready":                         # ще не готовий: відкриваємо сторінку прогресу, дивитись ще нема чого
        pct = int(100 * (it["pct"] or 0))
        paused = K.pause_kind(it)
        busy = it["state"] == "processing"
        done = "У черзі" if busy and it["stage"] == "queued" else f"{pct}%"     # у черзі відсоток ще не рахується
        return card(f"/kino/manage/{it['id']}", it, f"На паузі {pct}%" if paused else (done if busy else f"⬇ {pct}%"),
                    " · ".join(b for b in (str(it["year"] or ""), K.PAUSE_TEXT[paused][0] if paused
                                           else "готується" if busy else "качається") if b))
    files = [f for x in grp for f in K.meta_of(x).get("files", [])]
    tag = ""
    version_count = len({kino_engine.group_key(x) for x in grp}) if catalog_versions and it["kind"] == "movie" else 1
    parts = len({kino_engine.group_key(x) for x in grp}) if catalog_versions and it["kind"] == "series" else 1
    if parts > 1:                                      # кілька записів одного серіалу: сезони або різні релізи
        seasons = {season_of(x) for x in grp}
        tag = (plural(len(seasons), "сезон", "сезони", "сезонів") if None not in seasons and len(seasons) == parts
               else plural(parts, "версія", "версії", "версій"))
    elif version_count > 1:
        tag = plural(version_count, "версія", "версії", "версій")
    elif any("2160" in (K.quality(f) or "") or (f.get("height") or 0) >= 2000 for f in files):
        tag = "4K"
    elif (it["kind"] or "") == "series":
        tag = f"{len(files)} сер."
    n_seen = len(set().union(*(seen.get(x["id"], set()) for x in grp)))
    sub = " · ".join(b for b in (str(it["year"] or ""), "серіал" if it["kind"] == "series" else "",
                                 f"👁{chr(160) if not on_tv() else chr(32)}{n_seen}" if n_seen else "") if b)
    if version_count > 1 and any(x["state"] == "downloading" for x in grp):
        sub += " · інша версія завантажується"
    elif version_count > 1 and any(x["state"] == "processing" for x in grp):
        sub += " · інша версія готується"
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
    ids = [v["iid"] for v in grp if v.get("iid")]
    if ids and core.db.q("SELECT 1 FROM kino_items WHERE id IN (%s) AND state NOT IN ('meta','choosing') LIMIT 1"
                         % ",".join("?" * len(ids)), tuple(ids)):
        tag = "✓ у кінозалі"
    elif ids:
        tag = "⏳ готується"                      # додали, але серії ще не вибрані — у залі поки нема чого дивитись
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
    if right is SEARCH_BOX and on_tv():                # ТВ: пошук — у смузі меню, поле вводу в шапці не потрібне
        right = ""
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
        what, pct, show_bar = K.item_status(it)
        progress_bar = K.bar_html(it, pct) if show_bar else ''
        icon = bico("dl" if it["state"] == "downloading" else "hist")
        what = re.sub(r"^[^\w(«]+", "", what)
        rows.append(f'<a class="kn-dl" href="/kino/manage/{it["id"]}"><b>{esc(it["title"])}</b>'
                    f'<span class="kn-cs">{icon} {esc(what)} · {esc(W.dirs.name(it["added_by"]))}</span>'
                    f'{progress_bar}</a>')
    return f'<section class="kn-sec"><h2>Завантаження</h2><div class="kn-dls">{"".join(rows)}</div></section>'


# ─── «Прибрати з Продовжити»: лише позначка для людини — історію перегляду (kino_watch) не чіпаємо ───

def _hide_ids(it) -> list[int]:
    """Що ховається разом: увесь серіал (усі записи групи) або всі версії фільму."""
    rows = kino_engine.group_items(core.db, it) if it["kind"] == "series" else K.version_group(it)
    return list(dict.fromkeys([it["id"], *(r["id"] for r in rows)]))


def _is_hidden(hidden: dict, it, ts) -> bool:
    """Сховано, доки після натискання «прибрати» не було нового перегляду."""
    return bool(hidden) and (ts or 0) <= max(hidden.get(i, -1) for i in _hide_ids(it))


def _hide_form(iid: int, title: str) -> str:
    req = K.REQ.get()
    if req is None:
        return ""
    here = req.url.path + (f"?{req.url.query}" if req.url.query else "")
    return (f'<form method="post" action="/kino/continue/hide" class="kn-cx">'
            f'<input type="hidden" name="csrf" value="{esc(K.csrf_token(req))}"><input type="hidden" name="iid" value="{iid}">'
            f'<input type="hidden" name="next" value="{esc(here)}">'
            f'<button type="submit" title="Прибрати зі списку" aria-label="Прибрати з «Продовжити»: {esc(title)}">'
            f'{ico("M6 6l12 12M18 6L6 18", 18)}<span>Прибрати</span></button></form>')


def _take_undo(request: Request) -> str:
    u = request.session.pop("kundo", None)
    if not u:
        return ""
    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return (f'<div class="k-note kn-undo" role="status"><span>«{esc(u["title"])}» прибрано зі списку. '
            f'Повернеться, коли знову почнеш дивитись.</span>'
            f'<form method="post" action="/kino/continue/show" class="kn-f">'
            f'<input type="hidden" name="csrf" value="{esc(K.csrf_token(request))}">'
            f'<input type="hidden" name="iid" value="{int(u["iid"])}"><input type="hidden" name="next" value="{esc(here)}">'
            f'<button type="submit" class="kn-btn kn-ghost" data-start>Повернути</button></form></div>')


async def _continue_set(request: Request, hide: bool):
    """Позначка лише для того, хто натиснув: uid — тільки з сесії."""
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    if form is None:
        K.flash(request, "Не вийшло. Онови сторінку й спробуй ще раз.")
        return RedirectResponse("/kino", status_code=303)
    back = RedirectResponse(_safe_next((form.get("next") or ["/kino"])[0]), status_code=303)
    try:
        iid = int((form.get("iid") or [""])[0])
        if -(1 << 48) < iid < 0:                        # картка роздачі (_seed_hide_id) — лише своя позначка «сховано»
            if hide:
                core.db.x("INSERT OR REPLACE INTO kino_hidden(uid, item_id, ts) VALUES(?,?,?)",
                          (user["id"], iid, int(time.time())))
                title = next((K.seed_item(x)[0]["title"] for x in K._seed_cache.get("list") or []
                              if _seed_hide_id(x["hash"]) == iid), "Роздачу")
                request.session["kundo"] = {"iid": iid, "title": str(title)[:150]}
            else:
                core.db.x("DELETE FROM kino_hidden WHERE uid=? AND item_id=?", (user["id"], iid))
            return back
        it = K.item(iid)
    except (ValueError, OverflowError):
        return back
    if not it or it["guild_id"] != W.guild_id():
        return back
    uid = user["id"]
    ids = _hide_ids(it)
    if hide:
        now = int(time.time())
        for i in ids:
            core.db.x("INSERT OR REPLACE INTO kino_hidden(uid, item_id, ts) VALUES(?,?,?)", (uid, i, now))
        request.session["kundo"] = {"iid": it["id"], "title": (it["title"] or "")[:150]}
    else:
        core.db.x("DELETE FROM kino_hidden WHERE uid=? AND item_id IN (%s)" % ",".join("?" * len(ids)), (uid, *ids))
    return back


@app.post("/kino/continue/hide")
async def kino_continue_hide(request: Request):
    return await _continue_set(request, True)


@app.post("/kino/continue/show")
async def kino_continue_show(request: Request):
    return await _continue_set(request, False)


def _seed_hide_id(h: str) -> int:
    """Роздача в kino_hidden: відʼємне число з хешу, щоб не перетнутись з id фільмів залу."""
    return -int(h[:12], 16) or -1


def _seed_continue(uid: int, hidden: dict) -> list[tuple[int, str]]:
    """Недодивлені роздачі для «Продовжити» — ті, що ще є в нас, з приміткою «Роздача»."""
    out = []
    for x in K._seed_cache.get("list") or []:
        h = x["hash"]
        w = K.seed_watch(h).get(uid)
        if not w or (w.get("pos") or 0) <= 60 or not w.get("dur") or K.is_done(w["pos"], w["dur"]):
            continue
        ts, hid = int(w.get("ts") or 0), _seed_hide_id(h)
        if ts <= hidden.get(hid, -1):
            continue
        # забрали в кінозал і вже дивились там пізніше — лишається картка залу
        if x.get("iid") and core.db.q("SELECT 1 FROM kino_watch WHERE uid=? AND item_id=? AND ts>=?", (uid, x["iid"], ts)):
            continue
        it, _ = K.seed_item(x)
        n = int(w.get("n") or 0)
        v = next((v for v in (K._seed_files.get(h) or (0, []))[1] if v["i"] == n), None)
        ep = K.seed_ep(v["name"]) if v else ""
        pct = int(100 * w["pos"] / w["dur"])
        note = " · ".join(b for b in ("🌱 Роздача", ep) if b)
        out.append((ts, f'<div class="kn-cw"><a class="kn-cont" href="/kino/seed/{esc(h)}?i={n}#play" data-h="{esc(h)}" '
                        f'data-i="{n}">{K.poster_html(it, "mini")}<span class="kn-ct"><b>{esc(it["title"])}</b>'
                        f'<span class="kn-cs">{esc(note)} · продовжити з {K.fmt_time(w["pos"])}</span>'
                        f'<span class="bar k-thin"><i class="w{pct}"></i></span></span></a>{_hide_form(hid, it["title"])}</div>'))
    return out


def _continue_html(uid: int, *, show_next: bool = False) -> str:
    mine = core.db.q("SELECT w.*, k.title FROM kino_watch w JOIN kino_items k ON k.id=w.item_id "
                     "WHERE w.uid=? AND k.state='ready' AND w.pos>60 AND NOT " + K.done_sql("w") + " ORDER BY w.ts DESC",
                     (uid,))
    hidden = {r["item_id"]: r["ts"] for r in core.db.q("SELECT item_id, ts FROM kino_hidden WHERE uid=?", (uid,))}
    cards = []                                         # (ts, html)
    shown = set()                                      # серіали, що вже є в «Продовжити» (група записів)
    movies = set()                                     # (primary групи версій, файл), що вже мають картку
    for w in mine:                                     # без LIMIT у SQL: прибрані не мають займати місце в шести картках
        if len(cards) >= 6:
            break
        it = K.item(w["item_id"])
        if not it:
            continue
        if it["kind"] == "movie":                      # версії однакової тривалості — одна картка, за найсвіжішим рядком групи
            ids = [r["id"] for r in K.version_group(it)] if K.movie_n(it) == w["n"] else [it["id"]]
            key = (min(ids), w["n"])                   # (primary, файл): CD1/CD2 багатофайлового фільму не зливаються
            if key in movies:
                continue
            movies.add(key)
            if len(ids) > 1:
                got = core.db.q("SELECT * FROM kino_watch WHERE uid=? AND n=? AND item_id IN (%s) ORDER BY ts DESC LIMIT 1"
                                % ",".join("?" * len(ids)), (uid, w["n"], *ids))
                if got:
                    if K.is_done(got[0]["pos"], got[0]["dur"]) or (got[0]["pos"] or 0) <= 60:
                        continue
                    w = got[0]
        if _is_hidden(hidden, it, w["ts"]):
            continue
        f = next((x for x in K.meta_of(it).get("files", []) if x["n"] == w["n"]), {})
        ep = K.ep_label(f, w["n"]) + " · " if it["kind"] == "series" else ""
        pct = int(100 * w["pos"] / w["dur"]) if w["dur"] else 0
        shown.add(kino_engine.group_key(it))
        go = K.for_viewer(it)["id"]                    # повільний шлях: легша версія замість 4K (прогрес спільний)
        cards.append((w["ts"], f'<div class="kn-cw"><a class="kn-cont" href="/kino/{go}?n={w["n"]}" data-iid="{go}" data-n="{w["n"]}">{K.poster_html(it, "mini")}'
                     f'<span class="kn-ct"><b>{esc(it["title"])}</b><span class="kn-cs">{esc(ep)}продовжити з {K.fmt_time(w["pos"])}</span>'
                     f'<span class="bar k-thin"><i class="w{pct}"></i></span></span></a>{_hide_form(it["id"], it["title"])}</div>'))
    if show_next or on_tv():
        cards += _next_up(uid, shown, 6 - len(cards), hidden)
    cards += _seed_continue(uid, hidden)
    cards = sorted(cards, key=lambda c: -c[0])[:6]
    if not cards:
        return ""

    return f'<section class="kn-sec"><h2>Продовжити</h2><div class="kn-row kn-fadex">{"".join(h for _, h in cards)}</div></section>'


_EPS_CACHE: dict = {}
_EPS_TR: dict = {}


def _ep_name(it, f: dict) -> str:
    """Назва серії з кешу TMDB (без запиту в мережу; переклад — якщо вже є в kino_tr)."""
    s, e = kino.episode_of(f.get("src", ""))
    if not e or not it["tmdb_id"]:
        return ""
    ck = (it["tmdb_id"], s or 1)
    hit = _EPS_CACHE.get(ck)
    if not hit or time.time() - hit[0] > 120:          # кеш сезону на 2 хв: історія/Афіша не б'ють БД на кожну серію
        r = core.db.q("SELECT data FROM kino_tmdb WHERE key=?", (f"tv:{it['tmdb_id']}:s{s or 1}",))
        try:
            eps = (json.loads(r[0]["data"]).get("eps") or {}) if r else {}
        except (ValueError, AttributeError, TypeError):
            eps = {}
        hit = _EPS_CACHE[ck] = (time.time(), eps)
        if len(_EPS_CACHE) > 400:
            _EPS_CACHE.clear()
    name = (hit[1].get(str(e)) or {}).get("name") or ""
    if not name:
        return ""
    tk = (name,)
    th = _EPS_TR.get(tk)
    if not th or time.time() - th[0] > 120:
        th = _EPS_TR[tk] = (time.time(), kinotmdb.tr_cached([name]).get(name, name))
        if len(_EPS_TR) > 800:
            _EPS_TR.clear()
    return th[1]


def _next_up(uid: int, shown: set, room: int, hidden: dict) -> list[tuple[int, str]]:
    """«Далі: S04E02 · назва» — серію досмотрено (≥ 93 %), наступна є в кінозалі й ще не почата."""
    if room <= 0:
        return []
    done = core.db.q("SELECT w.item_id, w.n, w.ts FROM kino_watch w JOIN kino_items k ON k.id=w.item_id "
                     "WHERE w.uid=? AND k.state='ready' AND k.kind='series' AND " + K.done_sql("w") + " "
                     "AND w.ts>? ORDER BY w.ts DESC", (uid, time.time() - 30 * 86400))
    out = []
    for w in done:
        it = K.item(w["item_id"])
        if not it or kino_engine.group_key(it) in shown:
            continue
        shown.add(kino_engine.group_key(it))           # лише найсвіжіше досмотрене цього серіалу
        if _is_hidden(hidden, it, w["ts"]):
            continue
        nx = K.next_episode(it, w["n"])
        if not nx:
            continue
        nit = K.item(nx[0]) if nx[0] != it["id"] else it
        if not nit or nit["state"] != "ready" or core.db.q(
                "SELECT 1 FROM kino_watch WHERE uid=? AND item_id=? AND n=? AND pos>60", (uid, nx[0], nx[1])):
            continue
        f = next((x for x in K.meta_of(nit).get("files", []) if x["n"] == nx[1]), {})
        name = _ep_name(nit, f)
        sub = "Далі: " + K.ep_label(f, nx[1]) + (f" · «{name}»" if name else "")
        out.append((w["ts"], f'<div class="kn-cw"><a class="kn-cont" href="/kino/{nit["id"]}?n={nx[1]}" data-iid="{nit["id"]}" data-n="{nx[1]}">{K.poster_html(nit, "mini")}'
                             f'<span class="kn-ct"><b>{esc(nit["title"])}</b><span class="kn-cs">{esc(sub)}</span>'
                             f'<span class="bar k-thin"><i class="w0"></i></span></span></a>{_hide_form(nit["id"], nit["title"])}</div>'))
        if len(out) >= room:
            break
    return out


# ─── «Зараз дивляться друзі» на Афіші ──────────────────────────────────────

def app_ua(request: Request) -> tuple[bool, bool]:
    """(програма KinoTV, телевізор): UA програми — «… KinoTV/1 v15 TV» (див. MainActivity)."""
    ua = request.headers.get("user-agent", "")
    return "KinoTV/" in ua, bool(re.search(r"KinoTV/\S+(?: v\d+)? TV\b", ua))


def live_rooms(uid: int) -> list[dict]:
    """Усі кімнати сайту, де зараз хтось є (лише читаємо kinoweb.rooms). Свої — з позначкою mine."""
    out = []
    seeds_by_h = {x["hash"]: x for x in K._seed_cache.get("list") or []}
    for key, room in list(K.rooms.items()):
        uids = list(dict.fromkeys(room.peers.values()))
        if not uids:
            continue
        a, n = key
        pos = room.now_pos()
        d = {"key": f"{a}/{n}", "uids": uids, "pos": pos, "playing": room.playing, "mine": uid in uids, "n": n}
        if isinstance(a, int):
            it = K.item(a)
            if not it or it["state"] != "ready":
                continue
            f = next((x for x in K.meta_of(it).get("files", []) if x["n"] == n), {})
            ws = core.db.q("SELECT MAX(dur) d FROM kino_watch WHERE item_id=? AND n=?", (a, n))
            go = K.for_viewer(it)["id"]                # повільний шлях: легша версія, кімната та сама
            d.update(it=it, iid=go, href=f"/kino/{go}?n={n}", dur=f.get("duration") or (ws[0]["d"] if ws else 0) or 0)
            if it["kind"] == "series":
                name = _ep_name(it, f)
                d["ep"] = (K.ep_label(f, n), f"«{name}»" if name else "")
            else:
                d["ep"] = ("", " · ".join(b for b in ("Фільм", str(it["year"] or "")) if b))
        elif isinstance(a, str) and a.startswith("s"):
            h = a[1:]
            x = seeds_by_h.get(h)
            if not x:
                continue
            it, _ = K.seed_item(x)
            vids = (K._seed_files.get(h) or (0, []))[1]
            v = next((v for v in vids if v["i"] == n), None)
            ep = K.seed_ep(v["name"]) if v else ""
            durs = [w.get("dur") or 0 for w in K.seed_watch(h).values() if w.get("n") == n]
            d.update(it=it, h=h, href=f"/kino/seed/{h}?i={n}#play", dur=max(durs or [0]),
                     ep=(ep, "Роздача") if ep else ("", " · ".join(b for b in ("Роздача", str(it["year"] or "")) if b)))
        else:
            continue
        out.append(d)
    out.sort(key=lambda d: (d["mine"], -len(d["uids"])))        # спершу друзі, більші кімнати — першими
    return out


def _live_card(d: dict) -> str:
    it, uids = d["it"], d["uids"]
    avs = "".join(W.avatar_img(u, 24) for u in uids[:3]) + (f"<i>+{len(uids) - 3}</i>" if len(uids) > 3 else "")
    names = ", ".join(esc(W.dirs.name(u)) for u in uids[:2]) + (f" і ще {len(uids) - 2}" if len(uids) > 2 else "")
    code, rest = d["ep"]
    ep = (f"<b>{esc(code)}</b>" if code else "") + (" · " if code and rest else "") + esc(rest)
    dur = d["dur"]
    pos = min(d["pos"], dur) if dur else d["pos"]
    pct = max(0, min(100, int(100 * pos / dur))) if dur else 0
    when = K.fmt_time(pos) + (f" з {K.fmt_time(dur)}" if dur else "")
    st = "▶" if d["playing"] else "❚❚ пауза ·"
    data = (f'data-iid="{d["iid"]}" data-n="{d["n"]}"' if "iid" in d else f'data-h="{esc(d["h"])}" data-i="{d["n"]}"')
    return (f'<a class="kn-live{" kn-mine" if d["mine"] else ""}" href="{esc(d["href"])}" {data} data-key="{esc(d["key"])}">'
            f'{K.poster_html(it)}<span class="kn-lb"><span class="kn-lt">{esc(it["title"])}</span>'
            f'<span class="kn-le">{ep}</span>'
            f'<span class="kn-lw"><span class="kn-avs">{avs}</span><span>{names}</span></span>'
            f'<span class="kn-lp">{st} {when}<span class="kn-ljoin">Приєднатися</span></span></span>'
            f'<span class="kn-lbar"><i class="w{pct}"></i></span></a>')


def voice_url(uids: list[int], app: bool = False) -> str:
    """Посилання на голосовий канал Discord, де зараз сидить найбільше глядачів кімнати ("" — нікого у войсі)."""
    if not uids:
        return ""
    try:
        gid = W.guild_id()
        qs = ",".join("?" * len(uids))
        rows = core.db.q(f"SELECT channel_id, COUNT(*) c, MAX(start) s FROM sessions "
                         f"WHERE guild_id=? AND end IS NULL AND user_id IN ({qs}) GROUP BY channel_id "
                         f"ORDER BY c DESC, s DESC LIMIT 1", (gid, *uids))
    except Exception:                                   # кнопка — другорядна: збій БД не ламає Афішу
        return ""
    if not rows or not gid or not rows[0]["channel_id"]:
        return ""
    # у браузері відкриваємо програму Діскорда (discord://); програма KinoTV схему не знає, але https-посилання на канал
    # віддає назовні, і Діскорд перехоплює його сам
    base = "https://discord.com" if app else "discord://-"
    return f"{base}/channels/{int(gid)}/{int(rows[0]['channel_id'])}"


def _live_cell(d: dict, app: bool = False) -> str:
    """Картка в обгортці + кнопка «У голосовий» поруч (вкладені <a> недопустимі). Лише поза ТВ."""
    url = voice_url(d["uids"], app)
    tgt = ' target="_blank"' if app else ""
    btn = (f'<a class="kn-lvoice" href="{esc(url)}"{tgt} rel="noopener noreferrer" '
           f'aria-label="У голосовий канал Discord: {esc(d["it"]["title"])}">{bico("head")}У голосовий</a>' if url else "")
    return f'<div class="kn-lcell" data-key="{esc(d["key"])}">{_live_card(d)}{btn}</div>'


def live_inner(uid: int, voice: bool = False, app: bool = False) -> tuple[str, list[str]]:
    """Вміст секції «Зараз дивляться друзі» і ключі кімнат (для оновлення кожні 15 с, /kino/api/live).
    voice=True (сайт, не ТВ): картки в обгортці з кнопкою «У голосовий»."""
    lst = live_rooms(uid)
    if not lst:
        return '<p class="kn-lnone"><span class="kn-dot"></span>Зараз ніхто не дивиться</p>', []
    return ('<h2><span class="kn-dot"></span>Зараз дивляться друзі</h2><div class="kn-lrow">'
            + "".join((_live_cell(d, app) if voice else _live_card(d)) for d in lst) + '</div>'), [d["key"] for d in lst]


def live_html(uid: int, tv: bool = True, app: bool = False) -> str:
    inner, keys = live_inner(uid, voice=not tv, app=app)
    return (f'<section class="kn-sec kn-livesec{" kn-tvonly" if tv else ""}{"" if keys else " kn-lempty"}" id="knlive" '
            f'aria-label="Зараз дивляться друзі">{inner}</section>')


# ─── Афіша ──────────────────────────────────────────────────────────────────

async def catalog(request: Request, user: dict) -> HTMLResponse:
    uid, gid = user["id"], W.guild_id()
    groups = _catalog_groups(gid)                      # як у Каталозі: кілька роздач одного фільму — одна картка
    seen = _seen_counts()
    parts = [K.take_flash(request), _take_undo(request), _head("Афіша", "", SEARCH_BOX)]
    if not K.fast_path(request):
        parts.append(K.tailnet_note())
    is_app, is_tv = app_ua(request)
    lst = await seeds()                                # до «дивляться» й «Продовжити»: обидва беруть роздачі з цього кешу
    parts.append(live_html(uid, tv=is_tv, app=is_app))
    parts.append(_continue_html(uid, show_next=True))
    if groups:                                         # мозаїка: найновіше велике + чотири поруч
        top = groups[:5]
        it, grp = top[0]
        bd = _backdrop(it)
        img = (f'<img class="kn-bd" src="{esc(bd)}" alt="" decoding="async">' if bd
               else K.poster_html(it, "kn-bdp"))
        meta = " · ".join(b for b in (str(it["year"] or ""), "серіал" if it["kind"] == "series" else "фільм") if b)
        small = "".join(item_card(x, g, seen, catalog_versions=True) for x, g in top[1:])
        mosaic = (f'<section class="kn-mosaic"><a class="kn-big" href="/kino/{it["id"]}">{img}<span class="kn-bigtx">'
                  f'<span class="kn-kick">Новинка</span><b>{esc(it["title"])}</b><span>{esc(meta)}</span>'
                  f'<span class="kn-btn kn-pri">{bico("play")}Дивитись</span></span></a><div class="kn-four">{small}</div></section>')
        if is_tv:
            parts.append(mosaic)
        else:                                          # сайт: «Нове в кінозалі» + один рядок на весь каталог (замість повної сітки)
            row = (f'<a class="kn-catall" href="/kino/catalog"><span class="kn-cai">{ico(I["series"])}</span><span class="kn-cat">'
                   f'<b>Увесь каталог</b><small>{plural(len(groups), "назва", "назви", "назв")} · фільтри й сортування</small></span>'
                   '<span class="kn-cag" aria-hidden="true">›</span></a>') if len(groups) > 5 else ""
            parts.append(f'<section class="kn-sec"><h2>Нове в кінозалі</h2>{mosaic}{row}</section>')
    parts.append(_busy_html(gid))
    if is_tv and len(groups) > 5:                      # повна сітка «Усе в кінозалі» — лише на ТВ
        cards = "".join(item_card(x, g, seen, catalog_versions=True) for x, g in groups[5:])
        parts.append(f'<section class="kn-sec"><h2>Усе в кінозалі</h2><div class="kn-grid">{cards}</div></section>')
    elif not groups:
        parts.append(W.empty("Поки порожньо. Знайди щось через «Пошук» зліва.", "🍿"))
    if lst:
        grs = K.seed_groups(lst)
        cards = "".join(seed_card(g) for g in grs[:6])
        parts.append(f'<section class="kn-sec"><h2>Роздаємо <span class="kn-q" tabindex="0" aria-label="Що таке роздача">?'
                     '<span role="tooltip">Наш роздавач сам бере популярне з Толоки й роздає. Дивитись можна одразу; '
                     'через кілька днів роздача зникне, якщо не натиснути «Забрати назавжди».</span></span>'
                     f'<a class="kn-all" href="/kino/seeds">Усі {len(grs)} ›</a></h2><div class="kn-grid">{cards}</div></section>')
    return K.kpage("Кінозал", "".join(parts), user)


def _why(open_: bool = False) -> str:
    """«Як це працює ›» — посилання на довідку про роздавач (/kino/quality#seeding); сам текст — там.
    На ТВ це звичайне посилання: ловить фокус і відкриває сторінку довідки."""
    return K.seed_why(open_)


def _seed_rank_rows(limit: int | None = None) -> str:
    """Рядки рейтингу роздач із журналу (без запитів до qBittorrent): кожен — один <a>; прибрані — з тостом."""
    log = _seedlog()
    adopted = {r["hash"]: r["id"] for r in core.db.q(
        "SELECT id, hash FROM kino_items WHERE state NOT IN ('removed','error') AND hash IS NOT NULL")}
    rows = sorted(((h, r) for h, r in log.items() if r.get("page", 1) or h in adopted or r.get("gone")),
                  key=lambda kv: -(kv[1].get("up") or 0))
    peak = max([(r.get("up") or 0) for _, r in rows] or [0]) or 1
    out = []
    for i, (h, r) in enumerate(rows[:limit] if limit else rows[:60], 1):
        out.append(_rank_row(i, h, r, adopted, peak))
    return "".join(out)


def _rank_row(i: int, h: str, r: dict, adopted: dict, peak: float) -> str:
    if h in adopted:
        href, state = f"/kino/{adopted[h]}", "✓ у кінозалі"
    elif not r.get("gone"):
        pct = int(100 * (r["pct"] if r.get("pct") is not None else 1))        # у журналі відсотків нема — вже скачана
        href, state = f"/kino/seed/{h}", ("🌱 роздаємо" if pct >= 100 else f"⬇ {pct}%")
    else:
        href, state = "", "прибрали " + time.strftime("%d.%m", time.localtime(r["gone"]))
    try:
        meta = json.loads(core.db.meta(f"autoseed_tmdb3:{r.get('tid')}") or "{}") if r.get("tid") else {}
    except ValueError:
        meta = {}
    it, _ = K.seed_item({"hash": h, "name": r.get("name") or "?", "meta": meta})
    title = esc(it["title"]) + (f' · {it["year"]}' if it.get("year") else "")
    up = r.get("up") or 0
    attrs = f'href="{esc(href)}"' if href else 'href="#gone" data-toast="Цю роздачу вже прибрали"'
    return (f'<a class="kn-hrow kn-rrow{" kn-gone" if not href else ""}" {attrs}><span class="kn-rnum">{i}</span>'
            f'{K.poster_html(it, "kn-hpo")}<span class="kn-hrt"><b>{title}</b>'
            f'<span class="kn-hrs">усього {kino.gb(up)} · розмір {kino.gb(r.get("size") or 0)}</span>{W.bar(up, peak)}</span>'
            f'<span class="kn-hra">{state}</span></a>')


# ─── Улюблене: «Мій список» (Мої · Усіх) і «Що подивитись» ──────────────────

# ТВ: вкладки «Мої | Усіх» — це і є перемикач. Сайт: вкладки «Списки» й «Що подивитись», а «Мої | Усіх» — під шапкою.
FAV_TABS = [("mine", "Мої", "/kino/fav"), ("all", "Усіх", "/kino/fav?t=all")]
FAV_TABS_WEB = [("mine", "Списки", "/kino/fav"), ("recs", "Що подивитись", "/kino/fav?t=recs")]
# Стан фільму в списку (kinorecs.decorate). Поки він не готовий, підпис залежить від стану запису в кінозалі.
LIST_STATUS = {"ready": "можна дивитись", "loading": "качається", "found": "є роздача", "none": "чекаємо роздачу",
               "": "перевіримо згодом"}
BUSY_STATUS = {"choosing": "чекає вибору серій", "processing": "готується"}


def fav_tabs(cur: str) -> str:
    tv = on_tv()
    tabs = FAV_TABS if tv else FAV_TABS_WEB
    if tabs is FAV_TABS_WEB and cur == "all":
        cur = "mine"
    # ТВ «Усіх»: картки нижче рулетки, тож початковий фокус — на вкладці (без стрибка сторінки й без випадкового «Крутити»)
    return ('<div class="kn-bar kn-favtabs"><nav class="kn-seg" aria-label="Мій список">' + "".join(
        f'<a href="{h}"{" aria-current=page" if k == cur else ""}{" data-start" if tv and k == cur == "all" else ""}>{v}</a>'
        for k, v, h in tabs) + "</nav></div>")


def _who_line(uids: list[int], me: int) -> str:
    """Хто хоче: «ти, Оля, Макс +2» (значок людей, для читача з екрана — «У списку»)."""
    names = ["ти" if u == me else W.dirs.name(u) for u in uids]
    short = ", ".join(names[:3]) + (f" +{len(names) - 3}" if len(names) > 3 else "")
    return (f'<span class="kn-wants" title="{esc(", ".join(names))}">{ico(I["people"], 15, "kn-wic")}'
            f'<span class="kn-sr">У списку: </span>{esc(short)}</span>')


def _fav_card(r: dict, n: int, who: str = "") -> str:
    """Картка фільму зі списку: постер → сторінка, де його можна дивитись чи качати, і стан."""
    if r["iid"]:
        href = f"/kino/{r['iid']}"
    elif r["busy"]:
        href = f"/kino/manage/{r['busy']}"
    elif r.get("tmdb_id") and r.get("kind") in ("movie", "series"):
        href = f"/kino/t/{r['kind']}/{r['tmdb_id']}"
    else:
        href = "/kino/find?" + urlencode({"q": r["title"]})
    it = {"id": r["iid"] or n, "title": r["title"], "year": r["year"], "poster": r["poster"]}
    sub = " · ".join(b for b in (str(r["year"] or ""), "серіал" if r.get("kind") == "series" else "") if b)
    st = r["status"]
    label = BUSY_STATUS.get(r.get("busy_state"), LIST_STATUS[st]) if st == "loading" else LIST_STATUS[st]
    return card(href, it, sub=sub, foot=f'<span class="kn-fst{" " + st if st else ""}">{label}</span>' + who)


def _list_cell(r: dict, n: int, tok: str, back: str, *, who: str = "", mine: bool = True, tv_remove: bool = False) -> str:
    """Картка з кнопкою під нею: «✕ Прибрати» (свій) або «+ мені теж» (чужий). На ТВ «Прибрати» видно лише там,
    де інакше не прибрати (tv_remove: «Усіх» і записи без сторінки з кнопкою списку), з підтвердженням."""
    hid = (f'<input type="hidden" name="csrf" value="{esc(tok)}"><input type="hidden" name="key" value="{esc(r["key"])}">'
           f'<input type="hidden" name="back" value="{back}">')
    title = esc(r["title"])
    if mine:
        no_page = bool(r["busy"]) or not (r["iid"] or r.get("tmdb_id"))   # поки качається, обидві сторінки ведуть у стан
        ask = f"«{title}» зникне з твого списку." + (" Бот про нього більше не напише." if r.get("wait") else "")
        word = "З мого списку" if tv_remove else "Прибрати"   # в «Усіх» прибирається лише своє: інші лишаються
        form = (f'<form method="post" action="/kino/later" class="kn-favx{" kn-favx-tv" if tv_remove or no_page else ""}" '
                f'data-tvconfirm="{ask}" data-tvok="Прибрати">{hid}'
                f'<input type="hidden" name="op" value="del"><button type="submit" class="kn-mini" '
                f'aria-label="Прибрати {title} з мого списку">✕ {word}</button></form>')
    else:
        form = (f'<form method="post" action="/kino/later" class="kn-metoo">{hid}<input type="hidden" name="op" value="add">'
                f'<button type="submit" class="kn-mini kn-mebtn" aria-label="+ мені теж: {title}">+ мені теж</button></form>')
    return f'<div class="kn-favc">{_fav_card(r, n, who)}{form}</div>'


@app.get("/kino/fav", response_class=HTMLResponse)
async def kino_fav(request: Request, t: str = "mine"):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    uid, gid = user["id"], W.guild_id()
    web = not on_tv()
    if t in ("wish", "others"):                        # старі посилання «Спільного» й «Списків інших» → «Усіх»
        keep = {k: v for k, v in request.query_params.items() if k in ("won", "iid")}
        return RedirectResponse("/kino/fav?" + urlencode({"t": "all", **keep}), status_code=303)
    if t == "recs" and web:                            # сайт: «Що подивитись» (= /kino/recs)
        return K.kpage("Мій список", fav_tabs(t) + await recs_body(request, user), user)
    tok = K.csrf_token(request)
    switch = ""
    if web:
        switch = ('<div class="kn-bar kn-favtabs kn-whose"><nav class="kn-seg" aria-label="Чий список">'
                  f'<a href="/kino/fav"{" aria-current=page" if t != "all" else ""}>Мої</a>'
                  f'<a href="/kino/fav?t=all"{" aria-current=page" if t == "all" else ""}>Усіх</a></nav></div>')
    if t == "all":
        try:
            won_iid = int(request.query_params.get("iid", "0")) if request.query_params.get("won") else 0
        except ValueError:
            won_iid = 0
        rows = kinorecs.all_list(core.db, gid, uid, kinofun.public_uids())
        cells = "".join(_list_cell(r, i, tok, "/kino/fav?t=all", who=_who_line(r["uids"], uid), mine=r["mine"],
                                   tv_remove=True) for i, r in enumerate(rows))
        body = (_head("Усі списки", plural(len(rows), "фільм", "фільми", "фільмів") if rows else "") + fav_tabs("all")
                + switch + K.take_flash(request)
                + '<p class="kn-hint">Що хочуть подивитись: твій список і списки тих, хто їх відкрив. '
                  'Теж хочеш — тисни «+ мені теж»: це побачать усі.</p>'
                + kinofun.roulette_html(uid, tok, won_iid)
                + (f'<div class="kn-grid">{cells}</div>' if cells else
                   '<p class="muted">Поки порожньо. Знайди фільм у «Пошуку» й натисни «У мій список» — він зʼявиться тут.</p>'
                   '<p><a class="kn-btn kn-pri" href="/kino/find">Знайти фільм</a></p>'))
        return K.kpage("Мій список", body, user)
    rows = kinorecs.later_list(core.db, gid, uid)
    cells = "".join(_list_cell(r, i, tok, "/kino/fav") for i, r in enumerate(rows))
    pub = bool(pref(uid)["pub"])
    toggle = _form("pub", "Мій список бачать усі" if pub else "Бачу лише я", "kn-btn kn-ghost", "/kino/fav",
                   bico("eye" if pub else "lock"))
    if pub:
        seen = "Інші бачать ці фільми в «Усіх»."
    elif any(r["shared"] for r in rows):
        seen = ("Зараз список бачиш лише ти, крім фільмів із «+ мені теж» і колишнього «Бажаного»: їх бачать усі. "
                "Кнопка «Бачу лише я» вгорі відкриє весь список.")
    else:
        seen = "Зараз список бачиш лише ти — кнопка «Бачу лише я» вгорі відкриє його для всіх."
    body = (_head("Мій список", plural(len(rows), "фільм", "фільми", "фільмів") if rows else "", toggle) + fav_tabs("mine")
            + switch + K.take_flash(request)
            + f'<p class="kn-hint">Коли на щось зі списку зʼявиться роздача з українською, бот напише в Discord. {seen}</p>'
            + (f'<div class="kn-grid">{cells}</div>' if cells else
               '<p class="muted">Поки порожньо. Знайди фільм у «Пошуку» й натисни «У мій список». У фільмів із кінозалу '
               'ця кнопка в меню ⋯.</p><p><a class="kn-btn kn-pri" href="/kino/find">Знайти фільм</a></p>'))
    return K.kpage("Мій список", body, user)


# ─── Рейтинг роздач ─────────────────────────────────────────────────────────

PERIODS = [("week", "Тиждень", 7), ("month", "Місяць", 30), ("all", "Весь час", 0)]
_RSHOW = 0.05 * 2**30          # менше за це (покаже «0,0 ГБ») — окремим рядком не малюємо


def _rgb(n: float) -> str:
    """Обсяг для «Рейтингу роздач»: нерозривний пробіл, від 100 ГБ без десяткових, від 1000 ГБ — у ТБ."""
    x = n / 2**30
    if x >= 999.5:
        return f"{x / 1024:.1f}".replace(".", ",") + "\u00a0ТБ"
    return (f"{x:.0f}" if x >= 99.95 else f"{x:.1f}".replace(".", ",")) + "\u00a0ГБ"


def _rform(n: int, one: str, few: str, many: str) -> str:
    """Лише слово у правильній формі (число виділяється окремо)."""
    return plural(n, one, few, many).split(" ", 1)[1]


def _rcompare(ul: float, dl: float) -> tuple[str, bool]:
    """Рядок «У N раза більше, ніж скачали» і чи підсвічувати його."""
    if dl <= 2**20:
        return "", False
    x = ul / dl
    if x < 0.95:
        return "Поки віддали менше, ніж скачали", False
    if x < 1.05:
        return "Віддали приблизно стільки ж, скільки скачали", False
    v = round(x, 1) if x < 9.95 else float(round(x))
    if v.is_integer():
        word = plural(int(v), "раз", "рази", "разів")
    else:
        word = f"{v:.1f}".replace(".", ",") + " раза"
    return f"У {word} більше, ніж скачали", True


_TL_OK: dict = {}                               # остання вдала відповідь Толоки — щоб блок не зникав, коли вона гальмує


def _rtoloka(tl: dict) -> str:
    """Рейтинг і статистика акаунта так, як їх рахує сама Толока (завжди за весь час, хоч би яка вкладка)."""
    stale = False
    if "up" in tl:
        _TL_OK.update(tl=tl, ts=time.time())
    elif _TL_OK:
        tl, stale = _TL_OK["tl"], True
    else:
        return ('<div class="kn-rtol"><p class="kn-rtn-note">Цифри з Толоки зараз не завантажились. '
                'Онови сторінку за кілька хвилин.</p></div>')
    ratio = (tl.get("ratio") or "").split("(")[0].strip().replace(".", ",")
    when = "за весь час"
    if stale:
        t = time.localtime(_TL_OK["ts"])
        when += f', станом\u00a0на\u00a0{time.strftime("%d.%m", t)},\u00a0{time.strftime("%H:%M", t)}'    # дата — одним шматком

    def size(key: str) -> str:
        return esc(K.ua_size(tl.get(key) or "—")).replace(" ", "\u00a0")          # «ГБ» не відривається від числа

    def today(key: str) -> str:                              # у старих цифрах «сьогодні» — вже не сьогодні
        return "" if stale else f'<dd class="kn-rtd">сьогодні {size(key)}</dd>'

    return (f'<div class="kn-rtol"><p class="kn-rtl">Рейтинг на Толоці <b>{esc(ratio)}</b> <small>{when}</small></p>'
            f'<dl class="kn-rtn"><div><dt>Віддали</dt><dd>{size("up")}</dd>{today("up_today")}</div>'
            f'<div><dt>Бонус</dt><dd>{size("bonus")}</dd><dd class="kn-rtd">за те, що роздаємо</dd></div>'
            f'<div><dt>Скачали</dt><dd>{size("down")}</dd>{today("down_today")}</div></dl>'
            '<p class="kn-rtn-note kn-rtn-ex">'
            + ("Толока зараз не відповідає, тому показую старі цифри. " if stale else "")
            + 'Вгорі рахує наш сервер, тут — сама Толока, тому цифри різні. Рейтинг понад 1 — добре.</p></div>')


def _rcopies(n_: float) -> str:
    if n_ < 0.95:
        return "менше однієї копії"
    n = max(1, round(n_))
    return f"≈\u00a0{n}\u00a0{_rform(n, 'копія', 'копії', 'копій')}"


_RE_RSEASON = (r"(?<!\d)(\d{1,2})(?:\s*[-–]\s*(\d{1,2}))?[\s-]*сезон",
               r"(?:сезон\w*|seasons?)[\s:№._]*(\d{1,2})(?!\d)(?:\s*[-–]\s*(\d{1,2})(?!\d))?",
               r"(?<![A-Za-z0-9])S(\d{1,2})(?:E\d+|\s*[-–]\s*S?(\d{1,2})(?!\d))?(?!\d)")


def _rseason(name: str) -> str:
    """Сезон з назви релізу чи запису: «2», «1-3»; не видно — порожньо."""
    for rx in _RE_RSEASON:
        m = re.search(rx, name or "", re.I)
        if m:
            return "-".join(str(int(g)) for g in m.groups() if g)
    s_ = kino.episode_of(name or "")[0]
    return str(s_) if s_ else ""


def _rseasons(season: str) -> set[int]:
    """«2» → {2}, «1-3» → {1,2,3}; без позначки сезону серіал вважаємо першим."""
    a, _, b = (season or "1").partition("-")
    return set(range(int(a), int(b or a) + 1)) or {int(a)}


def _rmeta(prefix: str) -> dict:
    out = {}
    for r in core.db.q("SELECT key, value FROM meta WHERE key LIKE ?", (prefix + "%",)):
        try:
            out[r["key"][len(prefix):]] = json.loads(r["value"])
        except ValueError:
            pass
    return out


def _rwatched(pos, seen: str = "") -> bool:
    """Справді дивився, а не відкрив на кілька секунд: від 5 хвилин."""
    try:
        chunks = bin(int(seen or "0", 16)).count("1")          # біт — 10 переглянутих секунд
    except ValueError:
        chunks = 0
    return (pos or 0) >= 300 or chunks >= 30


def rating_films(log: dict) -> list[dict]:
    """Релізи з журналу роздач → фільми (серіал — окремо кожен сезон): де він у кінозалі й хто його дивився."""
    metas = _rmeta("autoseed_tmdb3:")
    films: dict[tuple, dict] = {}
    for h, r in log.items():
        x = {"hash": h, "name": r.get("name") or "?", "meta": metas.get(str(r.get("tid"))) or {} if r.get("tid") else {}}
        it, _ = K.seed_item(x)
        # TMDB буває вважає серіал фільмом — тоді віримо позначці сезону в назві релізу
        named = _rseason(x["name"])
        key_season = (named or "1") if it["kind"] == "series" else named
        f = films.setdefault((K.seed_key(x), key_season),
                             {"rels": {}, "season": "", "key": key_season, "tmdb": None, "best": -1})
        f["season"] = f["season"] or named
        f["rels"][h] = r
        if it["tmdb_id"]:
            f["tmdb"] = (it["kind"], it["tmdb_id"])
        score = (r.get("up") or 0) + (2**60 if x["meta"] else 0)      # постер і назва — з релізу, де є опис
        if score > f["best"]:
            f["best"], f["it"] = score, it

    items = core.db.q("SELECT id, hash, tmdb_id, kind, title, release, state, ts FROM kino_items")
    for f in films.values():
        f["items"] = [i for i in items if i["hash"] in f["rels"]
                      or f["tmdb"] and i["tmdb_id"] == f["tmdb"][1] and (i["kind"] or "movie") == f["tmdb"][0]
                      and (f["tmdb"][0] != "series"
                           or _rseasons(_rseason(i["release"] or i["title"])) & _rseasons(f["key"]))]
        have = [i for i in f["items"] if i["state"] not in ("removed", "error")]
        f["iid"] = max(have, key=lambda i: (i["state"] == "ready", i["id"]))["id"] if have else None
        f["ready"] = any(i["state"] == "ready" for i in have)
        # «Забрали в кінозал» — лише з роздач сервера, не те, що люди додали самі
        f["taken_ts"] = max((i["ts"] or 0 for i in have if i["hash"] in f["rels"] and _rauto(f["rels"][i["hash"]])), default=None)

    watched: dict[int, set] = {}
    ids = [i["id"] for f in films.values() for i in f["items"]]
    if ids:
        for w in core.db.q("SELECT uid, item_id, pos, seen FROM kino_watch WHERE item_id IN (%s)" % ",".join("?" * len(ids)),
                           tuple(ids)):
            if _rwatched(w["pos"], w["seen"]):
                watched.setdefault(w["item_id"], set()).add(int(w["uid"]))
    seedw = _rmeta("seedwatch:")
    for f in films.values():
        who = set().union(*(watched.get(i["id"], set()) for i in f["items"]))
        for h in f["rels"]:
            # seedwatch пам'ятає лише останню серію: пішов далі першого файлу — отже, дивився
            who |= {int(u) for u, w in (seedw.get(h) or {}).items()
                    if w.get("long") or _rwatched(max(w.get("max") or 0, w.get("pos") or 0))
                    or f["key"] and (w.get("n") or 0) > 0}
        f["watchers"] = len(who)
    return list(films.values())


def _rauto(r: dict) -> bool:
    """Роздачу брав сам сервер (а не лише хтось додав у кінозал) — дивись kino_engine.seed_row."""
    return bool(r.get("auto") or not r.get("own"))


def _rtitle(f: dict) -> str:
    s_ = f["season"]
    return f["it"]["title"] + (f" · {'сезони' if '-' in s_ else 'сезон'} {s_}" if s_ else "")


def _rhref(f: dict) -> str:
    """Куди веде фільм: у кінозал → на живу роздачу → на сторінку TMDB чи в пошук (там його можна скачати знову)."""
    if f["iid"]:
        return f"/kino/{f['iid']}"
    live = [{"hash": h, "name": r.get("name") or "?", "size": r.get("size") or 0,
             "progress": r["pct"] if r.get("pct") is not None else 1}
            for h, r in f["rels"].items() if not r.get("gone") and r.get("page", 1)]   # сторінка є лише в автороздач
    if live:
        return f"/kino/seed/{K.seed_main(live)['hash']}"
    if f["tmdb"]:
        return f"/kino/t/{f['tmdb'][0]}/{f['tmdb'][1]}"
    return "/kino/find?" + urlencode({"q": f["it"]["title"]})


def _ritem(i: int, f: dict, peak: float, total: bool, tv: bool) -> str:
    """Місця 1–3 — картка з постером, далі — рядок. Уся картка/рядок — одне посилання."""
    rels = list(f["rels"].values())
    gone = not f["iid"] and all(r.get("gone") for r in rels)
    state = ""
    pcts = [r["pct"] if r.get("pct") is not None else 1 for r in rels if not r.get("gone")]
    if f["iid"] and f.get("ready", True):
        state = '<span class="kn-have">у кінозалі</span>'
    elif gone:
        state = f"<span>прибрали {time.strftime('%d.%m', time.localtime(max(r['gone'] for r in rels)))}</span>"
    elif pcts and max(pcts) < 1:
        state = f"<span>ще качаємо, {int(100 * max(pcts))}%</span>"
    elif f["iid"]:
        state = "<span>ще готується</span>"                # скачано, але в кінозалі ще обробляється
    it, up, title = f["it"], f["up"], _rtitle(f)
    copies = _rcopies(f["copies"]) if f["copies"] is not None else ""
    n = f["watchers"]
    seen = (f'<span class="kn-rw">дивились: {plural(n, "людина", "людини", "людей").replace(" ", chr(160))}</span>' if n else "")
    sub = ('<span class="kn-rsu">' + (f"<span>{copies}</span>" if copies else "")
           + (f"<span>усього {_rgb(f['total'])}</span>" if total else "") + state + seen + "</span>")
    attrs = f' href="{esc(_rhref(f))}"' + (" data-start" if tv and i == 1 else "")
    cls = " kn-gone" if gone else ""
    poster = K.poster_html(it)
    if i <= 3:
        return (f'<a class="kn-rc{cls}"{attrs}><span class="kn-rcp">{poster}<span class="kn-rcn">{i}</span></span>'
                f'<span class="kn-rct"><b>{_rgb(up)}</b><span class="kn-rcti">{esc(title)}</span>{sub}</span></a>')
    year = f' <i>{it["year"]}</i>' if it.get("year") else ""
    return (f'<a class="kn-rr{cls}"{attrs}><span class="kn-rrn">{i}</span>{poster}'
            f'<span class="kn-rrb"><span class="kn-rrt"><span>{esc(title)}{year}</span><b>{_rgb(up)}</b></span>'
            f'{W.bar(up, peak)}{sub}</span></a>')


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
    st, ts, tl, qb_ok = {}, [], {}, False
    async with httpx.AsyncClient() as c:
        try:
            st = (await asyncio.wait_for(q.call("GET", "/sync/maindata"), 8)).json().get("server_state", {})
            ts = await asyncio.wait_for(q.all(), 8)
            qb_ok = True
        except (kino.KinoError, httpx.HTTPError, ValueError, asyncio.TimeoutError) as e:
            core.log.warning("kino rating: qBittorrent не відповів: %r", e)
        try:
            tl = await asyncio.wait_for(kino.worker("GET", "/toloka_me", c), 15)   # вхід поновлюється — це ~10 с
        except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError) as e:
            tl = {"error": str(e) or "timeout"}
    mine = kino_engine.rated(core.db, ts)        # роздачі сервера й усе, що додали в кінозал
    today = time.strftime("%Y-%m-%d")
    snaps = _snaps()
    if st and qb_ok and today not in snaps:       # перший раз за день — одразу знімок, не чекаючи роздавача
        kino_engine.snap_uploads(core.db, ts, st)
        snaps = _snaps()
    log = _seedlog()
    for t in mine:                               # живі цифри — свіжіші за журнал
        log[t["hash"]] = {**kino_engine.seed_row(t, dict(log.get(t["hash"]) or {})), "pct": t.get("progress") or 0}
    start_ts = time.time() - days * 86400 if days else 0
    base, since = None, ""
    if days and snaps:
        want = time.strftime("%Y-%m-%d", time.localtime(start_ts))
        older = [d for d in snaps if d <= want]
        key = older[-1] if older else min(snaps)
        base = snaps[key]
        if not older:
            since = key
    # qBittorrent мовчить — «зараз» = останній записаний знімок
    last = snaps[max(snaps)] if snaps else None
    now = ({"ul": st.get("alltime_ul") or 0, "dl": st.get("alltime_dl") or 0} if st else
           {"ul": last.get("ul") or 0, "dl": last.get("dl") or 0} if last else None)
    rows = []                                    # (віддано за період, hash, запис)
    for h, r in log.items():
        if days and r.get("gone") and (r["gone"] < start_ts
                                       or since and time.strftime("%Y-%m-%d", time.localtime(r["gone"])) < since):
            continue                             # прибрана ще до періоду (або до початку історії)
        up = r.get("up") or 0
        if base:
            was = base.get("t") or {}
            if h in was:
                up -= was[h]
            elif (r.get("added") or 0) < start_ts:    # додане людьми, якого тоді ще не рахували: відлік з першого разу
                up -= r.get("up0") or 0
            else:                                     # додали (знову) в цьому періоді — попередні лічильники не за нього
                up -= r.get("carry") or 0
        rows.append((max(0, up), h, r))
    fallback = False
    # історії нема зовсім (перший знімок — сьогоднішній) або за період нема чого показати
    if days and (not base or since == today or not any(u >= _RSHOW for u, *_ in rows)):
        everything = [(r.get("up") or 0, h, r) for h, r in log.items()]
        if any(u >= _RSHOW for u, *_ in everything) or (now and now["ul"] >= _RSHOW):
            fallback, rows, days, base, since = True, everything, 0, None, ""
    period = "all" if fallback else p
    words = {"week": "за тиждень", "month": "за місяць", "all": "за весь час"}[period]
    ul = max(0, now["ul"] - (base["ul"] if base else 0)) if now else 0
    dl = max(0, now["dl"] - (base["dl"] if base else 0)) if now else 0

    films = rating_films(log)
    period_up = {h: u for u, h, _r in rows}                    # віддано за період кожним релізом, що в нього потрапив
    # додане людьми, яке почали рахувати вже посеред періоду: що віддано раніше, за які дні — невідомо
    known = (base or {}).get("t") or {}
    late = {h: r["t0"] for h, r in log.items() if days and r.get("own") and h not in known
            and (r.get("t0") or 0) > start_ts and (r.get("added") or 0) < start_ts}
    listed, idle, taken = [], 0, 0
    for f in films:
        if f["taken_ts"] is not None and (not days or f["taken_ts"] >= time.time() - days * 86400):
            taken += 1
        inp = [h for h in f["rels"] if h in period_up]
        if not inp:
            continue
        f["up"] = sum(period_up[h] for h in inp)
        if f["up"] < _RSHOW:
            idle += len([h for h in inp if h not in late])     # ще не пораховане — не «майже не качали»
            continue
        f["total"] = sum(r.get("up") or 0 for r in f["rels"].values())
        sized = [h for h in inp if f["rels"][h].get("size")]
        f["copies"] = sum(period_up[h] / f["rels"][h]["size"] for h in sized) if sized else None
        listed.append(f)
    shown = sorted(listed, key=lambda f: -f["up"])[:60]

    tv = on_tv()
    seg = ('<nav class="kn-seg" aria-label="За який час">' + "".join(
        f'<a href="/kino/rating?p={k}"{" aria-current=true" if k == p else ""}>{v}</a>' for k, v, _ in PERIODS) + "</nav>")

    notes = []
    if not st:
        notes.append("Сервер роздач зараз не відповідає. Показую те, що записали раніше.")
    if fallback:
        notes.append("За цей час даних ще нема, тому показую за весь час.")
    elif since and rows:
        notes.append(f"Рахуємо лише з {since[8:10]}.{since[5:7]}, тож цифри поки неповні.")
    if late:
        notes.append(f"Додане в кінозал рахуємо з {time.strftime('%d.%m', time.localtime(min(late.values())))}, "
                     f"тож {words} ці цифри поки неповні.")
    note = "".join(f'<p class="kn-hint kn-rnote">{t}</p>' for t in notes)

    tol = _rtoloka(tl)
    summary = ""
    if shown or ul >= _RSHOW or mine:
        big = cmp_ = ""
        if now:
            line, more = _rcompare(ul, dl)
            top = max(ul, dl) or 1
            big = (f'<div class="kn-rs1"><small>Віддали іншим {words}</small><strong class="kn-rbig">{_rgb(ul)}</strong>'
                   + (f'<p class="kn-rok{" on" if more else ""}">{line}</p>' if line else "") + "</div>")
            cmp_ = (f'<dl class="kn-rcmp"><div class="kn-rup"><dt>Віддали</dt>{W.bar(ul, top)}<dd>{_rgb(ul)}</dd></div>'
                    f'<div><dt>Скачали</dt>{W.bar(dl, top)}<dd>{_rgb(dl)}</dd></div></dl>')
        why = ('<p class="kn-rwhy">Ми качаємо фільми з Толоки, а вона пускає лише тих, хто роздає сам. '
               'Тому сервер роздає за всіх нас: тобі нічого робити не треба.' + ("" if tv else f" {K.SEED_HOW}") + "</p>")
        facts = ""
        if not tv:
            if mine:
                hashes = {t["hash"] for t in mine}
                n = sum(1 for f in films if hashes & f["rels"].keys())      # два релізи одного фільму — один фільм
                facts += (f'<span>Зараз роздаємо <b>{n}</b> {_rform(n, "фільм або серіал", "фільми й серіали", "фільмів і серіалів")},</span> '
                          f'<span>разом <b>{_rgb(sum(t.get("size") or 0 for t in mine))}</b></span>')
            if taken:
                facts += f'<span class="kn-rfl">З «Роздаємо» забрали в кінозал {words}: <b>{taken}</b></span>'
            facts = f'<p class="kn-rfx">{facts}</p>' if facts else ""
        summary = f'<section class="kn-rs">{big}<div class="kn-rs2">{cmp_}{tol}{why}{facts}</div></section>'
    elif _TL_OK:
        summary = f'<section class="kn-rs">{tol}</section>'

    if shown:
        peak = shown[0]["up"]
        items = [_ritem(i, f, peak, bool(days), tv) for i, f in enumerate(shown, 1)]
        ranking = (f'<h2>Що віддали найбільше</h2><p class="kn-hint">{words.capitalize()}. Копія — це фільм або сезон цілком.</p>'
                   f'<div class="kn-r3">{"".join(items[:3])}</div>{"".join(items[3:])}')
    else:
        ranking = ('<p class="muted">Поки нема що показати: з роздач ще майже нічого не качали.</p>' if rows else
                   '<p class="muted">Поки порожньо: роздач ще не було.</p>')
        idle = 0
    end = ""
    if idle:
        when_ = {"week": " за тиждень", "month": " за місяць", "all": ""}[period]
        end = f'Ще {idle} {_rform(idle, "роздачу", "роздачі", "роздач")}{when_} майже не качали.'
    end = f'<p class="kn-rend">{end.strip()}</p>' if end else ""

    # зупинені роздачі видно одразу, а не лише в згорнутих «Технічних деталях»
    state = K.seeds_state()
    paused = "" if state == "on" else (f'<p class="kn-rstate"><span class="kn-st warn">{esc(K.SEED_STATE_TXT[state])}</span>'
                                       f'<span class="kn-hint">{esc(K.SEED_STATE_WHY[state])}</span></p>')
    s_ = st if st else None
    tech = await K.tech_details(request, user, s_, ts if qb_ok else [], tl,
                                how=tv or "kn-rwhy" not in summary)   # на сайті «Як це працює» вже є вгорі
    body = (_head("Статистика роздач", "", seg if tv else "")
            + '<div class="kn-rpage">' + K.take_flash(request) + paused + K.seed_low_warning(s_, tl)
            + ("" if tv else f'<div class="kn-bar kn-rper">{seg}</div>') + note
            + f'<div class="kn-r2{"" if summary else " kn-rsolo"}">{summary}<section class="kn-rl2">{ranking}{end}</section></div>'
            + tech + '</div>')
    return K.kpage("Статистика роздач", body, user)


# ─── Каталог: усі фільми й серіали ──────────────────────────────────────────

SORTS_SER = [("new", "Нові"), ("az", "За назвою"), ("pop", "Найбільше дивились")]
KINDS = [("all", "Усе"), ("movie", "Фільми"), ("series", "Серіали"), ("anime", "Аніме")]


def _num(x) -> str:
    return str(x).replace(".", ",")


def _stub() -> str:
    """Лаймовий «квиток»: фільм уже в кінозалі — можна дивитись зараз."""
    return '<span class="kn-stub">У кінозалі</span>'


def poster_card(href: str, it: dict, *, year=None, series: bool = False, rating=None, state: str = "", have: bool = False,
                name: str = "", imdb: bool = False) -> str:
    """Картка «постер + назва + тихий підпис» для добірок і «Схоже»: рейтинг у підписі, а не плашкою на постері;
    «У кінозалі» — квитком на постері; «Готується» й подібне — тихим словом у підписі."""
    bits = [esc(str(year))] if year else []
    if series:
        bits.append("серіал")
    if rating:
        src = "IMDb" if imdb else "TMDB"
        bits.append(f'<span class="kn-star" role="img" aria-label="Оцінка {src} {_num(rating)}">{src}\u00a0{_num(rating)}</span>')
    if state:
        bits.append(f'<span class="kn-wait">{esc(state)}</span>')
    label = name or (it["title"] + (f" ({it['year']})" if it.get("year") else ""))
    return (f'<a class="kn-card" href="{esc(href)}" data-name="{esc(label.lower())}"><span class="kn-pw">{K.poster_html(it)}'
            f'{_stub() if have else ""}</span><span class="kn-cn">{esc(it["title"])}</span>'
            f'<span class="kn-cs">{" · ".join(bits)}</span></a>')


def _discover_card(item: dict) -> str:
    """Картка добірки відкриває наявний фільм або сторінку додавання."""
    iid, state = item.get("iid"), item.get("state")
    note, have = "", False
    if iid and state == "ready":
        href, have = f"/kino/{int(iid)}", True
    elif iid and state == "choosing":
        href, note = f"/kino/manage/{int(iid)}", "Обрати роздачу"
    elif iid and state == "meta":
        href, note = f"/kino/manage/{int(iid)}", "Шукаємо роздачі"
    elif iid and state in ("downloading", "processing", "pending", "queued"):
        href, note = f"/kino/manage/{int(iid)}", "Готується" if state == "processing" else "Качається"
    elif iid and state == "error":
        href, note = f"/kino/manage/{int(iid)}", "Не вдалося скачати"
    else:
        href = f"/kino/t/{item['kind']}/{int(item['id'])}"      # ще нема в кінозалі — підпису «Додати» не треба, це видно з сторінки
    it = {"id": item["id"], "title": item["title"], "year": item.get("year"), "poster": item.get("poster")}
    return poster_card(href, it, year=item.get("year"), series=item["kind"] == "series", rating=item.get("rating"),
                       state=note, have=have, imdb=bool(item.get("imdb")))


# Розділювачі між блоками рядків: підпис з'являється перед першим рядком групи
DISCOVER_GROUPS = {"action": "За жанрами", "series": "Ще варто глянути"}


async def _discover_rows(guild_id: int) -> str:
    rows = await kino_discover.collections(guild_id)
    # один пошук оцінок IMDb на всю сторінку
    rated = iter(kino_imdb.apply([x for row in rows for x in row.get("items") or []]))
    rows = [{**row, "items": [next(rated) for _ in row["items"]]} if row.get("items") else row for row in rows]
    sections = []
    for row in rows:
        items = row.get("items")
        if items is None:
            content = '<p class="muted" role="status">Не вдалося завантажити цю добірку. Онови сторінку за хвилину — решта рядків працює.</p>'
        elif not items:
            continue
        else:
            content = ('<div class="kn-row kn-rowx kn-discover-row">' + "".join(_discover_card(item) for item in items) + '</div>')
        if row.get("key") in DISCOVER_GROUPS:
            sections.append(f'<div class="kn-grp">{esc(DISCOVER_GROUPS[row["key"]])}</div>')
        more = ""
        link = None
        if row.get("key") == "anime":
            link = ("/kino/genre/16?kind=anime", "Усе аніме")
        elif row.get("genre") in kino_discover.GENRE_BY_ID:
            link = (f'/kino/genre/{int(row["genre"])}', f'Усі в жанрі: {row["title"]}')
        if link:
            more = f'<a class="kn-all" href="{link[0]}" aria-label="{esc(link[1])}">Усі <span aria-hidden="true">›</span></a>'
        sections.append(f'<section class="kn-sec kn-s2"><h2>{esc(row["title"])}{more}</h2>{content}</section>')
    return "".join(sections)


def _genre_menu(cur: int | None = None, kind: str = "movie") -> str:
    """«Жанри · Бета»: без JS — звичайний список посилань, з JS (клас kn-js) — випадний список під кнопкою."""
    q = f"?kind={kind}" if kind in ("tv", "anime") else ""
    anime = kind == "anime" and cur == 16          # «Аніме» — не жанр TMDB, а мультфільми з режимом «аніме»
    cur = None if anime else cur
    links = (f'<li><a href="/kino/genre/16?kind=anime"{" aria-current=page" if anime else ""}>Аніме</a></li>') + "".join(
        f'<li><a href="/kino/genre/{g[0]}{q if (kind != "tv" or kino_discover.has_tv(g[0])) and (kind, g[0]) != ("anime", 16) else ""}"'
        f'{" aria-current=page" if g[0] == cur else ""}>{esc(g[1])}</a></li>' for g in kino_discover.GENRES)
    return ('<div class="kn-gm" data-genres>'
            '<span class="kn-gt" role="heading" aria-level="2">Жанри <span class="kn-beta" role="img" aria-label="бета-версія">Бета</span></span>'
            '<button class="kn-gb" type="button" aria-expanded="false" aria-controls="kn-gl">Жанри '
            '<span class="kn-beta" role="img" aria-label="бета-версія">Бета</span><svg class="kn-gc" width="14" height="14" viewBox="0 0 24 24" fill="none" '
            'stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '<path d="M6 9l6 6 6-6"/></svg></button>'
            f'<ul class="kn-gl" id="kn-gl" aria-label="Усі жанри">{links}</ul></div>')


@app.get("/kino/discover", response_class=HTMLResponse)
async def kino_discover_page(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    body = _head("Добірки", "що зараз популярне · оновлюємо двічі на день", SEARCH_BOX)
    body += '<div class="kn-bar kn-gbar">' + _genre_menu() + '</div>'
    body += '<div class="kn-u kn-rows24">' + await _discover_rows(W.guild_id()) + '</div>'
    return K.kpage("Добірки", body, user)


def _genre_pills(gid: int, kind: str, sort: str, key: str, opts, label: str) -> str:
    out = []
    for k, v in opts:
        k_kind, k_sort = (k, sort) if key == "kind" else (kind, k)
        if key == "kind" and k == "tv" and not kino_discover.has_tv(gid):
            out.append(f'<span role="link" aria-disabled="true" aria-label="Серіали — для цього жанру недоступні" '
                       f'aria-describedby="kn-gn" title="У серіалів такого жанру нема">{esc(v)}</span>')
            continue
        qs = urlencode({"kind": k_kind, "sort": k_sort})
        cur = " aria-current=true" if k == (kind if key == "kind" else sort) else ""
        out.append(f'<a href="/kino/genre/{gid}?{qs}"{cur}>{esc(v)}</a>')
    return f'<nav class="kn-seg" aria-label="{label}">' + "".join(out) + "</nav>"


def _genre_href(gid: int, kind: str, sort: str, page: int = 1) -> str:
    q = {"kind": kind, "sort": sort}
    if page > 1:
        q["page"] = page
    return f"/kino/genre/{gid}?{urlencode(q)}"


def _genre_pager(gid: int, kind: str, sort: str, page: int, pages: int | None, more: bool, first: bool = False) -> str:
    """Перемикання сторінок жанру: «Попередня» · «Сторінка N з M» · «Наступна». first — додатково «На першу сторінку»."""
    if page == 1 and not more:
        return ""
    parts = []
    if page > 1:
        parts.append(f'<a class="kn-btn kn-ghost" href="{esc(_genre_href(gid, kind, sort, page - 1))}" rel="prev" '
                     'aria-label="Попередня сторінка"><span aria-hidden="true">‹</span> Попередня</a>')
    if pages:
        parts.append(f'<span class="kn-gpn" aria-current="page">Сторінка {page} з {max(pages, page)}</span>')
    if more:
        parts.append(f'<a class="kn-btn kn-pri" href="{esc(_genre_href(gid, kind, sort, page + 1))}" rel="next" '
                     'aria-label="Наступна сторінка">Наступна <span aria-hidden="true">›</span></a>')
    if first and page > 1:
        parts.append(f'<a class="kn-btn kn-ghost" href="{esc(_genre_href(gid, kind, sort, 1))}">На першу сторінку</a>')
    return f'<nav class="kn-gpg" aria-label="Перемикання сторінок">{"".join(parts)}</nav>' if parts else ""


@app.get("/kino/genre/{gid}", response_class=HTMLResponse)
async def kino_genre_page(request: Request, gid: int, kind: str = "movie", sort: str = "popular", page: str = "1"):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    args = kino_discover.parse_genre_args(gid, kind, sort, page)
    if args is None:
        return K.kpage("Жанр не знайдено", _head("Жанр не знайдено") +
                       '<p class="kn-u muted">Такого жанру нема. Обери жанр у <a href="/kino/discover">добірках</a>.</p>', user, status=404)
    gid, kind, sort, page = args
    if kind != (request.query_params.get("kind") or "movie"):          # серіалів такого жанру нема — показуємо фільми
        return RedirectResponse(_genre_href(gid, kind, sort, page), status_code=303)
    anime_all = kind == "anime" and gid == 16          # «Усі» з рядка «Аніме»: це все аніме, а не «Мультфільми»
    name = "Аніме" if anime_all else kino_discover.genre_label(gid)
    sort_name = dict(kino_discover.SORTS)[sort].lower()
    if sort == "top":                                  # порядок задає TMDB, а на картках — IMDb
        sort_name += " за оцінками TMDB"
    tv_id = kino_discover.GENRE_BY_ID[gid][3]
    if kind == "tv":
        kind_name = "серіали: " + kino_discover.TV_MERGED[tv_id] if tv_id in kino_discover.TV_MERGED else "серіали"
    elif kind == "anime":
        kind_name = "аніме: фільми й серіали" if kino_discover.has_tv(gid) else "аніме: фільми"
    else:
        kind_name = "фільми"
    body = _head(name, f"жанр у TMDB · {esc(kind_name)} · {esc(sort_name)} · оновлюємо двічі на день", SEARCH_BOX)
    body += '<div class="kn-bar kn-gbar">' + _genre_menu(gid, kind) + '<span class="kn-grow"></span>'
    body += _genre_pills(gid, kind, sort, "kind", kino_discover.KINDS, "Що показувати")
    body += _genre_pills(gid, kind, sort, "sort", kino_discover.SORTS, "Сортування") + "</div>"
    if not kino_discover.has_tv(gid):
        body += ('<p class="kn-gnote muted" id="kn-gn">Серіалів у цьому жанрі нема — '
                 + ("в аніме лише фільми" if kind == "anime" else "показуємо фільми") + '</p>')
    data = await kino_discover.genre_page(W.guild_id(), gid, kind, sort, page)
    items = data["items"]
    body += '<div class="kn-u">'
    if items is None:
        if data.get("nokey"):
            body += '<p class="muted kn-u" role="status">Добірки зараз недоступні — напиши адміну</p>'
        else:
            body += (f'<p class="muted kn-u" role="status">Не вдалося завантажити «{esc(name)}». Онови сторінку за хвилину.</p>'
                     + _genre_pager(gid, kind, sort, page, None, False, True))
    elif not items:
        if page > 1:
            body += ('<p class="muted kn-u" role="status">У цьому жанрі нічого не знайшлося. '
                     'Спробуй інше сортування або перейди на першу сторінку.</p>'
                     + _genre_pager(gid, kind, sort, page, None, False, True))
        else:
            body += '<p class="muted kn-u" role="status">У цьому жанрі нічого не знайшлося. Спробуй інше сортування.</p>'
    else:
        body += ('<section class="kn-sec kn-s2"><div class="kn-grid kn-gg">'
                 + "".join(_discover_card(it) for it in kino_imdb.apply(items)) + '</div></section>')
        body += _genre_pager(gid, kind, sort, page, data.get("pages") or 1, data["more"])
    body += "</div>"
    return K.kpage(name + ("" if anime_all else {"tv": " — серіали", "anime": " — аніме"}.get(kind, "")), body, user)


def _tmdb_pairs(groups) -> set:
    return {(x["kind"] or "movie", x["tmdb_id"]) for _, grp in groups for x in grp if x["tmdb_id"]}


async def _anime_groups(groups, wait: float = kinotmdb.ANIME_WAIT) -> tuple[list, bool]:
    """Картки кінозалу, що є аніме (достатньо одного запису в групі), і чи ще триває перевірка."""
    yes, pending = await kinotmdb.anime_ids(_tmdb_pairs(groups), wait)
    return [(it, grp) for it, grp in groups if any((x["kind"] or "movie", x["tmdb_id"]) in yes for x in grp)], pending


def _pills(base: str, cur: str, opts: list, key: str, keep: str = "", label: str = "") -> str:
    return f'<nav class="kn-seg" aria-label="{label or ("Сортування" if key == "s" else "Що показувати")}">' + "".join(
        f'<a href="{base}?{key}={k}{keep}"{" aria-current=true" if k == cur else ""}>{v}</a>' for k, v in opts) + "</nav>"


def _sort_pills(base: str, cur: str, opts: list) -> str:
    return _pills(base, cur, opts, "s")


@app.get("/kino/catalog", response_class=HTMLResponse)
async def kino_catalog_all(request: Request, s: str = "new", t: str = "all", g: str = ""):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    s = s if s in dict(SORTS_SER) else "new"
    t = t if t in dict(KINDS) else "all"
    groups = _catalog_groups(W.guild_id(), None if t in ("all", "anime") else t, loading=True)
    anime_pending = False
    if t == "anime":                                   # аніме — і фільми, і серіали
        groups, anime_pending = await _anime_groups(groups)
    else:
        await _anime_groups(groups, wait=0)            # заздалегідь наповнюємо кеш «чи аніме», сторінку не чекаємо
    kino_posters.kick(K.spawn, core.db)                # записам без постера дошукуємо картинку у фоні
    # Жанри — лише з того, що вже лежить у meta запису (kino_items.meta.genres); у TMDB заради цього не ходимо
    genres = sorted({x for it, _ in groups for x in (K.meta_of(it).get("genres") or []) if isinstance(x, str)})
    g = g if g in genres else ""
    if g:
        groups = [gr for gr in groups if g in (K.meta_of(gr[0]).get("genres") or [])]
    seen = _seen_counts()
    if s == "az":
        groups.sort(key=lambda g_: (g_[0]["title"] or "").lower())
    elif s == "pop":
        groups.sort(key=lambda g_: -len(set().union(*(seen.get(x["id"], set()) for x in g_[1]))))
    n_mov = len(_catalog_groups(W.guild_id(), "movie"))
    n_ser = len(_catalog_groups(W.guild_id(), "series"))
    sub = f'{plural(n_mov, "фільм", "фільми", "фільмів")} · {plural(n_ser, "серіал", "серіали", "серіалів")}'
    parts = [_head("Каталог", sub, SEARCH_BOX)]
    if not K.fast_path(request):
        parts.append(K.tailnet_note())
    if on_tv():                                        # «Продовжити» — лише на Афіші: тут постери одразу на першому екрані
        parts.append(K.take_flash(request))
    cards = "".join(item_card(x, gr, seen, catalog_versions=True) for x, gr in groups)
    keep_g = f"&g={quote_plus(g)}" if g else ""
    glist = ""
    if on_tv() and genres:                             # рядок жанрів: пілюлі діють по OK, рядок гортається вбік
        glist = ('<nav class="kn-pills kn-row kn-genres" aria-label="Жанр">'
                 + f'<a href="/kino/catalog?t={t}&s={s}"{" aria-current=true class=on" if not g else ""}>Усі жанри</a>'
                 + "".join(f'<a href="/kino/catalog?t={t}&s={s}&g={quote_plus(x)}"{" aria-current=true class=on" if x == g else ""}>{esc(x)}</a>'
                           for x in genres) + '</nav>')
    parts.append(f'<section class="kn-sec"><div class="kn-sh kn-cath">{_pills("/kino/catalog", t, KINDS, "t", f"&s={s}{keep_g}")}'
                 f'<span class="kn-sp"></span>{_pills("/kino/catalog", s, SORTS_SER, "s", f"&t={t}{keep_g}")}</div>{glist}'
                 + ('<p class="muted" role="status">Ще перевіряю, які фільми з кінозалу — аніме. Онови сторінку за хвилину.</p>'
                    if anime_pending else "")
                 + (f'<div class="kn-grid">{cards}</div>' if cards else
                    tv_state(ico(I["add"], 34), "Тут поки порожньо", "Нічого не знайшлось у цьому розділі. Додай фільм — бот знайде роздачу й підготує її.",
                             [("Додати фільм", "/kino/manage", True)]) if on_tv() else
                    '<p class="muted">Аніме в кінозалі ще нема. Подивись популярне в «Добірках».</p>' if t == "anime" else
                    '<p class="muted">Тут поки порожньо — знайди щось через «Пошук».</p>')
                 + (f'<p class="kn-end">Це все · {plural(len(groups), "назва", "назви", "назв")}</p>' if on_tv() and cards else "") + '</section>')
    return K.kpage("Каталог", "".join(parts), user)


@app.get("/kino/series")
async def kino_series(s: str = "new"):
    return RedirectResponse(f"/kino/catalog?t=series&s={s if s in dict(SORTS_SER) else 'new'}", status_code=303)


# ─── Роздаємо ───────────────────────────────────────────────────────────────

SORTS_SEED = [("soon", "Скоро зникнуть"), ("new", "Нові"), ("pop", "Найпопулярніші")]


async def _seed_pending_html() -> str:
    """Показуємо лише ті повідомлення, які бот уже надіслав у Discord."""
    try:
        pending = await asyncio.wait_for(kino_engine.seed_pending(core.db), 8)
    except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError, ValueError):
        return '<section class="kn-sec"><h2>Заплановано прибрати</h2><p class="kn-hint">Не вдалося перевірити роздачі. Спробуй пізніше.</p></section>'
    if not pending:
        return ''
    rows = []
    for item in sorted(pending, key=lambda r: r["until"]):
        h = str(item.get("hash") or "")
        if not re.fullmatch(r"[0-9a-fA-F]{40}", h):
            continue
        when = time.strftime("%d.%m.%Y о %H:%M", time.localtime(item["until"]))
        reason = item.get("reason") or "роздачу заплановано прибрати"
        kept = ' · фільм залишиться в кінозалі' if item.get("kept") else ''
        rows.append(f'<a class="kn-hrow" href="/kino/seed/{h}"><span class="kn-hrt">'
                    f'<b>{esc(item.get("title") or "Роздача")}</b><span class="kn-hrs">'
                    f'{esc(reason)} · не раніше {esc(when)}{kept}</span></span><span class="kn-hra">›</span></a>')
    if not rows:
        return ''
    return ('<section class="kn-sec"><h2>Заплановано прибрати</h2>'
            '<p class="kn-hint">Бот уже попередив у Discord. Час може змінитися, якщо роздачу залишать довше '
            'або причина прибирання зникне.</p><div class="kn-rows">' + "".join(rows) + '</div></section>')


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
    pending = await _seed_pending_html()
    sub = f"{len(grs)} назв · {kino.gb(total)} · роздали {kino.gb(up)}" if lst else ""
    cards = "".join(seed_card(g) for g in grs)
    if on_tv():
        # ТВ (макет 03): полиця «Скоро зникнуть» → рейтинг (5 рядків + «Увесь рейтинг ›») → «Усі роздачі» з сортуванням і сіткою
        parts = [_head("Роздаємо", sub), f'<p class="kn-howp">{K.SEED_HOW}</p>']
        soon = sorted(grs, key=lambda g: K.seed_main(g)["added"])[:8]
        if soon:                                       # перша полиця — початковий фокус: має влазити в екран разом з меню
            parts.append('<section class="kn-sec"><h2>Скоро зникнуть</h2><div class="kn-row">'
                         + "".join(seed_card(g) for g in soon) + '</div></section>')
        if pending:                                    # після полиці: над нею він зсував сторінку, і меню ховалось уже при відкритті
            parts.append(pending)
        rank = _seed_rank_rows(5)
        if rank:
            parts.append('<section class="kn-sec"><h2>Статистика роздач</h2><div class="kn-rows">' + rank
                         + '<a class="kn-hrow kn-rall" href="/kino/rating"><span class="kn-hrt"><b>Уся статистика ›</b></span></a></div></section>')
        parts.append(f'<section class="kn-sec"><div class="kn-sh"><h2>Усі роздачі</h2>{_sort_pills("/kino/seeds", s, SORTS_SEED)}</div>'
                     + (f'<div class="kn-grid">{cards}</div>' if cards else
                        '<p class="muted">Зараз порожньо — роздавач візьме щось нове протягом кількох годин.</p>') + '</section>')
        parts.append(_busy_html(W.guild_id()))
        if cards:
            parts.append(f'<p class="kn-end">Це все · {len(grs)} назв</p>')
        return K.kpage("Роздаємо", "".join(parts), user)
    parts = [_head("Роздаємо", sub),
             _hold_panel(request, user),
             '<p class="kn-lead">Популярне з Толоки, яке наш роздавач зараз роздає. Дивитись можна одразу; '
             'сподобалось — на сторінці «Забрати назавжди», і воно лишиться в кінозалі.</p>']
    if pending:
        parts.append(pending)
    parts.append(f'<section class="kn-sec"><div class="kn-sh"><h2>Усі роздачі</h2>{_sort_pills("/kino/seeds", s, SORTS_SEED)}</div>'
                 + (f'<div class="kn-grid">{cards}</div>' if cards else
                    '<p class="muted">Зараз порожньо — роздавач візьме щось нове протягом кількох годин.</p>') + '</section>')
    parts.append(_busy_html(W.guild_id()))
    return K.kpage("Роздаємо", "".join(parts), user)


def _hold_panel(request: Request, user: dict) -> str:
    """Смуга керування під заголовком: стан роздач зліва; справа — перемикач «Роздають | Пауза» (лише для адмінів:
    власник або роль з правами адміна) і акцентна пілюля «Статистика роздач ›»."""
    st = K.seeds_state()
    txt, why = K.SEED_STATE_TXT[st], K.SEED_STATE_WHY[st]
    seg = K.hold_switch(request, user)
    return (f'<div class="kn-bar"><span class="kn-st {"on" if st == "on" else "warn"}" title="{esc(why)}">{esc(txt)}</span>'
            f'<span class="kn-grow"></span>{K.SEED_HOW}{seg}<a class="kn-bt" href="/kino/rating">Статистика роздач ›</a></div>'
            + ("" if st == "on" else f'<p class="kn-hint kn-barnote">{esc(why)}</p>'))


@app.post("/kino/seeds/hold")
async def kino_seeds_hold(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    dest = "/kino/rating" if form and form.get("back") == ["rating"] else "/kino/seeds"
    if form is None or not W.dirs.is_admin(W.guild_id(), user["id"]):
        return RedirectResponse(dest, status_code=303)
    act = (form.get("act") or [""])[0] if isinstance(form.get("act"), list) else form.get("act")
    try:
        if act == "pause":
            core.db.set_meta(K.HOLD_KEY, "1")
            n = await K.pause_seeding()
            K.flash(request, f"⏸ Роздачі зупинено ({n} торентів).")
        elif act == "resume":
            core.db.set_meta(K.HOLD_KEY, "0")
            n = await K.resume_seeding()
            K.flash(request, f"▶ Роздачі відновлено ({n} торентів).")
        core.log.warning("kino: %s %s seeds via site", user["id"], act)
    except (kino.KinoError, httpx.HTTPError) as e:
        K.flash(request, f"❌ {e}")
    return RedirectResponse(dest, status_code=303)


# ─── Пошук: у нас + TMDB ────────────────────────────────────────────────────

def _norm(s: str) -> str:
    return "".join(ch for ch in (s or "").lower().replace("ё", "е") if ch.isalnum() or ch == " ")


def add_url(q: str) -> str:
    """Куди вести «знайти роздачу на Толоці»: ТВ — «Додати фільм», сайт — «Пошук» (він і шукає, і додає)."""
    return ("/kino/manage?q=" if on_tv() else "/kino/find?q=") + quote_plus(q)


async def find_html(q: str, uid: int, page: bool = False) -> str:
    q = q.strip()[:100]
    if len(q) < 2:
        return '<p class="kn-hint">Введи хоча б дві літери.</p>'
    nq = _norm(q)
    gid = W.guild_id()
    ours, our_tm, found = [], set(), []
    for it, grp in _catalog_groups(gid):
        our_tm.update((x["kind"] or "movie", x["tmdb_id"]) for x in grp if x["tmdb_id"])
        if any(nq in _norm(f'{x["title"]} {x["year"] or ""}') for x in grp):   # назва будь-якої роздачі з картки
            ours.append(it)
            found.append(grp)
    for it in core.db.q("SELECT kind, tmdb_id FROM kino_items WHERE guild_id=? AND state!='removed' AND tmdb_id", (gid,)):
        our_tm.add((it["kind"] or "movie", it["tmdb_id"]))
    shown = [x for grp in found[:6] for x in grp]                              # те, що вже є рядком «у кінозалі»
    shown_hash = {x["hash"] for x in shown}
    shown_film = {x["tmdb_id"] for x in shown if x["kind"] != "series" and x["tmdb_id"]}
    seed_rows = []
    for grp in K.seed_groups(await seeds()):
        rest = [v for v in grp if v["hash"] not in shown_hash]
        x = K.seed_main(rest or grp)
        it, name = K.seed_item(x)
        if it["tmdb_id"]:
            our_tm.add((it["kind"], it["tmdb_id"]))
        # забране з «Роздаємо» ще кілька днів лишається й там — другим рядком не показуємо.
        # Фільм — жодної його роздачі; серіал — лише вже забрані торенти (інший сезон лишається).
        twice = not rest or (it["kind"] == "movie" and (len(rest) < len(grp) or it["tmdb_id"] in shown_film))
        if nq in _norm(name) and not twice:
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
                   '<p class="kn-hint">Відкрий — там опис, актори, трейлер і «Скачати нам» з варіантами з Толоки.</p></div>')
    if not out and on_tv():                            # ТВ: заголовок, пояснення й кнопка (а не посилання в тексті)
        out.append(f'<div class="kn-empty kn-snone"><h2>Нічого не знайшли</h2><p>Ні в нас, ні на TMDB немає «{esc(q)}». '
                   'Перевір написання або пошукай роздачу на Толоці напряму.</p>'
                   f'<a class="kn-btn kn-pri" href="/kino/manage?q={quote_plus(q)}">Шукати на Толоці</a></div>')
    elif not out:                                      # сайт: Толока — окремий блок на цій же сторінці (page) або сторінка «Пошуку»
        out.append('<p class="kn-hint">Нічого не знайшлося. Спробуй англійську назву — або глянь, що є на Толоці нижче.</p>' if page else
                   f'<p class="kn-hint">Нічого не знайшлося. Спробуй англійську назву або '
                   f'<a href="/kino/find?q={quote_plus(q)}">пошукай одразу на Толоці</a>.</p>')
    return "".join(out)


_FIND_CACHE: dict = {}            # (ТВ?, запит) → (до якого часу, html): підказки під час набору не б'ють TMDB на кожну літеру
_FIND_TTL, _FIND_MAX = 5.0, 200


@app.get("/kino/api/find")
async def kino_api_find(request: Request, q: str = ""):
    user, deny = await K.kgate(request)
    if deny:
        return JSONResponse({"html": ""}, status_code=403)
    key = (on_tv(), q.strip()[:100])
    now = time.monotonic()
    hit = _FIND_CACHE.get(key)
    if hit and hit[0] > now:
        html_ = hit[1]
    else:
        html_ = await find_html(q, user["id"])
        if len(_FIND_CACHE) >= _FIND_MAX:
            for k_ in [k_ for k_, v_ in _FIND_CACHE.items() if v_[0] <= now]:
                _FIND_CACHE.pop(k_, None)
            while len(_FIND_CACHE) >= _FIND_MAX:
                _FIND_CACHE.pop(next(iter(_FIND_CACHE)))
        _FIND_CACHE[key] = (now + _FIND_TTL, html_)
    return JSONResponse({"html": html_}, headers={"Cache-Control": "no-store"})


_RE_BARE_TOLOKA = re.compile(r"(?:www\.)?toloka\.to/", re.I)
_RE_LINKISH = re.compile(r"magnet:|toloka\.to|\.torrent\b|^https?://", re.I)
BAD_LINK = ("Це не схоже на посилання на роздачу. Встав адресу сторінки роздачі на Толоці (toloka.to/t123456), "
            "magnet-посилання або адресу .torrent-файлу. Роздача на іншому сайті? Скачай .torrent у браузері "
            "й натисни «Додати .torrent файлом» під рядком пошуку.")


def _new_strip() -> str:
    """Порожній «Пошук» (сайт і ТВ): найновіше, що вже можна дивитись, рядком карток."""
    new = _catalog_groups(W.guild_id())[:12]
    if not new:
        return ""
    return ('<section class="kn-sec kn-fnew"><h2>Нове в кінозалі</h2><div class="kn-row kn-frow">'
            + "".join(card(f"/kino/{it['id']}", it, "", " · ".join(b for b in (str(it["year"] or ""),
                                                                              "серіал" if it["kind"] == "series" else "") if b))
                      for it, _grp in new) + '</div></section>')


@app.get("/kino/find", response_class=HTMLResponse)
async def kino_find(request: Request, q: str = ""):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    q = q.strip()[:100]
    if on_tv():                                        # ТВ: поле-кнопка відкриває екранну клавіатуру, результати — нижче
        res = await find_html(q, user["id"]) if q else '<p class="kn-hint">У нас і на TMDB одночасно.</p>'
        fld = (f'<p><button type="button" class="kn-fld" data-kbd="search" data-q="{esc(q)}" data-start>{ico(I["search"])}'
               f'<span>{esc(q) or "Почни набирати назву"}</span></button></p>')
        return K.kpage("Пошук", _head("Пошук") + fld + f'<div class="kn-res kn-resp">{res}</div>' + ("" if q else _new_strip()), user)
    # сайт: «Пошук» і шукає, і додає — у нас, на TMDB і (окремим запитом після основного) на Толоці; поле приймає й посилання на роздачу
    raw = (request.query_params.get("q") or "").strip()[:500]
    if _RE_BARE_TOLOKA.match(raw):                     # «toloka.to/t123456» без https:// — теж посилання
        raw = "https://" + raw
    link = kino_engine.find_link(raw) if raw else None
    bad_link = bool(raw) and not link and bool(_RE_LINKISH.search(raw))     # схоже на посилання, але не наше
    box = ('<div class="kn-fw"><form class="kn-sin kn-sinp kn-sinf" method="get" action="/kino/find" role="search">' + ico(I["search"]) +
           f'<input name="q" value="{esc(raw if (link or bad_link) else q)}" placeholder="Назва або посилання" '
           'aria-label="Що шукаємо: назва або посилання на роздачу" autofocus autocomplete="off" maxlength="500" enterkeyhint="search" '
           'role="combobox" aria-autocomplete="list" aria-expanded="false" aria-controls="knsg">'
           f'<button type="submit" class="kn-btn {"kn-ghost" if q else "kn-pri"}">Шукати</button></form>'
           '<div id="knsgw" class="kn-sg" hidden><div id="knsg" class="kn-sgl" role="listbox" aria-label="Підказки пошуку"></div>'
           '<div id="knsgx" class="kn-sgx"></div></div></div>'
           '<div id="knst" class="kn-sr" role="status" aria-live="polite"></div>'
           f'<p class="kn-fadd"><button type="button" class="kn-btn kn-ghost" id="knfbtn">{bico("clip")}Додати .torrent файлом</button>'
           f'<input type="file" id="knfile" accept=".torrent,application/x-bittorrent" hidden data-csrf="{esc(K.csrf_token(request))}">'
           '<span class="kn-hint" id="knfmsg" role="status" aria-live="polite"></span></p>'
           '<div id="knfl" class="kn-res kn-resp" aria-live="polite"></div>')
    empty = not (link or bad_link or q)
    if link:                                           # посилання замість назви: лише рядок «Качати»
        res = ""
    elif bad_link:
        res = f'<p class="kn-hint">{esc(BAD_LINK)}</p>'
    elif q:
        res = await find_html(q, user["id"], page=True)
    else:
        res = ('<div id="knhist" class="kn-fh" hidden></div>'
               '<p class="kn-hint kn-fhint">Пиши назву — покажу, що вже є в кінозалі, а нижче знайду роздачі на Толоці. '
               'Або встав посилання на роздачу: <code>toloka.to/…</code>, <code>magnet</code> чи <code>.torrent</code>.</p>' + _new_strip())
    tol = ""
    if link or (not bad_link and len(q) >= 2):
        tol = ('<div class="kn-rg kn-tol"><h3>Роздачі на Толоці</h3>'
               + ("" if link else '<p class="kn-hint">Знаєш, яку роздачу хочеш? Обирай — і ми скачаємо. Фільм ставимо на скачку одразу, '
                                  'для серіалу спершу обереш серії. 3D не качаємо; 4K можна, але з попередженням.</p>') +
               f'<div id="knrels" class="kn-rels" data-q="{esc(link or q)}"><p class="kn-hint" role="status">Шукаю на Толоці…</p></div></div>')
    return K.kpage("Пошук", K.take_flash(request) + _head("Пошук", "знайти й додати")
                   + f'<div id="knfind" class="kn-fd" data-empty="{1 if empty else 0}" data-bad="{esc(BAD_LINK)}">{box}'
                   f'<div id="knpg" class="kn-res kn-resp">{res}{tol}</div></div>', user)


# ─── Додати фільм (ТВ) ──────────────────────────────────────────────────────

async def manage_tv(request: Request, user: dict, q: str) -> HTMLResponse:
    """ТВ (макет 08): поле-кнопка → екранна клавіатура; результати Толоки — рядки «Додати» (діалог підтвердження);
    нижче — «Зараз готується». Вкладок «Торенти / Місце» і довгих довідок тут нема."""
    tok = K.csrf_token(request)
    q = q.strip()[:500]
    parts = [K.take_flash(request), _head("Додати фільм", "знайти на Толоці й поставити на скачку")]
    pasted = kino_engine.find_link(q) if q else None
    rows: list[str] = []
    msg = ""
    if pasted:                                         # посилання замість назви — один рядок «Додати»
        rows.append(f'<form method="post" action="/kino/manage/add" class="kn-addf" data-tvconfirm="Поставити цю роздачу на скачку?" '
                    f'data-tvok="Додати"><input type="hidden" name="csrf" value="{esc(tok)}"><input type="hidden" name="link" '
                    f'value="{esc(pasted)}"><button type="submit" class="kn-hrow kn-arow" data-start><span class="kn-hrt"><b>Посилання на роздачу</b>'
                    f'<span class="kn-hrs">{esc(pasted[:90])}</span></span><span class="kn-hra">Додати</span></button></form>')
        q = ""
    elif q:
        try:
            rels = await K.search_releases(q[:100])
            if K.kino_limited(user["id"]):
                rels = [r for r in rels if r.series or r.size <= W.KINOLOH_GB * 2**30]
        except (kino.KinoError, httpx.HTTPError, ValueError) as e:
            rels, msg = [], f"Пошук не вдався: {e}"
        now = time.time()
        for k_ in [k_ for k_, v in K._found.items() if now - v[0] > 3600]:
            K._found.pop(k_, None)
        for i, r in enumerate(rels[:12]):
            k_ = secrets.token_urlsafe(9)
            K._found[k_] = (now, user["id"], r)
            sd = _seeds_ua(r.seeders)
            tg = kino.tags_for(r)
            tg = tg[:3] + [t for t in tg[3:] if t.startswith("⚠️")]       # попередження (без укр. озвучки, вшиті субтитри) не ховаємо
            sub = " · ".join(b for b in (" ".join(tg), kino.gb(r.size), sd) if b)
            rows.append(f'<form method="post" action="/kino/manage/add" class="kn-addf" data-tvconfirm="Поставити «{esc(r.title[:80])}» '
                        f'на скачку?" data-tvok="Додати"><input type="hidden" name="csrf" value="{esc(tok)}">'
                        f'<input type="hidden" name="pick" value="{k_}"><button type="submit" class="kn-hrow kn-arow"{" data-start" if i == 0 else ""}>'
                        f'<span class="kn-hrt"><b>{esc(r.title)}</b><span class="kn-hrs">{bico("wish") + "найкраще · " if i == 0 else ""}{esc(sub)}</span></span>'
                        f'<span class="kn-hra">Додати</span></button></form>')
        if not rows and not msg:
            msg = "На Толоці нічого підхожого. Спробуй англійську назву."
    fld = (f'<p><button type="button" class="kn-fld" data-kbd="submit" data-action="/kino/manage" data-label="Шукати" '
           f'data-q="{esc(q)}"{"" if rows else " data-start"}>{ico(I["search"])}<span>{esc(q) or "Назва фільму чи серіалу"}</span></button></p>')
    parts.append(fld)
    if rows:
        parts.append(f'<section class="kn-sec"><h2>Знайшлось на Толоці</h2><div class="kn-rows">{"".join(rows)}</div></section>')
    elif msg:
        parts.append(f'<p class="kn-hint">{esc(msg)}</p>')
    else:
        parts.append('<p class="kn-hint">Назва (українською чи англійською) — шукаю на Толоці. Фільм качається одразу; серіал — спершу '
                     'вибираєш серії. 3D не беремо; 4K можна, але з попередженням.</p>')
    parts.append(_busy_html(W.guild_id()))
    return K.kpage("Додати фільм", "".join(parts), user)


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
        kinotmdb._cached(f"{kind}:{tid}:6", kinotmdb.TTL_INFO, lambda c: kinotmdb._fetch_info(c, kind, tid)))
    if info is None:
        info = kinotmdb.old_info(kind, tid)
    return basic, await kinotmdb.with_imdb_rating(info)


@app.get("/kino/api/imdb-rating/{imdb}")
async def imdb_rating_api(request: Request, imdb: str):
    user, deny = await K.kgate(request)
    if deny:
        return JSONResponse({"pending": False}, status_code=403)
    if not re.fullmatch(r"tt[0-9]{1,12}", imdb):
        return JSONResponse({"pending": False}, status_code=400)
    rows = core.db.q("SELECT data FROM kino_tmdb WHERE key=?", ("omdb:" + imdb,))
    try:
        rating = json.loads(rows[0]["data"]).get("rating") if rows else None
    except (ValueError, AttributeError, TypeError):
        rating = None
    return JSONResponse({"rating": rating, "pending": imdb in kinotmdb._omdb_tasks},
                        headers={"Cache-Control": "no-store"})


PERSON_SORTS = [("new", "Нові"), ("rating", "За рейтингом")]


def _by_rating(c: dict) -> tuple:
    """Оцінка (IMDb, а без неї TMDB) з поправкою на кількість голосів. Менше 20 голосів (тоді оцінки немає й на сторінці фільму) —
    у кінець, новіші вище."""
    v = c.get("votes") or 0
    return ((v * (c.get("rating") or 0) + 50 * 6.0) / (v + 50) if v >= 20 else 0.0, c.get("date") or "")


def _full_date(d) -> str:
    """«1969-11-04» → «4 листопада 1969»; незрозуміле лишаємо як є."""
    try:
        x = dt.date.fromisoformat(str(d))
    except ValueError:
        return str(d)
    return f"{x.day} {MONTHS[x.month - 1]} {x.year}"


@app.get("/kino/person/{pid:int}", response_class=HTMLResponse)
async def kino_person_page(request: Request, pid: int, t: str = "all", page: int = 1, s: str = "new", r: str = ""):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    if pid <= 0:
        return K.kpage("Не знайшлося", W.empty("Такої людини не знайдено.", "🎞️"), user, status=404)
    person = await kinotmdb.person(pid)
    if not person:
        return K.kpage("Не знайшлося", W.empty("TMDB зараз не відповідає або такої людини немає. Спробуй пізніше.", "🎞️"),
                       user, status=404)
    name = person.get("name") or "Без імені"
    photo = (f'<img class="kn-person-photo" src="{esc(person["photo"])}" alt="" decoding="async">'
             if person.get("photo") else '<div class="kn-person-photo kn-person-nophoto" aria-hidden="true">👤</div>')
    facts = []
    if person.get("birthday"):
        facts.append("Народження: " + _full_date(person["birthday"]))
    if person.get("deathday"):
        facts.append("Помер(-ла): " + _full_date(person["deathday"]))
    if person.get("place_of_birth"):
        facts.append(str(person["place_of_birth"]))
    bio = person.get("biography") or ""
    language = '<p class="kn-cs">Біографія англійською — українського перекладу в TMDB поки немає.</p>' if person.get("biography_language") == "en" else ""
    about = (f'<details class="kn-person-bio"><summary>Біографія</summary><p>{esc(bio)}</p>{language}</details>'
             if bio else '<p class="kn-cs">Біографії поки немає.</p>')
    hero = (f'<section class="kn-person"><div>{photo}</div><div class="kn-person-info">'
            f'<h1>{esc(name)}</h1>'
            f'<p class="kn-person-facts">{esc(" · ".join(facts))}</p>{about}</div></section>')

    # Актор і режисер в одній особі — дві фільмографії з перемикачем; починаємо з того, чим людина відома (TMDB).
    works = {mode: [c for c in person.get(key) or [] if c.get("kind") in ("movie", "series") and c.get("id")]
             for mode, key in (("act", "credits"), ("dir", "directed"))}
    r = r if r in works else "dir" if person.get("department") == "Directing" else "act"
    other = "act" if r == "dir" else "dir"
    if not works[r] and works[other]:
        r = other
    credits = works[r]
    by_r = f"&amp;r={r}" if works["act"] and works["dir"] else ""
    # Лише створені серіали (продюсер-автор, а не постановник) — тоді це не «режисерські роботи»
    creator = works["dir"] and all(c["kind"] == "series" and c.get("role") == "Творець" for c in works["dir"])
    dir_label = "Створені серіали" if creator else "Режисерські роботи"
    heading = dir_label if r == "dir" else "Акторські ролі" if by_r else "Фільмографія"
    gid = W.guild_id()
    ours = {}
    for row_ in core.db.q("SELECT id, tmdb_id, COALESCE(kind,'movie') AS kind, state FROM kino_items "
                          "WHERE guild_id=? AND state!='removed' AND tmdb_id IS NOT NULL "
                          "ORDER BY state='ready' DESC, id DESC", (gid,)):
        ours.setdefault((row_["kind"], row_["tmdb_id"]), row_)
    seeded = set()
    for group in K.seed_groups(await seeds()):
        item, _ = K.seed_item(K.seed_main(group))
        if item.get("tmdb_id"):
            seeded.add((item["kind"], item["tmdb_id"]))

    def credit_card(c: dict, score: bool = False) -> str:
        key = (c["kind"], c["id"])
        local = ours.get(key)
        state = ({"ready": "У кінозалі", "error": "Не вдалося скачати", "choosing": "Обрати роздачу",
                  "meta": "Шукаємо роздачі"}.get(local["state"], "Готується") if local else
                 "Роздаємо" if key in seeded else "Додати")
        mark = f"{'IMDb' if c.get('imdb') else 'TMDB'}\u00a0{_num(round(c['rating'], 1))}" if score and (c.get("imdb") or (c.get("votes") or 0) >= 20) else ""
        sub = " · ".join(str(x) for x in (c.get("year"), mark, "серіал" if c["kind"] == "series" else "", state) if x)
        role = f'<span class="kn-cs">{esc(c["role"])}</span>' if c.get("role") else ""
        it = {"id": c["id"], "title": c.get("title") or "Без назви", "year": c.get("year"), "poster": c.get("poster")}
        result = card(f'/kino/t/{c["kind"]}/{int(c["id"])}', it, "", sub)
        return result.replace('</a>', role + '</a>', 1)

    popular = sorted(credits, key=lambda c: (c.get("popularity") or 0, c.get("votes") or 0), reverse=True)[:10]
    featured = ('<section class="kn-sec"><h2>Відомі роботи</h2><div class="kn-row kn-person-row">'
                + "".join(credit_card(c) for c in popular) + '</div></section>') if popular else ""
    t = t if t in dict(KINDS) else "all"
    if t == "anime":                                     # «Відомі роботи» не фільтруються — під «Аніме» вони зайві
        featured = ""
    filtered = [c for c in credits if t == "all" or (c.get("anime") if t == "anime" else c["kind"] == t)]
    s = s if s in ("new", "rating") else "new"
    if s == "rating":                                  # сортуємо за тим самим числом, що на картці
        filtered = kino_imdb.apply(filtered)
    filtered.sort(key=_by_rating if s == "rating" else (lambda c: c.get("date") or ""), reverse=True)
    pages = max(1, (len(filtered) + 47) // 48)
    page = min(max(page, 1), pages)
    shown = filtered[(page - 1) * 48:page * 48]
    by_s = "&amp;s=rating" if s == "rating" else ""
    anchor = "" if on_tv() else "#filmography"           # після перемикання лишаємось на списку; ТВ тримає фокус сам
    switch = ('<div class="kn-bar kn-person-roles" id="roles">'
              + _pills(f"/kino/person/{pid}", r, [("act", "Акторські ролі"), ("dir", dir_label)], "r",
                       by_s + ("#roles" if anchor else ""), label="Які роботи показувати") + '</div>') if by_r else ""
    pills = (_pills(f"/kino/person/{pid}", t, KINDS, "t", by_s + by_r + anchor)
             + _pills(f"/kino/person/{pid}", s, PERSON_SORTS, "s", f"&amp;t={t}{by_r}{anchor}"))
    pagination = '<nav class="kn-person-pages" aria-label="Сторінки фільмографії">'
    if page > 1:
        pagination += f'<a class="kn-btn kn-ghost" href="/kino/person/{pid}?t={t}&amp;page={page-1}{by_s}{by_r}{anchor}">‹ Попередня</a>'
    pagination += f'<span>Сторінка {page} з {pages}</span>'
    if page < pages:
        pagination += f'<a class="kn-btn kn-ghost" href="/kino/person/{pid}?t={t}&amp;page={page+1}{by_s}{by_r}{anchor}">Наступна ›</a>'
    pagination += '</nav>'
    filmography = (f'<section class="kn-sec" id="filmography"><div class="kn-sh">'
                   f'<h2>{heading}</h2>{pills}</div>'
                   + (f'<div class="kn-grid">{"".join(credit_card(c, s == "rating") for c in shown)}</div>{pagination}' if shown
                      else '<p class="kn-hint">Робіт у цьому розділі поки немає.</p>') + '</section>')
    back = f'<a class="kn-back kn-inline" href="/kino">‹ Афіша</a>'
    return K.kpage(name, back + hero + switch + featured + filmography, user)


def _initials(name: str) -> str:
    return "".join(w[0] for w in (name or "").split()[:2] if w[:1].isalpha()).upper() or "·"


def about_block(lead: str, tagline: str | None, rows: list[tuple[str, str]]) -> str:
    """Опис і гасло (в лапках, без курсиву) ліворуч, картка фактів праворуч. Значення рядків — уже екрановані; порожні не показуємо."""
    rows = [(k, v) for k, v in rows if v]
    left = ((f'<p class="kn-lead">{esc(lead)}</p>' if lead else "")
            + (f'<p class="kn-quote">«{esc(tagline)}»</p>' if tagline else ""))
    dl = ('<dl class="kn-fcard">' + "".join(f"<dt>{esc(k)}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>") if rows else ""
    if not left and not dl:
        return ""
    return f'<div class="kn-about{"" if lead else " one"}">{f"<div>{left}</div>" if left else ""}{dl}</div>'


def about_section(tagline: str | None, rows: list[tuple[str, str]]) -> str:
    """Сторінка з TMDB: опис уже в банері, тож «Про фільм» — гасло й картка фактів в одному розділі."""
    inner = about_block("", tagline, rows)
    return f'<section class="kn-sec kn-s2"><h2>Про фільм</h2>{inner}</section>' if inner else ""


_NEXT_FIELD = re.compile(r"\s*(?:Актор|Ролі|В ролях|У ролях|Сценар|Продюсер|Композитор|Оператор|Жанр|Тривалість|Опис)[^:]{0,30}:.*",
                         re.S)


def director_line(tm: dict | None, series: bool, fallback: str = "") -> str:
    """«Режисер: …» у банері фільму (серіал — «Творець»): імена з TMDB ведуть на режисерські роботи людини; як TMDB
    мовчить — рядок зі сторінки Толоки, без посилання. Нічого не знаємо — нема й рядка."""
    people = [p for p in (tm or {}).get("directors") or []
              if isinstance(p, dict) and isinstance(p.get("id"), int) and p["id"] > 0 and p.get("name")]
    if people:
        names, many = ", ".join(f'<a href="/kino/person/{p["id"]}?r=dir">{esc(p["name"])}</a>' for p in people), len(people) > 1
    else:
        # на Толоці в це поле часом тягнеться наступний рядок («… Актори озвучення: …») — відрізаємо
        text = _NEXT_FIELD.sub("", fallback or "").strip(" ,;:/|-")
        names, many = esc(text), bool(re.search(r",| та | і | & ", text))
    if not names:
        return ""
    creators = series and bool(people)          # у серіалу з TMDB це творці; з Толоки — саме режисер
    label = ("Творці" if many else "Творець") if creators else ("Режисери" if many else "Режисер")
    return f'<p class="kn-dir">{label}: {names}</p>'


def toloka_director(it) -> str:
    """Режисер зі сторінки Толоки, з якої взяли реліз (кеш kino_engine.seed_meta); нема такої — порожньо."""
    tid = kino.toloka_id(it["src"])
    if not tid:
        return ""
    try:
        return str(json.loads(core.db.meta(f"autoseed_tmdb3:{tid}") or "{}")["toloka"]["director"] or "")
    except (ValueError, KeyError, TypeError):
        return ""


def cast_section(cast: list, series: bool, tid: int) -> str:
    """Актори: коло 76 px, рядок з гортанням; без фото — ініціали. Той самий блок на сторінці фільму й на сторінці з TMDB."""
    if not cast:
        return ""

    def face(p_: dict) -> str:
        if p_.get("photo"):
            return f'<img src="{esc(p_["photo"])}" alt="" loading="lazy" decoding="async">'
        return f'<span class="kn-noface" aria-hidden="true">{esc(_initials(p_.get("name") or ""))}</span>'

    def item(p_: dict) -> str:
        eps = f'<small class="kn-ceps">{kinotmdb._eps(p_["eps"])}</small>' if p_.get("eps") else ""
        content = f'{face(p_)}<b>{esc(p_.get("name") or "")}</b><small>{esc(p_.get("role") or "")}</small>{eps}'
        pid = p_.get("id")
        return (f'<li><a href="/kino/person/{pid}">{content}</a></li>' if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
                else f'<li>{content}</li>')
    url = f'https://www.themoviedb.org/{"tv" if series else "movie"}/{int(tid)}/cast?language=uk'
    return (f'<section class="kn-sec kn-s2"><h2>Актори</h2><ul class="kn-cast kn-rowx">{"".join(item(p_) for p_ in cast[:10])}</ul>'
            f'<a class="kn-more2 kn-ext" href="{esc(url)}" target="_blank" rel="noopener noreferrer" aria-label="Уся знімальна група на TMDB (відкриється в новій вкладці)">Уся знімальна група на TMDB ↗</a></section>')


def similar_section(similar: list, ours: dict, series: bool = False) -> str:
    """«Схоже»: рядок карток, як на «Добірках» (той самий розмір постера); що вже в кінозалі — з «квитком»."""
    cards = []
    for r in kino_imdb.apply(similar[:10]):
        have = (r["kind"], r["id"]) in ours
        href = f"/kino/{ours[(r['kind'], r['id'])]}" if have else f"/kino/t/{r['kind']}/{r['id']}"
        it = {"id": r["id"], "title": r["title"], "year": r.get("year"), "poster": r.get("poster")}
        cards.append(poster_card(href, it, year=r.get("year"), series=r["kind"] == "series", rating=r.get("rating") or None, have=have,
                                 imdb=bool(r.get("imdb"))))
    if not cards:
        return ""
    return f'<section class="kn-sec kn-s2"><h2>{"Схожі серіали" if series else "Схожі фільми"}</h2><div class="kn-row kn-rowx kn-discover-row">{"".join(cards)}</div></section>'


@app.get("/kino/seed/{h}/releases", response_class=HTMLResponse)
async def kino_seed_releases(request: Request, h: str):
    """Інші роздачі фільму, що зараз у роздачі, — той самий список із Толоки, що й «Інші роздачі» фільму з кінозалу."""
    user, deny = await K.kgate(request)
    if deny:
        return deny
    x = next((s for s in await seeds() if s["hash"] == h), None)
    if not x:
        return K.kpage("Не знайшлося", W.empty("Такої роздачі вже немає.", "🎞️"), user, status=404)
    if x.get("iid"):                                   # фільм уже в кінозалі — там своя така сторінка
        return RedirectResponse(f"/kino/{int(x['iid'])}/releases", status_code=303)
    it, _ = K.seed_item(x)
    name, year = it["title"] or it["release"] or "", it.get("year") or ""
    title = name[:-len(f" ({year})")] if year and name.endswith(f" ({year})") else name
    if it["kind"] == "series":
        return RedirectResponse("/kino/manage?" + urlencode({"q": title}), status_code=303)
    url = f"/kino/seed/{esc(h)}"
    in_app, tv_app = app_ua(request)
    back = "" if in_app and not tv_app else f'<a class="kn-back kn-inline" href="{url}">‹ {esc(title)}</a>'
    if tv_app:
        back = f'<a class="kn-btn kn-ghost kn-tvtop" href="{url}">‹ {esc(title)}</a>'
    body = (K.take_flash(request) + back
            + _head("Інші роздачі", esc(title))
            + '<p class="kn-hint">Вибери роздачу — бот скачає її окремо. Та, що вже є, лишиться.</p>'
            f'<div id="knrels" class="kn-rels" data-q="{esc(f"{title} {year}".strip())}" data-y="{esc(str(year))}">'
            '<p class="kn-hint" role="status">Шукаю на Толоці…</p></div>'
            f'<p><a class="kn-btn kn-ghost" href="/kino/manage?q={quote_plus(title)}">Шукати вручну</a></p>')
    return K.kpage("Інші роздачі", body, user)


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
    seed_lst = await seeds()                           # один раз: ще й «Частини» нижче беруть цей самий список
    for grp in K.seed_groups(seed_lst):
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
    quiet = [f"{basic['seasons']} сез. · {basic['episodes']} сер."] if series and basic.get("seasons") else []
    facts_h = kinotmdb.facts_film(info or None, quiet, year=int(basic["year"]) if basic.get("year") else None)
    bd = info.get("backdrop")
    img = (f'<img class="kn-bd" src="{esc(bd)}" alt="" decoding="async">' if bd else
           f'<img class="kn-bd kn-bdp" src="{esc(basic["poster"])}" alt="" decoding="async">' if basic.get("poster") else "")
    tr = info.get("trailer")
    tr_btn = (f'<button type="button" class="kn-btn kn-ghost" id="kntr" data-yt="{esc(tr)}">{bico("play")}Трейлер</button>' if tr else "")
    q_find = basic["title"] + (f" {basic['year']}" if basic.get("year") else "")
    lkey = kinorecs.later_key(None, kind, tid)
    mine = kinorecs.later_find(core.db, user["id"], lkey, kind, tid)
    later = kinofun.hero_list_form(K.csrf_token(request), lkey, f"/kino/t/{kind}/{tid}", on=bool(mine),
                                   waiting=any(r["wait"] for r in mine), missing=kinorecs.avail_state(core.db, lkey) == "none",
                                   kind=kind, tmdb_id=tid, title=basic["title"], year=basic.get("year"), poster=basic.get("poster"))
    hero = (f'<section class="kn-hero{"" if img else " kn-noimg"}" id="knhero">{img}<div class="kn-hshade"></div>'
            f'<a class="kn-back" href="/kino/find">‹ Пошук</a>'
            f'<div class="kn-htx"><span class="kn-pill">З TMDB · у кінозалі ще нема'
            '<span class="kn-q" tabindex="0" aria-label="Звідки ця сторінка" aria-describedby="kntmdbtip">?<span role="tooltip" id="kntmdbtip">Сторінку зібрано щойно з TMDB: '
            f'опис, актори, трейлер. {"Серіалу" if series else "Фільму"} ще нема в кінозалі — натисни «Скачати нам», обери роздачу з Толоки, '
            'і бот почне качати.</span></span></span>'
            f'<h1>{esc(basic["title"])}</h1><div class="kn-ffacts">{facts_h}{director_line(info, series)}</div>'
            + (f'<p class="kn-ov">{esc(basic["overview"])}</p>' if basic.get("overview") else "")
            + f'<div class="kn-acts"><a class="kn-btn kn-pri" href="#get" data-start>{bico("dl")}Скачати нам</a>{tr_btn}{later}</div></div>'
            '<div class="kn-trbox" id="kntrbox" hidden><button type="button" class="kn-btn kn-ghost kn-trx" id="kntrx">Закрити трейлер</button></div>'
            '</section>')
    get = (f'<section class="kn-sec kn-s2" id="get"><div class="kn-sh2"><h2>Скачати нам</h2><span class="kn-cs">роздачі на Толоці · з українською озвучкою</span></div>'
           f'<p class="kn-hint">Вибери роздачу — і бот почне качати'
           f'{"; серіал — спершу вибереш сезони й серії" if series else ""}.</p>'
           f'<div id="knrels" class="kn-rels" data-q="{esc(q_find)}" data-y="{"" if series else (basic.get("year") or "")}">'      # серіал: нові сезони виходять роками пізніше за перший
           f'<p class="kn-hint" role="status">Шукаю на Толоці…</p></div>'
           f'<noscript><a class="kn-btn kn-ghost" href="{add_url(q_find)}">Шукати на Толоці</a></noscript></section>')
    about = about_section(info.get("tagline"), [("Оригінальна назва", esc(basic["original"]) if basic.get("original") != basic["title"] else ""),
                                                 ("Країна", esc(", ".join(basic.get("countries") or []))), ("Вік", esc(info.get("cert") or ""))])
    about += cast_section(info.get("cast") or [], series, tid)
    ours = {(r["kind"], r["tmdb_id"]): r["id"] for r in core.db.q(
        "SELECT id, tmdb_id, COALESCE(kind,'movie') AS kind FROM kino_items WHERE guild_id=? AND state='ready' AND tmdb_id", (gid,))}
    sim = similar_section(info.get("similar") or [], ours, series)
    fran = ""
    if not series:                                     # «Частини» (колекція TMDB): «це 1 з 2, далі …», у кожної — «є в кінозалі» або «＋ Додати»
        parts, fran_pending = await kinotmdb.collection(tid, with_self=True)
        fran = franchise_block(parts, tid, seed_lst)
        if fran_pending:
            fran = f'<div data-franchise="{int(tid)}">{fran}</div>'
    return K.kpage(basic["title"], '<div class="kn-u">' + K.take_flash(request) + hero + get + fran + about + sim + '</div>', user)


_UA_WORDS = {"UA": "українська озвучка"}


def _rel_marks(r) -> list[str]:
    """Технічні мітки роздачі словами, без емодзі: «1080p · H.264 · українська»; попередження лишаємо текстом."""
    out = []
    for t in kino.tags_for(r):
        t = t.replace("⚠️", "").strip()
        if t in _UA_WORDS:
            t = _UA_WORDS[t]
        elif t.endswith("×UA"):
            t = f"українська озвучка ×{t[:-3]}"
        out.append(t)
    return out


def _seeds_ua(n: int) -> str:
    """«немає сідів — може не скачатися», «1 сід», «2 сіди», «5 сідів», «11 сідів»."""
    if n <= 0:
        return "немає сідів — може не скачатися"
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} сід"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} сіди"
    return f"{n} сідів"


@app.get("/kino/api/trels")
async def kino_api_trels(request: Request, q: str = "", y: int | None = None, s: int = 0, l: int = 0):
    """Варіанти з Толоки для сторінки з TMDB — ті самі кнопки, що на «Додати фільм» (pick → /kino/manage/add).
    s=1 — спокійний вигляд сторінки з TMDB: список із тонкими лініями, технічні мітки одним тихим рядком; без s — як було."""
    user, deny = await K.kgate(request)
    if deny:
        return JSONResponse({"html": ""}, status_code=403)
    q = q.strip()[:500]
    pasted = kino_engine.find_link(q) if q else None
    if pasted:                                         # посилання на роздачу (сторінка Толоки, magnet, .torrent) — один рядок «Качати»
        tok = K.csrf_token(request)
        cut = pasted[:120] + ("…" if len(pasted) > 120 else "")
        return JSONResponse({"html": f'<ul class="k-rels"><li class="k-rel"><div><b>Посилання на роздачу</b>'
                                     f'<span class="muted small kn-lnk">{esc(cut)}</span></div><div class="k-acts">'
                                     f'<form method="post" action="/kino/manage/add" class="k-get"><input type="hidden" name="csrf" value="{esc(tok)}">'
                                     f'<input type="hidden" name="link" value="{esc(pasted)}"><button type="submit" aria-label="Качати за цим посиланням">{ico(I["dl"], 18)}Качати</button></form></div></li></ul>'},
                            headers={"Cache-Control": "no-store"})
    q = q[:100]
    try:
        rels = await asyncio.wait_for(K.search_releases(q), 25) if q else []
    except (kino.KinoError, httpx.HTTPError, ValueError, asyncio.TimeoutError) as e:
        core.log.warning("kino trels: Толока не відповіла: %s", e or "таймаут")
        return JSONResponse({"html": f'<p class="k-err">Пошук на Толоці не вдався: {esc(str(e) or "довго")}.</p>' if on_tv() else
                             '<p class="k-err">Толока зараз не відповідає. Спробуй ще раз за хвилину.</p>'})
    if y:
        rels = [r for r in rels if kinofun.year_ok(r.title, y)]
    found = rels                                       # для «є роздача» — до обрізання списку й ліміту Кінолоха
    if K.kino_limited(user["id"]):
        rels = [r for r in rels if r.series or r.size <= W.KINOLOH_GB * 2**30]
    rels = rels[:16 if s and not y else 10]            # серіал (сторінка з TMDB без року): показуємо більше, щоб влізли всі сезони
    try:
        async with httpx.AsyncClient() as c:
            await asyncio.wait_for(kino.fetch_voices(rels, c, 10), 10)
    except (httpx.HTTPError, asyncio.TimeoutError, kino.KinoError):
        pass
    K.prioritize_uk_dubbing(rels)
    tok = K.csrf_token(request)
    now = time.time()
    for k in [k for k, v in K._found.items() if now - v[0] > 3600]:
        K._found.pop(k, None)
    rows = []
    web = not on_tv()
    qh = f'<input type="hidden" name="q" value="{esc(q)}">' if web else ""      # сайт: запит повернеться на «Пошук» і після помилки

    def lab(what: str) -> str:                         # сайт: кнопка називає, про яку роздачу йдеться (видимий текст той самий)
        return f' aria-label="{esc(what)}: {esc(r.title)}"' if web else ""
    for i, r in enumerate(rels):
        k = K.secrets.token_urlsafe(9)
        K._found[k] = (now, user["id"], r)
        seed_t = _seeds_ua(r.seeders)
        best = i == 0 and r.seeders > 0
        vt = kino.voices_text(r.voices)
        if s and web:                                  # сайт, сторінка з TMDB: одна лаймова дія — рекомендована роздача
            line = " · ".join(([f'<span class="kn-best">рекомендуємо</span>'] if best else []) + [esc(t) for t in _rel_marks(r)]
                              + [kino.gb(r.size), seed_t])
            rows.append(f'<li class="k-rel{" kn-bestrel" if best else ""}"><div><b>{esc(r.title)}</b>'
                        f'<span class="kn-cs">{line}</span>'
                        + (f'<span class="kn-cs">Озвучка: {esc(vt)}</span>' if vt else "")
                        + f'</div><div class="k-acts">'
                        f'<form method="post" action="/kino/manage/add" class="k-get"><input type="hidden" name="csrf" value="{esc(tok)}">'
                        f'<input type="hidden" name="pick" value="{k}">{qh}<button type="submit"{lab("Качати")}>{ico(I["dl"], 18)}Качати</button></form></div></li>')
            continue
        tags = "".join(f'<span class="k-q">{esc(t)}</span>' for t in kino.tags_for(r))
        if i == 0:
            tags += '<span class="k-q k-best">⭐ найкраще</span>'
        rows.append(f'<li class="k-rel"><div><b>{esc(r.title)}</b><span class="k-tags">{tags}</span>'
                    + (f'<span class="k-voices">🎙 {esc(vt)}</span>' if vt else "")
                    + f'<span class="muted small">{kino.gb(r.size)} · {seed_t}</span></div><div class="k-acts">'
                    f'<form method="post" action="/kino/manage/add" class="k-get"><input type="hidden" name="csrf" value="{esc(tok)}">'
                    f'<input type="hidden" name="pick" value="{k}">{qh}<button type="submit"{lab("Качати")}>{bico("dl")}Качати</button></form></div></li>')
    # l=1 — на сторінці є кнопка «Повідомити» (фільму ще нема в списку). found, а рядків нема — усе завелике для
    # Кінолоха: бот про це не напише
    keep = " Натисни «Повідомити» вгорі — бот напише, коли зʼявиться." if l and not found else ""
    html = (f'<ul class="k-rels{" kn-rlist" if s and web else ""}">{"".join(rows)}</ul>' if rows else
            ('<p class="kn-hint">На Толоці поки нічого підхожого. Спробуй іншу назву (англійську чи оригінальну) або встав посилання '
             f'на роздачу в поле пошуку вгорі.{keep}</p>' if not on_tv() else
             f'<p class="kn-hint">На Толоці поки нічого підхожого. Можна <a href="/kino/manage?q={quote_plus(q)}">пошукати вручну</a> '
             f'або вставити посилання на роздачу там же.{keep}</p>'))
    out = {"html": html}
    if q:                                              # «є роздача» (те саме визначення, що у фоновій перевірці)
        try:
            out["ua"] = await asyncio.wait_for(kinofun.has_ua(found), 10)
        except Exception as e:  # noqa: BLE001 — не знаємо: кнопка списку лишається як була
            core.log.warning("kino trels: озвучку не перевірено: %r", e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/kino/{iid:int}/releases", response_class=HTMLResponse)
async def kino_other_releases(request: Request, iid: int):
    """Інші роздачі фільму, що вже є в кінозалі — той самий список із Толоки, що на сторінці з TMDB. Скачана лягає поруч
    (ще одна версія), наявну не замінює. Серіалам — звичайний пошук: повторний вибір тієї ж роздачі зупиняє їй роздавання."""
    user, deny = await K.kgate(request)
    if deny:
        return deny
    it = K.item(iid)
    if not it or it["state"] == "removed":
        return K.kpage("Не знайшлося", W.empty("Такого фільму вже немає.", "🎞️"), user, status=404)
    title = it["title"] or it["release"] or ""
    if it["kind"] == "series":
        return RedirectResponse("/kino/manage?" + urlencode({"q": title}), status_code=303)
    year = it["year"] or ""
    have = (f'<p class="kn-cs">Зараз у кінозалі: {esc(it["release"])} · {kino.gb(it["size"] or 0)}</p>'
            if it["release"] else "")
    in_app, tv_app = app_ua(request)     # програма на телефоні має свою «← Назад» (kino.js); на ТВ її не видно, а фокус пульта стає тут
    back = "" if in_app and not tv_app else f'<a class="kn-back kn-inline" href="/kino/{iid}">‹ {esc(title)}</a>'
    if tv_app:                                          # на ТВ .kn-back сховане, а фокусу пульта треба кнопка
        back = f'<a class="kn-btn kn-ghost" href="/kino/{iid}">‹ {esc(title)}</a>'
    body = (K.take_flash(request) + back
            + _head("Інші роздачі", esc(title))
            + have
            + '<p class="kn-hint">Вибери роздачу — бот скачає її окремо. Та, що вже є, лишиться.</p>'
            f'<div id="knrels" class="kn-rels" data-q="{esc(f"{title} {year}".strip())}" data-y="{year}">'
            '<p class="kn-hint" role="status">Шукаю на Толоці…</p></div>'
            f'<p><a class="kn-btn kn-ghost" href="/kino/manage?q={quote_plus(title)}">Шукати вручну</a></p>')
    return K.kpage("Інші роздачі", body, user)


# ─── Сторінка фільму / серіалу ──────────────────────────────────────────────

_RE_EMOJI_HEAD = re.compile(r'<(h2|dt)>(?:[^\w\s<&"]{1,3}\s+)')


_RE_TVX = [(re.compile(r'<section class="card k-trailer">.*?</section>', re.S), ""),     # без кнопки лишався порожній заголовок
           (re.compile(r'<p class="k-castall">.*?</p>', re.S), ""),                        # «Уся знімальна група … ↗» без посилання — мертвий рядок
           (re.compile(r'<a class="k-qhelp\b.*?</a>', re.S), ""),                        # «що це означає?» без посилання ставало заголовком
           (re.compile(r'<(script|style|form|button|iframe|svg|nav)\b.*?</\1>', re.S), ""), (re.compile(r'<img\b[^>]*>'), ""),
           (re.compile(r'</?(?:a|details|summary)\b[^>]*>'), "")]


def _tvtext(html_: str) -> str:
    """Для тексту вкладки на ТВ: лишаємо лише текст — без кнопок, форм, посилань і картинок."""
    for rx, rep in _RE_TVX:
        html_ = rx.sub(rep, html_)
    return html_


def _tvflow(html_: str) -> str:
    """Текст вкладки на ТВ: без власної прокрутки, пульт гортає всю сторінку."""
    return f'<div class="kn-tvtext">{html_}</div>'


def calm(body: str, bd: str | None = None) -> str:
    """Вкладки сторінки фільму в новому вигляді: без емодзі в заголовках і підписах, трейлер — на кадрі з фільму."""
    body = _RE_EMOJI_HEAD.sub(lambda m: f"<{m.group(1)}>", body)
    if bd:
        body = body.replace('class="k-tr" id="ktrailer"', 'class="k-tr kn-trbd" id="ktrailer"', 1).replace(
            TRAILER_SPAN, f'<img class="kn-trimg" src="{esc(bd)}" alt="" decoding="async" loading="lazy">{TRAILER_SPAN}', 1)
    return body


def _film_variants(it) -> list:
    """Релізи того самого фільму в порядку «Версія N»: по запису на роздачу (за відкриту роздачу — вона сама)."""
    if it["kind"] != "movie" or not it["tmdb_id"]:
        return []
    states = ("ready", "downloading", "processing")
    rows = core.db.q(
        "SELECT * FROM kino_items WHERE guild_id=? AND kind='movie' AND tmdb_id=? "
        "AND state IN ('ready','downloading','processing') ORDER BY id",
        (it["guild_id"], it["tmdb_id"]),
    )
    # Одна роздача може мати кілька записів — це не різні версії.
    by_group = {kino_engine.group_key(it): it} if it["state"] in states else {}
    for row in rows:
        by_group.setdefault(kino_engine.group_key(row), row)
    return sorted(by_group.values(), key=lambda row: row["id"])


def film_versions(it) -> str:
    """Доступні релізи того самого фільму. Версії однакової тривалості (±2 с) діляться кімнатою «Разом» і прогресом
    (див. kinoweb.version_group); з іншою тривалістю (режисерська тощо) — окремі, кожна зі своєю кімнатою й прогресом."""
    variants = _film_variants(it)
    if len(variants) < 2:
        return ""
    result = []
    for index, row in enumerate(variants, 1):
        files = K.meta_of(row).get("files") or []
        video = files[0] if files and isinstance(files[0], dict) else {}
        width, height = video.get("width") or 0, video.get("height") or 0
        release = row["release"] or ""
        parsed = kino.parse_release(release)
        if width and height:
            quality = "4K" if width > 3000 or height > 1600 else K.quality(video)
        else:
            quality = "4K" if parsed["too_big_res"] else (f'{parsed["res"]}p' if parsed["res"] else "Якість невідома")
        size = kino.gb(row["size"]) if row["size"] else ""
        label = " · ".join(part for part in (quality, size) if part)
        state = row["state"]
        status = "Обрано" if row["id"] == it["id"] else ("Готово" if state == "ready" else
                                                        "Завантажується" if state == "downloading" else "Готується")
        # Номер допомагає розрізнити релізи з однаковою якістю та розміром.
        caption = f"Версія {index}: {label}"
        title = f' title="{esc(release)}"' if release else ""
        if row["id"] == it["id"]:
            result.append(f'<span class="kn-version kn-version-current" aria-current="page"{title}>'
                          f'{esc(caption)} <small>{status}</small></span>')
        else:
            # ?exact=1 — цю версію вибрали самі: повільному шляху її не підмінятимуть (kinoweb.kino_film)
            href = f'/kino/{row["id"]}?exact=1' if state == "ready" else f'/kino/manage/{row["id"]}'
            ready = ' class="kn-vready"' if state == "ready" else ""    # на ТВ «Готово» не показуємо — місця в банері мало
            result.append(f'<a class="kn-version kn-btn kn-ghost" href="{href}"{title}>'
                          f'{esc(caption)} <small{ready}>{status}</small></a>')
    # Підказка потрібна, лише коли є версії, що не діляться кімнатою (різна тривалість)
    ready_ = [r for r in variants if r["state"] == "ready"]
    room = {r["id"] for r in kino_engine.version_group(core.db, ready_[0])} if ready_ else set()
    hint = "<p>Для спільного перегляду оберіть однакову версію.</p>" if any(r["id"] not in room for r in ready_) else ""
    return ('<nav class="kn-versions" aria-label="Версії фільму"><span class="kn-versions-title">Версія фільму</span>'
            f'<div class="kn-version-list">{"".join(result)}</div>{hint}</nav>')


def _series_variants(it) -> tuple[list, bool]:
    """Готові релізи того самого серіалу з підписами, як на сторінці серіалу: [(запис, «Сезон N» чи «Версія N»)],
    і чи це сезони."""
    if it["kind"] != "series" or not series_key(it):
        return [], False
    key = series_key(it)
    own_ids, own_years = {it["tmdb_id"]} - {None}, {_title_year(it)} - {None}
    rows = [r for r in core.db.q("SELECT * FROM kino_items WHERE guild_id=? AND kind='series' AND state='ready' ORDER BY id",
                                 (it["guild_id"],))
            if series_key(r) == key and same_series(own_ids, own_years, r)]
    by_group = {kino_engine.group_key(it): it} if it["state"] == "ready" else {}
    records: dict = {}
    for r in rows:
        by_group.setdefault(kino_engine.group_key(r), r)
        records.setdefault(kino_engine.group_key(r), []).append(r)
    seasons = {g: release_seasons(records.get(g) or [r]) for g, r in by_group.items()}
    order = sorted(by_group, key=lambda g: (seasons[g] or [99], by_group[g]["id"]))
    by_season = all(seasons.values()) and sum(map(len, seasons.values())) == len({n for s in seasons.values() for n in s})
    return [(by_group[g], seasons_label(seasons[g]) if by_season else f"Версія {n}") for n, g in enumerate(order, 1)], by_season


def series_parts(it) -> str:
    """Інші готові записи цього ж серіалу (сезони, релізи) — щоб з однієї картки каталогу дійти до всіх."""
    parts, by_season = _series_variants(it)
    if len(parts) < 2:
        return ""
    links = []
    for r, label in parts:
        title = f' title="{esc(r["release"])}"' if r["release"] else ""
        if r["id"] == it["id"]:
            links.append(f'<span class="kn-version kn-version-current" aria-current="page"{title}>{esc(label)}</span>')
        else:
            links.append(f'<a class="kn-version kn-btn kn-ghost" href="/kino/{r["id"]}"{title}>{esc(label)}</a>')
    return ('<nav class="kn-versions" aria-label="Сезони серіалу"><span class="kn-versions-title">'
            f'{"Сезони" if by_season else "Інші версії"}</span><div class="kn-version-list">{"".join(links)}</div></nav>')


# ─── Видалення: один реліз чи все ──────────────────────────────────────────

_REL_STATUS = {"meta": "Беру список файлів", "choosing": "Чекає вибору серій", "downloading": "Завантажується",
               "processing": "Готується", "error": "Помилка"}


def _same_title(it, r) -> bool:
    """Чи належить запис r із тієї ж роздачі до назви it. Фільм — лише той самий фільм: у збірці з однієї роздачі
    бувають інші, їх не чіпаємо. Серіал — усі серійні записи роздачі (сторінка показує їх разом)."""
    if r["id"] == it["id"]:
        return True
    if r["kind"] != it["kind"]:
        return False
    if it["kind"] == "series":
        return True
    if it["tmdb_id"] and r["tmdb_id"]:
        return r["tmdb_id"] == it["tmdb_id"]
    return r["title"] == it["title"]


def title_releases(it) -> list[dict]:
    """Релізи (роздачі) цієї назви, що ще є в кінозалі. Спершу пронумеровані, як на сторінці фільму, далі решта
    (качається, помилка…). Реліз: id, label, status, current, release, size і rows — УСІ його записи."""
    rows = core.db.q("SELECT * FROM kino_items WHERE guild_id=? AND state!='removed' ORDER BY id", (it["guild_id"],))
    mine = []
    if it["kind"] == "movie" and it["tmdb_id"]:
        mine = [r for r in rows if r["kind"] == "movie" and r["tmdb_id"] == it["tmdb_id"]]
    elif it["kind"] == "series" and series_key(it):
        key, own_ids, own_years = series_key(it), {it["tmdb_id"]} - {None}, {_title_year(it)} - {None}
        mine = [r for r in rows if r["kind"] == "series" and series_key(r) == key and same_series(own_ids, own_years, r)]
        if not own_ids and len({r["tmdb_id"] for r in mine} - {None}) > 1:    # під одною назвою два різні серіали —
            mine = [r for r in mine if not r["tmdb_id"]]                      # чужий не чіпаємо
    current = kino_engine.group_key(it)
    keys = {current} | {kino_engine.group_key(r) for r in mine}
    groups: dict = {}                                                         # у порядку найстаршого запису
    for r in rows:
        if kino_engine.group_key(r) in keys and _same_title(it, r):
            groups.setdefault(kino_engine.group_key(r), []).append(r)
    pairs = (_series_variants(it)[0] if it["kind"] == "series"
             else [(r, f"Версія {n}") for n, r in enumerate(_film_variants(it), 1)])
    numbered = {kino_engine.group_key(r): (r, name) for r, name in pairs}
    out = []
    for k in [*(k for k in numbered if k in groups), *(k for k in groups if k not in numbered)]:
        recs = groups[k]
        rep, number = numbered.get(k) or (next((r for r in recs if r["state"] == "ready"), None)
                                          or next((r for r in recs if r["state"] != "error"), recs[0]), "")
        if len(pairs) < 2 or not number.startswith("Версія"):   # номер — лише той, що є на сторінці фільму
            number = ""
        seasons = seasons_label(release_seasons(recs)) if rep["kind"] == "series" else ""   # усі записи, не лише готові
        name = " · ".join(x for x in (number, seasons) if x)
        size = (sum(r["size"] or 0 for r in recs if r["state"] != "error") if rep["kind"] == "series" else 0) or rep["size"] or 0
        tail = " · ".join(x for x in (K.version_quality(rep), kino.gb(size) if size else "") if x)
        status = _REL_STATUS.get(rep["state"], "")
        if rep["kind"] == "series" and rep["state"] == "ready" and any(r["state"] in kino_engine.ACTIVE for r in recs):
            status = "Докачуються серії"
        out.append({"id": rep["id"], "label": f"{name}: {tail}" if name else tail, "status": status,
                    "desc": " · ".join(x for x in (seasons, tail) if x),     # без номера: після видалення вони зсуваються
                    "current": k == current and it["state"] != "removed", "release": rep["release"] or "",
                    "size": size, "rows": recs})
    return out


def _may_delete(rel: dict) -> bool:
    return all(K.can_delete(K.VIEWER.get(), x) for x in rel["rows"])


def _release_home(releases: list, iid: int) -> str:
    """Куди вести: на відкриту сторінку, якщо її запис лишився, інакше на інший реліз; нічого не лишилось — /kino."""
    rows = [x for r in releases for x in r["rows"]]
    ready = [x for x in rows if x["state"] == "ready"]
    pool = ready or rows
    if not pool:
        return "/kino"
    x = next((x for x in pool if x["id"] == iid), pool[0])
    return f"/kino/{x['id']}" if ready else f"/kino/manage/{x['id']}"


def _plain_title(it) -> str:
    """Назва без «(Сезон 3)»: у перепитуванні вона не має звужувати те, що насправді зітреться."""
    title = it["title"] or ""
    if it["kind"] != "series":
        return title
    return re.sub(r"\s*[\(\[][^)\]]*(?:сезон|season)[^)\]]*[\)\]]", "", title, flags=re.I).strip() or title


def delete_confirm(it) -> str:
    """Перепитування для одного запису: назва, а в серіалу — які саме сезони в ньому."""
    seasons = seasons_label(release_seasons([it])) if it["kind"] == "series" else ""
    return f"Видалити «{_plain_title(it)}»{f' ({seasons.lower()})' if seasons else ''} з кінозалу? Файли зітруться."


def _release_form(iid: int, tok: str, what, confirm: str, cls: str, label: str, extra: str = "", aria: str = "") -> str:
    """POST /kino/{iid}/delete; перед відправленням перепитують data-confirm (kino.js, на ТВ — вікно з kino2.js)."""
    named = f' aria-label="{esc(aria)}"' if aria else ""
    return (f'<form method="post" action="/kino/{iid}/delete" class="k-del" data-confirm="{esc(confirm)}">'
            f'<input type="hidden" name="csrf" value="{esc(tok)}"><input type="hidden" name="what" value="{what}">{extra}'
            f'<button type="submit" class="{cls}"{named}>{label}</button></form>')


def delete_entry(it, tok: str) -> str:
    """«Видалити з кінозалу» в «⋯». Кілька релізів — сторінка «Що видалити?». Один реліз з одним записом — як було.
    Один реліз з кількох записів (серіал з докачаними серіями) — прибираємо всі його записи."""
    releases = title_releases(it)
    label = bico("trash") + "Видалити з кінозалу"
    if sum(len(r["rows"]) for r in releases) < 2:
        return K.del_form(it, tok, "/kino", "kn-mi kn-danger", label)
    if len(releases) > 1:
        if not any(_may_delete(r) for r in releases):
            return ""
        return f'<div class="k-del"><a class="kn-mi kn-danger" href="/kino/{it["id"]}/delete">{label}…</a></div>'
    if not _may_delete(releases[0]):
        return ""
    title = _plain_title(it)                      # what=id, не all: додану тим часом версію не зачепить
    confirm = (f"Видалити з кінозалу всі серії «{title}»? Файли зітруться." if it["kind"] == "series"
               else f"Видалити «{title}» з кінозалу? Файли зітруться.")
    return _release_form(it["id"], tok, it["id"], confirm, "kn-mi kn-danger", label)


@app.get("/kino/{iid:int}/delete", response_class=HTMLResponse)
async def kino_delete_pick(request: Request, iid: int):
    """«Що видалити?»: кнопка на кожен реліз і «Видалити все». Звичайні форми, без нового JS."""
    user, deny = await K.kgate(request)
    if deny:
        return deny
    if on_tv():                                   # з телевізора не видаляють: кнопки там сховані
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    it = K.item(iid)
    releases = title_releases(it) if it else []
    if not releases:
        return K.kpage("Не знайшлося", W.empty("Такого фільму вже немає.", "🎞️"), user, status=404)
    tok, title = K.csrf_token(request), _plain_title(it)
    items, allowed = [], []
    for r in releases:
        allowed.append(_may_delete(r))
        button = ""
        if allowed[-1]:
            what = r["label"].replace("Якість невідома", "якість невідома")
            confirm = (f"Видалити з кінозалу лише одну роздачу «{title}» ({what})? Інші лишаться. Файли зітруться."
                       if len(releases) > 1 else f"Видалити «{title}» з кінозалу? Файли зітруться.")
            button = _release_form(iid, tok, r["id"], confirm, "kn-btn kn-ghost kn-danger", bico("trash") + "Видалити",
                                   aria=f"Видалити: {r['label']}")
        items.append(f'<li class="kn-delrow"><div class="kn-deltx"><b>{esc(r["label"])}</b>'
                     + ('<small class="kn-delcur">Зараз відкрито</small>' if r["current"] else "")
                     + (f'<small>{r["status"]}</small>' if r["status"] else "")
                     + (f'<span class="kn-cs">{esc(r["release"])}</span>' if r["release"] else "")
                     + f'</div>{button}</li>')
    every = ""
    if len(releases) > 1 and all(allowed):
        total = sum(r["size"] for r in releases)
        many, size = plural(len(releases), "роздача", "роздачі", "роздач"), kino.gb(total) if total else ""
        seen = ",".join(str(x["id"]) for r in releases for x in r["rows"])
        every = _release_form(
            iid, tok, "all",
            f"Видалити «{title}» з кінозалу повністю — усі {many}{f' ({size})' if size else ''}? Файли зітруться.",
            "kn-btn kn-ghost kn-danger", bico("trash") + f"Видалити все ({many}{f' · {size}' if size else ''})",
            f'<input type="hidden" name="seen" value="{seen}">')
    note = ("" if all(allowed) else f'<p class="kn-hint">{K.NO_DELETE}</p>' if not any(allowed)
            else '<p class="kn-hint">🍿 З роллю Кінолох видалити можна лише додане тобою й ще не готове. '
                 'Решту попроси видалити когось із кіноклубу.</p>')
    if len(releases) > 1:
        note = '<p class="kn-hint">Кожен рядок — окрема роздача.</p>' + note
    head = _head("Що видалити?", esc(title + (f" ({it['year']})" if it["year"] else "")))
    home = _release_home(releases, iid)
    back, cancel = f'<a class="kn-back kn-inline" href="{home}">‹ {esc(title)}</a>', ""
    if on_tv():                                        # пульт: кнопка під списком, як і була
        back, cancel = "", f'<a class="kn-btn kn-ghost" href="{home}">Скасувати</a>'
    body = (K.take_flash(request) + back + head + note + f'<ul class="kn-dellist">{"".join(items)}</ul>'
            f'<div class="kn-delacts">{every}{cancel}</div>')
    return K.kpage("Що видалити?", body, user)


@app.post("/kino/{iid:int}/delete")
async def kino_delete_releases(request: Request, iid: int):
    """what=all або id запису з релізу. Релізи рахуємо наново з iid — видаляємо лише записи з цього списку.
    «Все» — лише коли з часу відкриття сторінки не додали нової роздачі (seen — записи, які на ній були)."""
    user, deny = await K.kgate(request)
    if deny:
        return deny
    form = await K.post_form(request)
    it = K.item(iid)
    if not it:
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    chooser = f"/kino/{iid}/delete"
    if form is None:
        K.flash(request, "Не вдалося видалити — онови сторінку й спробуй ще раз.")
        return RedirectResponse(chooser, status_code=303)
    releases = title_releases(it)
    what = (form.get("what") or [""])[0]
    picked = releases if what == "all" else [r for r in releases if any(str(x["id"]) == what for x in r["rows"])]
    if not picked:
        K.flash(request, "Цю роздачу вже прибрали.")
        return RedirectResponse(chooser if releases else "/kino", status_code=303)
    if what == "all":
        seen = set((form.get("seen") or [""])[0].split(","))
        if any(all(str(x["id"]) not in seen for x in r["rows"]) for r in releases):
            K.flash(request, "Тим часом додали ще одну роздачу — перевір список і натисни ще раз.")
            return RedirectResponse(chooser, status_code=303)
    if not all(_may_delete(r) for r in picked):
        K.flash(request, K.NO_DELETE)
        return RedirectResponse(_release_home(releases, iid), status_code=303)
    down: set = set()                                  # qBittorrent чи воркер мовчить — чекаємо його лише раз на все
    for r in picked:
        for x in r["rows"]:
            await K.drop_item(user["id"], x["id"], down)
    title = _plain_title(it)
    if len(releases) < 2:
        K.flash(request, f"🗑️ Видалено: {title}")
    elif what == "all":
        K.flash(request, f"🗑️ Видалено «{title}» повністю — {plural(len(picked), 'роздача', 'роздачі', 'роздач')}.")
    else:
        K.flash(request, f"🗑️ Видалено одну роздачу «{title}» ({picked[0]['desc']}). Інші лишилися.")
    after = "/kino" if what == "all" else _release_home(title_releases(K.item(iid)), iid)
    return RedirectResponse(after, status_code=303)


def series_tracking(it, tok: str = "") -> str:
    """Джерело та останній результат автоматичного пошуку серій."""
    alternative = '/kino/manage?' + urlencode({"q": it["title"] or it["release"] or ""})
    active = next((x for x in reversed(kino_engine.group_items(core.db, it, states=kino_auto_state.LIBRARY_STATES))
                   if x["auto_new"]), None)
    if not active:
        return ('<section class="kn-sec"><h2>Нові серії</h2><p class="kn-hint">Автоскачування вимкнено. '
                'Увімкнути можна в меню «⋯» угорі.</p>'
                f'<a class="kn-btn kn-ghost" href="{esc(alternative)}">Пошукати інші роздачі</a></section>')
    src = active["src"] or ""
    tid = kino.toloka_id(src)
    source = (f'<a class="kn-ext" href="https://toloka.to/t{tid}" target="_blank" rel="noopener noreferrer">'
              f'{esc(active["release"] or "Роздача на Толоці")} ↗</a>') if tid else esc(active["release"] or "Джерело невідоме")
    try:
        voices = json.loads(active["voices"] or "[]")
        if not isinstance(voices, list):
            voices = []
    except (TypeError, ValueError):
        voices = []
    voice = kino.voices_text([v for v in voices if isinstance(v, str)]) or "не вказано"
    check = kino_auto_state.read(core.db, active["id"], src)
    if check:
        checked = (time.strftime("%d.%m.%Y о %H:%M", time.localtime(check["checked_at"]))
                   if check["checked_at"] else "ще не було")
        statuses = {"unchanged": "Назва роздачі не змінилася", "checking": "Перевіряю файли роздачі",
                    "same_torrent": "Роздача ще не оновилася", "no_new": "Нових серій не знайдено",
                    "have_all": "Усі серії з назви роздачі вже є",
                    "found": "Знайдено нові серії", "started": "Нові серії поставлено на завантаження",
                    "no_space": "Знайдено нові серії, але бракує місця — спробую ще раз",
                    "error": "Не вдалося перевірити список серій"}
        status = statuses.get(check["status"], "Результат уточнюється")
        eps = check.get("episodes")
        episodes = ", ".join(str(e) for e in eps if isinstance(e, str)) if isinstance(eps, list) else ""
        check_label = "Остання успішна перевірка" if check["status"] == "error" else "Остання перевірка"
        last = f'<p><b>{check_label}:</b> {esc(checked)} · {esc(status)}'
        if episodes:
            last += f' · {esc(episodes)}'
        last += '</p>'
        if check["status"] == "refused":
            last = ('<p role="status"><b>Остання перевірка:</b> Толока поки не віддає файл роздачі, тому невідомо, чи є нова серія. '
                    'Спробую ще раз пізніше.</p>')
    else:
        last = '<p><b>Остання перевірка:</b> даних поки немає.</p>'
    gk = kino_engine.group_key(it)
    tried = kino_auto_state.last_try(core.db, gk)
    if tried and tried["ts"] > ((check or {}).get("checked_at") or 0):          # спроба за кнопкою без нового результату: не мовчимо
        when = time.strftime("%d.%m.%Y о %H:%M", time.localtime(tried["ts"]))
        why = {"skipped": "серіал докачувався, перевірку пропущено", "error": "не вдалося перевірити, спробуй пізніше"}.get(tried["outcome"])
        if why:
            last += f'<p><b>Остання спроба:</b> {esc(when)} · {why}</p>'
    if kino_auto_state.request_pending(core.db, gk):                           # запит із сайту ще не оброблено ботом
        now_btn = ('<p class="kn-hint" role="status">⏳ Бот перевіряє Толоку. Онови сторінку за хвилину: '
                   'результат зʼявиться тут, у «Нових серіях».</p>')
    else:
        now_btn = (f'<form method="post" action="/kino/{it["id"]}/auto/now" class="kn-f"><input type="hidden" name="csrf" value="{esc(tok)}">'
                   '<button type="submit" class="kn-btn kn-ghost">Перевірити нові серії зараз</button></form>')
    return (f'<section class="kn-sec"><h2>Нові серії</h2><p>Автоскачування увімкнено · перевірка приблизно раз на 2 години.</p>'
            f'<p><b>Відстежуємо:</b> {source}</p><p><b>Озвучення за описом роздачі:</b> {esc(voice)}</p>'
            f'{last}<p class="kn-hint">Бот стежить за цією роздачею. Інші озвучення автоматично не обираються.</p>'
            f'<div class="kn-autoacts">{now_btn}<a class="kn-btn kn-ghost" href="{esc(alternative)}">Пошукати інші роздачі</a></div></section>')


def film_page(request: Request, it, *, name: str, tm: dict | None, f: dict, n: int, sub: list, player: str, ep_html: str,
              eps: str, qual: str, who: str, rate: str, next_card: str, resume: float, color: str, extra: str,
              hold: bool, note: str, next_href: str, every: list, franchise: str = "", air: dict | None = None) -> str:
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
    tv = on_tv()
    sw = not app_ua(request)[0]      # «Разом/Сам(-а)» лише на сайті: у програмі грає рідний плеєр зі своїм вибором
    play_label = (f"Продовжити {ep}з {K.fmt_time(resume)}" if resume > 60
                  else f"Дивитись{'' if sw else ' разом'}{' · ' + ep[:-3] if ep else ''}")
    room = K.rooms.get((K.primary_id(iid, n), n)) if tv else None
    if tv and room is not None and list(room.peers.values()):        # ТВ (макет 05): одна головна дія, підпис — за станом
        play_label = f"Приєднатися · {ep}{K.fmt_time(room.now_pos())}" if not series else             f"Приєднатися · {ep[:-3]}, {K.fmt_time(room.now_pos())}"
    elif tv:
        play_label = f"Продовжити {ep}з {K.fmt_time(resume)}" if resume > 60 else "Дивитись"
    nxt = ""
    if next_href and not tv:                           # на ТВ «Наступна серія ›» окремою кнопкою нема: вона перша в «Серіях»
        nx_lbl = "Наступна серія ›" if series else "Далі ›"
        nxt = f'<a class="kn-btn kn-ghost kn-nxt" href="{esc(next_href)}">{nx_lbl}</a>'
    auto = ""
    if series:
        on = any(x["auto_new"] for x in kino_engine.group_items(core.db, it, states=("ready", "downloading", "processing")))
        auto = (f'<form method="post" action="/kino/{iid}/auto" class="kn-f"><input type="hidden" name="csrf" value="{esc(tok)}">'
                f'<input type="hidden" name="on" value="{0 if on else 1}"><button type="submit" class="kn-mi" aria-pressed="{"true" if on else "false"}">'
                f'{bico("boxon" if on else "box")}Нові серії — качати самі</button></form>')
    later = kinofun.later_button(uid, it, tok).replace('class="card k-latercard"', 'class="kn-later"')
    if tv:                                             # ТВ: «Прибрати з мого списку», коли вже там; без «Мій список →» і без VLC
        in_fav = bool(kinorecs.later_find(core.db, uid, kinorecs.later_key(iid, None, None), it["kind"], it["tmdb_id"]))
        later = re.sub(r'<a class="muted small" href="/kino/fav">[^<]*</a>', "", later)
        if in_fav:
            later = later.replace(bico("check") + "<span>У моєму списку</span>", bico("x") + "<span>Прибрати з мого списку</span>")
    menu = ((f'<a class="kn-mi" href="/kino/vlc/{iid}/{n}.m3u" download="{esc(K.safe_name(name))}.m3u">{bico("app")}Відкрити у VLC</a>' if not tv else "")
            + later
            + auto
            + (f'<a class="kn-mi" href="/kino/seed/{esc(it["hash"])}">{bico("seed")}Сторінка роздачі</a>' if hold else "")
            + (f'<a class="kn-mi" href="/kino/{iid}/releases">{bico("search")}Інші роздачі</a>' if not series else "")
            + f'<a class="kn-mi" href="/kino/quality">{bico("help")}Що означає якість</a>'
            + REPORT_BTN
            + delete_entry(it, tok))
    pill = ('<span class="kn-pill kn-pills2">🌱 Ще й на роздачі</span>' if hold else "")
    if tv:                                             # ТВ: банер як був (без змін)
        year = f" ({it['year']})" if it["year"] else ""
        facts = ((kinotmdb.facts(tm) if tm else "") + '<p class="kn-facts">'
                 + " · ".join(([str(it["year"])] if it["year"] else []) + list(sub)) + '</p>')
        h1 = esc(name[:-len(year)] if year and name.endswith(year) else name)
    else:                                              # сайт: «2014 · ★ 7,8 · 16+ · жанри · 2 год 16 хв», тихо «1080p · IMDb ↗ · TMDB ↗»; гасло — у «Про фільм»
        facts = kinotmdb.facts_film(tm, sub[:2 if series else 1], year=int(it["year"]) if it["year"] else None,
                                    seconds=f.get("duration") or 0, nobreak=True)
        h1 = esc(name[:-len(f" ({it['year']})")] if it["year"] and name.endswith(f" ({it['year']})") else name)
    airpill = f'<div class="kn-airpill">Нова серія {air["when"]}</div>' if air else ""
    hero = (f'<div class="kn-fhero{"" if img else " kn-noimg"}" id="khero" data-tint="{esc(color)}">{img}<div class="kn-hshade"></div>'
            f'<a class="kn-back" href="/kino"{" tabindex=-1" if tv else ""}>‹ Афіша</a>'
            f'<div class="kn-htx">{pill}<h1>{h1}</h1><div class="kn-ffacts">{facts}{director_line(tm, series, toloka_director(it))}</div>'
            + (f'<p class="kn-ov">{esc(it["overview"])}</p>' if it["overview"] else "")
            + film_versions(it) + series_parts(it) + (mode_switch() if sw else "") + airpill
            + f'<div class="kn-acts{" kn-has-nxt" if nxt else ""}"><button type="button" class="kn-btn kn-pri" id="knplay">{bico("play")}{play_label}</button>{nxt}'
            f'<details class="kn-dots"><summary class="kn-btn kn-ghost kn-round" aria-label="Ще дії">⋯</summary>'
            f'<div class="kn-menu" role="menu">{menu}</div></details></div></div></div>')
    stage = (f'<section class="kn-stage" id="knstage">{hero}'
             f'<div class="kn-pl" id="knpl"><button type="button" class="kn-btn kn-ghost kn-quiet kn-plx" id="knplx">‹ До опису</button>'
             f'{player}</div></section>')
    n_who = who.count("<li>")
    tabs = []
    panes = []
    if series or eps:
        tabs.append(("eps", "Серії"))
        if tv:                                         # пульт спойлер не розкриє, тож невидиму серію просто не описуємо
            ep_html = _tvtext(re.sub(r'<details class="k-spoil"><summary>.*?</details>',
                                     '<p class="kn-cs">Опис серії приховано, щоб без спойлерів.</p>', ep_html, flags=re.S))
        panes.append(("eps", next_card + ep_html + eps + (series_tracking(it, tok) if series else "")))
    added = f'{esc(W.dirs.name(it["added_by"]))}' + (
        ", " + kinotmdb.date_ua(time.strftime("%Y-%m-%d", time.localtime(it["ts"]))) if it["ts"] else "")
    ours = {(r["kind"], r["tmdb_id"]): r["id"] for r in core.db.q(
        "SELECT id, tmdb_id, COALESCE(kind,'movie') AS kind FROM kino_items WHERE guild_id=? AND state='ready' AND tmdb_id IS NOT NULL", (it["guild_id"],))}
    iso = {c_[0]: c_[1] for c_ in (tm or {}).get("countries") or []}
    orig = (tm or {}).get("original") or ""
    about = (about_block(it["overview"] or "", (tm or {}).get("tagline"), [     # вік і якість уже в банері — тут не повторюємо
                ("Оригінальна назва", esc(orig) if orig and orig != it["title"] else ""),
                ("Країна", esc(", ".join(COUNTRY.get(c_, n_) for c_, n_ in iso.items()))),
                ("Додано", added)])
             + rate + kinotmdb.trailer(tm) + (cast_section(tm.get("cast") or [], series, tm.get("id") or it["tmdb_id"]) if tm else "")
             + similar_section((tm or {}).get("similar") or [], ours, series))
    qual_h = qual or '<p class="kn-hint">Даних про якість ще нема.</p>'
    if not tv and not series:                          # ТВ: вкладка — лише текст; туди «Інші роздачі» ведуть із «⋯»
        qual_h += f'<p><a class="kn-btn kn-ghost" href="/kino/{iid}/releases">Інші роздачі</a></p>'
    log_html, _ = roomlog_html(K.primary_id(iid, n), n)
    if tv:                                             # ТВ: вкладки — лише текст, гортається вся сторінка
        about = _tvflow(_tvtext((f'<p class="kn-lead">{esc(it["overview"])}</p>' if it["overview"] else "")
                                + extra + f'<p class="kn-cs">Додав(-ла) {esc(W.dirs.name(it["added_by"]))}</p>'))
        about += similar_section((tm or {}).get("similar") or [], ours, series)   # картками поза текстом: їх можна вибрати пультом
        qual_h, who, log_html = (_tvflow(_tvtext(qual_h)), _tvflow(_tvtext(who)),
                                 _tvflow(_tvtext(log_html)))
    tabs.append(("about", "Про серіал" if series else "Про фільм"))
    panes.append(("about", about))
    tabs.append(("quality", "Якість"))
    panes.append(("quality", qual_h))
    tabs.append(("who", f"Хто дивився{' · ' + str(n_who) if n_who else ''}"))
    panes.append(("who", who))
    tabs.append(("log", "Журнал"))
    panes.append(("log", log_html))
    tab_html = ('<nav class="kn-tabs" role="tablist" aria-label="Розділи сторінки">' + "".join(
        f'<button type="button" role="tab" class="kn-tab" data-tab="{k}" id="kntab-{k}" aria-controls="knpane-{k}">{v}</button>'
        for k, v in tabs) + '</nav>')
    pane_html = calm("".join(f'<section class="kn-pane" role="tabpanel" id="knpane-{k}" data-pane="{k}" aria-labelledby="kntab-{k}">'
                             f'{v}</section>' for k, v in panes), bd)
    page = f'{stage}{franchise}{tab_html}<div class="kn-panes kn-u">{pane_html}</div>'
    if not tv:                                         # мітка для стилів сторінки фільму (три розміри тексту, без плашок) — лише сайт
        page = f'<div class="kn-film">{page}</div>'
    return f'{K.take_flash(request)}{note}{page}{report_dialog(name + (" · " + html.unescape(sub[0]) if series and sub else ""))}'


# ─── Що подивитись (поради) ─────────────────────────────────────────────────

def _rec_card(kind: str, tid: int, title: str, year, poster, rating, because: list, rel) -> str:
    hit = kino_imdb.lookup([(kind, tid)]).get((kind, tid))
    mark = f"TMDB\u00a0{str(rating).replace('.', ',')}" if rating else ""
    if hit:
        mark = f'<span role="img" aria-label="Оцінка IMDb {_num(hit[0])}">IMDb\u00a0{_num(hit[0])}</span>'
    it = {"id": tid, "title": title, "year": year, "poster": poster}
    sub = " · ".join(b for b in (str(year or ""), "серіал" if kind == "series" else "",
                                 "є з українською" if rel else "") if b)
    extra = (f'<span class="kn-why">бо: {esc(", ".join(because[:2]))}</span>' if because else "")
    return card(f"/kino/t/{kind}/{tid}", it, mark, sub, extra)


async def recs(request: Request, user: dict):
    if not on_tv():                                    # сайт: «Що подивитись» — вкладка «Улюбленого» (бот шле /kino/recs — лишається)
        return RedirectResponse("/kino/fav?t=recs", status_code=303)
    return K.kpage("Що подивитись", await recs_body(request, user), user)


async def recs_body(request: Request, user: dict) -> str:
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
    if not on_tv():                                    # сайт: «Рулетка» — рядком першою (вона крутить «Усіх»)
        full = bool(kinofun.roulette_pool(uid))
        parts.append(f'<a class="kn-catall" href="/kino/fav?t=all{"#kroll" if full else ""}"><span class="kn-cai">' + ico(I["dice"]) + '</span><span class="kn-cat">'
                     '<b>Рулетка</b><small>' + ("випадковий фільм із тих, на які вже є роздача" if full
                                                else "запрацює, коли в «Усіх» буде фільм із роздачею")
                     + '</small></span><span class="kn-cag" aria-hidden="true">›</span></a>')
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
    return "".join(parts)


# ─── Історія: по днях, «Моя / Усіх», «Продовжити» ──────────────────────────

def _hsecs(r) -> float:
    return max(0.0, min(r["pos"] or 0, r["dur"] or 0))


def _hdone(r) -> bool:
    return K.is_done(r["pos"], r["dur"])


def _hh(sec: float) -> str:
    """«61 год» / «45 хв» — для чипів і підсумків на ТВ."""
    return f"{int(sec // 3600)} год" if sec >= 3600 else f"{int(sec // 60)} хв"


def _history_tv(rows: list, who_f: str, uid: int, pills: str) -> str:
    """Історія для пульта (макети tv/04-history*): кожен запис — ОДНЕ посилання (інакше пульт застряє або перестрибує),
    заголовки днів, підсумки й чипи — без фокуса. Прибрані фільми — теж посилання (пошук за назвою)."""
    head = (f'<header class="kn-h"><h1>Історія</h1><span class="kn-hs">що дивились і скільки</span>'
            f'<span class="kn-sp"></span>{pills}</header>')
    if not rows:
        more = "" if who_f == "all" else '<a class="kn-btn kn-ghost" href="/kino/history?who=all">Що дивились інші</a>'
        txt = ("Тут з’являтиметься все, що ти почав дивитись, — з кнопкою «Продовжити» з того ж місця." if who_f == "me"
               else "Тут з’являтиметься все, що дивляться в кінозалі.")
        return (head + f'<div class="kn-empty"><span class="kn-eic">{ico(I["hist"], 34)}</span><h2>Історія поки порожня</h2>'
                f'<p>{txt}</p><div class="kn-eact"><a class="kn-btn kn-pri" href="/kino/catalog" data-start>'
                f'Обрати, що подивитись</a>{more}</div></div>')
    total = sum(_hsecs(r) for r in rows)
    eps_done = {(r["item_id"], r["n"]) for r in rows if _hdone(r)}
    titles = {r["title"] for r in rows}
    people: dict = {}
    for r in rows:
        p = people.setdefault(r["uid"], {"secs": 0.0, "done": 0, "last": 0})
        p["secs"] += _hsecs(r)
        p["done"] += _hdone(r)
        p["last"] = max(p["last"], r["ts"])
    kv = (f'<div class="kn-kv kn-rkv"><span><small>Час перегляду{"" if who_f == "me" else " разом"}</small>{_hh(total)}</span>'
          f'<span><small>Переглянуто</small>{len(eps_done)}</span>'
          f'<span><small>Різних назв</small>{len(titles)}</span>'
          + (f'<span><small>Глядачів</small>{len(people)}</span>' if who_f == "all" else "") + '</div>')
    parts = [head, kv]
    if who_f == "all":                                 # чипи замість таблиці-розкривачки: це лише інформація, фокус не потрібен
        top = sorted(people.items(), key=lambda kv_: -kv_[1]["secs"])
        chips = [f'<span class="kn-chip">{esc(W.dirs.name(u))} · {_hh(p["secs"])}</span>' for u, p in top[:6]]
        if len(top) > 6:
            chips.append(f'<span class="kn-chip">ще {len(top) - 6} · {_hh(sum(p["secs"] for _, p in top[6:]))}</span>')
        parts.append(f'<div class="kn-chips" aria-label="Хто скільки дивився">{"".join(chips)}</div>')
    days: dict = {}
    for r in rows:
        day = W.when(r["ts"], "%Y-%m-%d")
        g = days.setdefault(day, {}).setdefault((r["item_id"], r["n"]), {"r": r, "who": []})
        g["who"].append(r)
    today = dt.datetime.now(core.TZ).date()
    full: dict = {}                                    # iid → повний запис (версії фільму, серії для «Далі»)
    first = True
    ridx = 0
    for day in sorted(days, reverse=True)[:45]:
        d = dt.datetime.strptime(day, "%Y-%m-%d").date()
        label = "Сьогодні" if d == today else "Учора" if (today - d).days == 1 else f"{d.day} {MONTHS[d.month - 1]}"
        day_secs = sum(_hsecs(x) for g in days[day].values() for x in g["who"])
        items = []
        for (iid, n), g in sorted(days[day].items(), key=lambda kv_: -max(x["ts"] for x in kv_[1]["who"])):
            r = g["r"]
            f = next((x for x in K.meta_of(r).get("files", []) if x["n"] == n), {"src": ""})
            title = esc(r["title"])
            if r["kind"] == "series":
                nm = _ep_name(r, f)
                title += f" · {esc(K.ep_label(f, n))}" + (f" «{esc(nm)}»" if nm else "")
            ready = r["state"] == "ready"
            mine = next((x for x in g["who"] if x["uid"] == uid), None)
            pct = int(100 * min(1.0, (mine["pos"] or 0) / mine["dur"])) if mine and mine["dur"] else 0
            href, play, act, cls, icon = f"/kino/{iid}?n={n}", "", "Ще раз", "", ""
            if not ready:                              # прибрали з кінозалу: OK → пошук за назвою (можна додати знову)
                href, play, act, cls = "/kino/find?" + urlencode({"q": r["title"]}), "", "Прибрали", " kn-gone"
            elif mine and not _hdone(mine):
                it = full.get(iid) or full.setdefault(iid, K.item(iid))
                go = K.for_viewer(it)["id"] if it else iid        # повільний шлях: легша версія замість 4K
                href, play = f"/kino/{go}?n={n}", f'data-iid="{go}" data-n="{n}"'
                act, cls = f"з {K.fmt_time(mine['pos'] or 0)}", " kn-go"
                icon = bico("play")
            elif mine and r["kind"] == "series":
                it = full.get(iid) or full.setdefault(iid, K.item(iid))
                nx = K.next_episode(it, n) if it else None
                nit = (K.item(nx[0]) if nx and nx[0] != iid else it) if nx else None
                if nit and nit["state"] == "ready" and not core.db.q(
                        "SELECT 1 FROM kino_watch WHERE uid=? AND item_id=? AND n=? AND pos>60", (uid, nx[0], nx[1])):
                    nf = next((x for x in K.meta_of(nit).get("files", []) if x["n"] == nx[1]), {})
                    href, play = f"/kino/{nx[0]}?n={nx[1]}", f'data-iid="{nx[0]}" data-n="{nx[1]}"'
                    act, cls = "Далі: " + K.ep_label(nf, nx[1]), " kn-go"
            who = sorted(g["who"], key=lambda x: -_hsecs(x))
            lead = who[0]
            sub = f'{"ти" if lead["uid"] == uid else esc(W.dirs.name(lead["uid"]))} · {K.fmt_hours(_hsecs(lead))}'
            if len(who) == 1:
                sub += " ✓ переглянуто" if _hdone(lead) else ""
            else:
                sub += (" ✓" if _hdone(lead) else "") + " · разом: " + ", ".join(
                    "ти" if x["uid"] == uid else esc(W.dirs.name(x["uid"])) for x in who[1:3]) + (
                    f" і ще {len(who) - 3}" if len(who) > 3 else "")
            bar = f'<span class="bar" aria-hidden="true"><i class="w{pct}"></i></span>' if mine and pct and not _hdone(mine) else ""
            ridx += 1
            items.append(f'<a class="kn-hrow{cls}" href="{esc(href)}" data-ri="{ridx}" {play}{" data-start" if first else ""}>'
                         f'{K.poster_html(r, "kn-hpo")}<span class="kn-hrt"><b>{title}</b><span class="kn-hrs">{sub}</span>{bar}</span>'
                         f'<span class="kn-hra">{icon}{esc(act)}</span></a>')
            first = False
        parts.append(f'<section class="kn-sec kn-dsec"><h3 class="kn-day"><b>{label}</b><span>разом {K.fmt_hours(day_secs)}</span></h3>'
                     f'{"".join(items)}</section>')
    parts.append('<p class="kn-end">Це вся історія за 45 днів<br><b>↑</b> — рядок за рядком угору · <b>«Назад»</b> — одразу нагору</p>')
    return "".join(parts)


def _who_seg(cur: str) -> str:
    """Перемикач «Моя | Усіх» для історії (сегмент однакової висоти зі смугою керування)."""
    on = lambda k: ' aria-current="page"' if k == cur else ""
    return (f'<nav class="kn-seg" aria-label="Чия історія"><a href="/kino/history?who=me"{on("me")}>Моя</a>'
            f'<a class="kn-all" href="/kino/history?who=all"{on("all")}>Усіх</a></nav>')


async def history(request: Request, user: dict):
    uid = user["id"]
    who_f = request.query_params.get("who", "me")
    who_f = who_f if who_f in ("me", "all") else "me"
    sql = ("SELECT w.uid, w.item_id, w.n, w.pos, w.dur, w.ts, k.id, k.title, k.year, k.kind, k.meta, k.state, k.poster, k.tmdb_id "
           "FROM kino_watch w JOIN kino_items k ON k.id=w.item_id WHERE k.guild_id=?")
    args: tuple = (W.guild_id(),)
    if who_f == "me":
        sql += " AND w.uid=?"
        args += (uid,)
    if on_tv():                                        # ТВ показує 45 днів — решту з БД не тягнемо
        sql += " AND w.ts>?"
        args += (time.time() - 46 * 86400,)
    rows = core.db.q(sql + " ORDER BY w.ts DESC", args)
    pills = _who_seg(who_f)
    if on_tv():
        return K.kpage("Історія", _history_tv(rows, who_f, uid, pills), user)

    def secs(r) -> float:
        return max(0.0, min(r["pos"] or 0, r["dur"] or 0))

    def done(r) -> bool:
        return K.is_done(r["pos"], r["dur"])

    head = _head("Історія", "що дивились і скільки часу")
    if not rows:
        return K.kpage("Історія", head + f'<div class="kn-bar">{pills}</div>'
                       + '<p class="muted">Ще нічого не дивились — саме час почати.</p>'
                       + '<p><a class="kn-btn kn-pri" href="/kino/catalog">Відкрити каталог</a></p>', user)
    total = sum(secs(r) for r in rows)
    eps_done = {(r["item_id"], r["n"]) for r in rows if done(r)}
    titles = {r["title"] for r in rows}
    people: dict = {}
    for r in rows:
        p = people.setdefault(r["uid"], {"secs": 0.0, "done": 0, "last": 0})
        p["secs"] += secs(r)
        p["done"] += done(r)
        p["last"] = max(p["last"], r["ts"])
    kv = (f'<div class="kn-kv kn-rkv"><span><small>Час перегляду{"" if who_f == "me" else " разом"}</small>{K.fmt_hours(total)}</span>'
          f'<span><small>Переглянуто</small>{plural(len(eps_done), "серія чи фільм", "серії чи фільми", "серій і фільмів")}</span>'
          f'<span><small>Різних назв</small>{len(titles)}</span>'
          + (f'<span><small>Глядачів</small>{len(people)}</span>' if who_f == "all" else "") + '</div>')
    parts = [head, f'<div class="kn-bar">{pills}</div>', kv]
    if who_f == "all":
        peak = max(p["secs"] for p in people.values()) or 1
        trs = "".join(
            f'<tr><td class="kn-rn">{i}</td><td><b>{esc(W.dirs.name(u))}</b>{W.bar(p["secs"], peak)}</td>'
            f'<td class="kn-num">{K.fmt_hours(p["secs"])}</td><td class="kn-num">{p["done"]}</td>'
            f'<td class="kn-num">{W.when(p["last"])}</td></tr>'
            for i, (u, p) in enumerate(sorted(people.items(), key=lambda kv: -kv[1]["secs"]), 1))
        parts.append('<details class="kn-sec kn-who2"><summary><h2>Хто скільки дивився</h2></summary><div class="kn-tw">'
                     '<table class="kn-tbl"><thead><tr><th scope="col">#</th><th scope="col">Хто</th>'
                     '<th scope="col" class="kn-num">Годин</th><th scope="col" class="kn-num">Переглянуто</th>'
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
                act = (f'<a class="kn-btn kn-pri kn-hgo" href="/kino/{iid}?n={n}">{bico("play")}Продовжити з {K.fmt_time(mine["pos"] or 0)}</a>')
            elif ready:
                act = f'<a class="kn-btn kn-ghost kn-hgo" href="/kino/{iid}?n={n}">Ще раз</a>'
            else:
                act = '<p class="kn-hint kn-hgone">Уже прибрали з кінозалу</p>'
            who = ", ".join(f'{esc(W.dirs.name(x["uid"]))} · {K.fmt_hours(secs(x))}{" ✓" if done(x) else ""}'
                            for x in sorted(g["who"], key=lambda x: -secs(x)))
            together = ""
            if len(g["who"]) > 1:                       # «разом»: наведення / фокус показує, хто саме дивився цю серію
                vs = "".join(f'<span class="kn-vc"><img src="{esc(W.dirs.avatar(x["uid"], 32))}" alt="" width="22" height="22">'
                             f'{esc(W.dirs.name(x["uid"]))}</span>'
                             for x in sorted(g["who"], key=lambda x: -secs(x)))
                together = (f'<span class="kn-pill kn-tg" tabindex="0" aria-label="Дивились разом">👥 разом'
                            f'<span class="kn-vw kn-vwi" role="tooltip">{vs}</span></span>')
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
REPORT_BTN = f'<button type="button" class="kn-mi" data-kn="report">{bico("flag")}Повідомити про проблему</button>'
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
            f'<button type="button" class="kn-btn kn-ghost kn-quiet" id="knrepx">Скасувати</button></div></form></dialog>')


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

def seed_collection(parts: list[dict], lst: list[dict]) -> str:
    """Окремий ряд фільмів колекції; посилання зберігають перевірку доступу."""
    if not parts:
        return ""
    ours = {}
    for row in core.db.q(
        "SELECT id, tmdb_id, state FROM kino_items WHERE guild_id=? AND kind='movie' "
        "AND state IN ('ready','processing','downloading') AND tmdb_id IS NOT NULL "
        "ORDER BY state='ready' DESC, id", (W.guild_id(),)
    ):
        ours.setdefault(row["tmdb_id"], row)
    available = {}
    for seed in lst:
        it, _ = K.seed_item(seed)
        if it["kind"] == "movie" and it["tmdb_id"]:
            available.setdefault(it["tmdb_id"], seed)
    items = []
    for part in parts:
        tid = part["id"]
        row = ours.get(tid)
        seed = available.get(tid)
        if row:
            ready = row["state"] == "ready"
            href = f'/kino/{row["id"]}' if ready else f'/kino/manage/{row["id"]}'
            status = "У кінозалі" if ready else ("Завантажується" if row["state"] == "downloading" else "Готується")
        elif seed:
            href = f'/kino/seed/{seed["hash"]}'
            status = "Роздаємо" if seed.get("progress", 0) >= 1 else "Завантажується"
        else:
            href = f"/kino/t/movie/{tid}"
            status = "Шукати роздачу"
        item = {"id": tid, "title": part["title"], "year": part.get("year"), "poster": part.get("poster")}
        items.append(card(href, item, sub=" · ".join(str(x) for x in (part.get("year"), status) if x)))
    return ('<section class="kn-sec" aria-label="Фільми франшизи"><h2>Інші фільми франшизи</h2>'
            f'<div class="kn-grid">{"".join(items)}</div></section>')


def franchise_block(parts: list[dict], cur_tid: int, lst: list[dict] | None = None) -> str:
    """«Частини» на сторінці фільму: колекція TMDB за виходом, «це 1 з 2, далі …». Кожна частина — або «є в кінозалі»
    (за нашою базою), або «＋ Додати» (на сторінку /kino/t/…, як у «Схоже»). Один рядок = одне посилання (фокус пультом)."""
    if len(parts) < 2 or not any(p["id"] == cur_tid for p in parts):
        return ""
    ours = {}
    for row in core.db.q(
        "SELECT id, tmdb_id, state FROM kino_items WHERE guild_id=? AND COALESCE(kind,'movie')='movie' "
        "AND state IN ('ready','processing','downloading') AND tmdb_id IS NOT NULL "
        "ORDER BY state='ready' DESC, id", (W.guild_id(),)
    ):
        ours.setdefault(row["tmdb_id"], row)
    seeded = {}
    for seed in lst or []:
        it, _ = K.seed_item(seed)
        if it["kind"] == "movie" and it["tmdb_id"]:
            seeded.setdefault(it["tmdb_id"], seed)
    today = dt.date.today().isoformat()
    pos = next(i for i, p in enumerate(parts) if p["id"] == cur_tid)
    nxt = parts[pos + 1] if pos + 1 < len(parts) else None
    lead = f"Частина {pos + 1} з {len(parts)}." + (f" Далі — «{nxt['title']}»." if nxt else "")
    if not nxt:
        lead = f"Частина {pos + 1} з {len(parts)}, остання."
    rows = []
    for p in parts:
        tid = p["id"]
        poster = (f'<span class="kn-part-pw"><img src="{esc(p["poster"])}" alt="" loading="lazy" decoding="async"></span>'
                  if p.get("poster") else '<span class="kn-part-pw" aria-hidden="true"></span>')
        year = str(p["year"]) if p.get("year") else ""
        row, seed = ours.get(tid), seeded.get(tid)
        href, cta, label = "", "", ""
        if tid == cur_tid:
            status = "ця сторінка"
        elif row:
            href = f'/kino/{row["id"]}' if row["state"] == "ready" else f'/kino/manage/{row["id"]}'
            status = {"ready": "є в кінозалі", "downloading": "качається"}.get(row["state"], "обробляється")
        elif seed:
            href = f'/kino/seed/{seed["hash"]}'
            status = "роздаємо" if seed.get("progress", 0) >= 1 else "качається в роздачу"
        elif not p.get("date"):
            status = "дата невідома"
        elif p["date"] > today:
            status = "скоро"
        else:
            href, status = f"/kino/t/movie/{int(tid)}", ""
            cta = '<span class="kn-part-add"><span aria-hidden="true">＋</span> Додати</span>'
            label = f' aria-label="Додати в кінозал: {esc(p["title"])}"'
        sub = " · ".join(x for x in (year, status) if x)
        body = (f'{poster}<span class="kn-part-tx"><b>{esc(p["title"])}</b>'
                f'<small>{esc(sub)}</small></span>{cta}')
        if tid == cur_tid:
            rows.append((tid, f'<li><div class="kn-part kn-part-cur">{body}</div></li>'))
        elif href:
            rows.append((tid, f'<li><a class="kn-part" href="{esc(href)}"{label}>{body}</a></li>'))
        else:
            rows.append((tid, f'<li><div class="kn-part">{body}</div></li>'))
    if on_tv() and len(rows) > 6:                      # ТВ: пульт не проходить десятки рядків — сусіди поточної + «Показати всі»
        near = {i for i in (pos - 1, pos, pos + 1) if 0 <= i < len(rows)}
        shown = "".join(r[1] for i, r in enumerate(rows) if i in near)
        listing = (f'<ul class="kn-parts">{shown}</ul><details class="kn-fr-all"><summary class="kn-btn kn-ghost">'
                   f'Показати всі {len(rows)}</summary><ul class="kn-parts">{"".join(r[1] for r in rows)}</ul></details>')
    else:
        listing = f'<ul class="kn-parts">{"".join(r[1] for r in rows)}</ul>'
    return (f'<section class="kn-sec kn-s2 kn-fr"><h2>Частини</h2>'
            f'<p class="kn-fr-lead">{esc(lead)}</p>{listing}</section>')


def seed_page(request: Request, x: dict, it: dict, lst: list, *, name: str, tm: dict | None, sub: str, until: str, good: bool,
              gone: str, pct: int, player: str, qual: str, extra: str, voices: list, warn4k: str, up: str, vids: list,
              color: str, tok: str, vlc: str, can_drop: bool, collection: list[dict] | None = None,
              collection_pending: bool = False) -> str:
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
    tv = on_tv()
    year = it.get("year")
    h1 = name[:-len(f" ({year})")] if year and name.endswith(f" ({year})") else name
    bits = [] if tm else [esc(v) for v in (tl.get("genre", "").lower(), tl.get("country", ""), tl.get("runtime", "")) if v]
    if tv:                                             # рік — у рядку під назвою, як на сторінці фільму
        facts = kinotmdb.facts(tm) if tm else (f'<p class="k-facts">{" · ".join(bits)}</p>' if bits else "")
        facts += f'<p class="kn-facts">{f"{int(year)} · " if year else ""}{esc(sub)}</p>'
    else:
        facts = kinotmdb.facts_film(tm, bits + [esc(sub)], year=int(year) if year else None)
    temp = ("поки її добре качають з Толоки" if good else f"приблизно до {gone}")
    tip = (f'Роздавач сам узяв це з Толоки й роздає. Дивитись можна одразу; у нас воно {temp}, потім зникне '
           '(а якщо забракне місця — то й раніше). ' + ("Цей фільм уже є в кінозалі — там він назавжди."
                                                        if x.get("iid") else "Хочеш, щоб лишився, — «Забрати назавжди»."))
    if tv:                                             # ТВ: мітка — не кнопка; пояснення — у вкладці «Деталі роздачі»
        pill = f'<span class="kn-pill kn-pseed">🌱 Роздаємо {esc(until)}</span>'
    else:
        pill = (f'<span class="kn-pill kn-pseed">🌱 Роздача · у нас {esc(until)}<span class="kn-q" tabindex="0" '
                f'aria-label="Що таке роздача">?<span role="tooltip">{esc(tip)}</span></span></span>')
    if pct < 100:
        play = f'<span class="kn-btn kn-ghost">{bico("dl")}Качається · {pct}%</span>'
    else:
        play = f'<button type="button" class="kn-btn kn-pri" id="knplay">{bico("play")}{"Дивитись" if tv else "Дивитись разом"}</button>'
    if x.get("iid"):
        keep = f'<a class="kn-btn kn-ghost" href="/kino/{x["iid"]}">{bico("check")}Уже в кінозалі</a>'
    else:
        keep = (f'<form method="post" action="/kino/seed/{esc(h)}" class="kn-f" data-tvconfirm="Забрати цей фільм у кінозал назавжди? '
                f'Воно вже скачане — кінозал лише підготує його до перегляду." data-tvok="Забрати"><input type="hidden" name="csrf" value="{esc(tok)}">'
                '<button class="kn-btn kn-ghost" type="submit">Забрати назавжди</button></form>')
    menu = ""
    if vlc and not tv:
        menu += f'<a class="kn-mi" href="{esc(vlc)}" download="rozdacha.m3u">{bico("app")}Відкрити у VLC (оригінал, 4K, DTS)</a>'
    if x.get("tid") and not tv:
        menu += f'<a class="kn-mi" href="https://toloka.to/t{esc(x["tid"])}" target="_blank" rel="noopener">{bico("link")}Сторінка на Толоці ↗</a>'
    menu += f'<a class="kn-mi" href="/kino/seed/{esc(h)}/releases">{bico("search")}Інші роздачі</a>'
    menu += f'<a class="kn-mi" href="/kino/quality#seedwatch">{bico("help")}Що де працює</a>' + REPORT_BTN
    if can_drop:
        menu += (f'<form method="post" action="/kino/seed/{esc(h)}/drop" class="k-del k-seeddrop" data-confirm="'
                 + ("Прибрати з роздачі? У кінозалі фільм лишиться." if x.get("iid") else "Прибрати з роздачі? Файли зітруться.")
                 + f'"><input type="hidden" name="csrf" value="{esc(tok)}"><button type="submit" class="kn-mi kn-danger">'
                 f'{bico("trash")}Прибрати з роздачі</button></form>')
    hero = (f'<div class="kn-fhero{"" if img else " kn-noimg"}" id="khero" data-tint="{esc(color)}">{img}<div class="kn-hshade"></div>'
            f'<a class="kn-back" href="/kino/seeds"{" tabindex=-1" if tv else ""}>‹ Роздаємо</a>'
            f'<div class="kn-htx">{pill}<h1>{esc(h1)}</h1><div class="kn-ffacts">{facts}'
            f'{director_line(tm, it["kind"] == "series", tl.get("director") or "")}</div>'
            + (f'<p class="kn-ov">{esc(it["overview"])}</p>' if it["overview"] else "")
            + f'<div class="kn-acts">{play}{keep}<details class="kn-dots"><summary class="kn-btn kn-ghost kn-round" '
            f'aria-label="Ще дії">⋯</summary><div class="kn-menu" role="menu">{menu}</div></details></div></div></div>')
    stage = (f'<section class="kn-stage kn-seedst" id="knstage">{hero}<div class="kn-pl" id="knpl">'
             f'<button type="button" class="kn-btn kn-ghost kn-quiet kn-plx" id="knplx">‹ До опису</button>{player}</div></section>')
    variants = K.seed_variants(x, lst)
    if tv:                                             # ТВ: без довгих пояснень і лічильників — лише суть
        details = (f'<div class="kn-kv"><span><small>Стан</small>{"скачано" if pct >= 100 else f"{pct}%"}</span>'
                   f'<span><small>Сідів</small>{x["seeds"]}</span>'
                   f'<span><small>У нас</small>{esc(until)}</span></div>'
                   f'<p class="kn-cs">📦 {esc(x["name"])}</p>')
    else:
      details = (f'<div class="kn-kv"><span><small>Стан</small>{"скачано, роздаємо" if pct >= 100 else f"качається {pct}%"}</span>'
                 f'<span><small>Сідів</small>{x["seeds"]}</span><span><small>Качають</small>{x["leech"]}</span>'
                 f'<span><small>Ми роздали</small>{kino.gb(x["uploaded"])}{esc(up)}</span>'
                 f'<span><small>У нас</small>{esc(until)}</span></div>'
                 + (f'<p>🔥 Добре роздається — тримаємо довше, ніж {kino_engine.SEED_DAYS} днів.</p>' if good else "")
                 + f'<p class="kn-cs">📦 {esc(x["name"])}</p>' + _why())
    cast_tl = f'<p class="kn-cs"><b>У ролях:</b> {esc(tl["cast"])}</p>' if tl.get("cast") and not tm else ""
    if tv:
        about = (f'<p class="kn-lead">{esc(it["overview"])}</p>' if it["overview"] else "") + cast_tl + extra
    else:                                              # опис повністю видно в банері — тут його ховає kino2.js (kn-dup)
        countries = ", ".join(COUNTRY.get(c_[0], c_[1]) for c_ in (tm or {}).get("countries") or [])
        orig = (tm or {}).get("original") or ""
        about = (about_block(it["overview"] or "", (tm or {}).get("tagline"), [
                    ("Оригінальна назва", esc(orig) if orig and orig != it["title"] else ""), ("Країна", esc(countries))])
                 + cast_tl + extra)
    q = (qual + warn4k + (f'<p>🎙 Озвучки: {esc(", ".join(voices[:6]))}</p>' if voices else ""))
    who = K.seed_who(h, vids)
    n_who = who.count("<li>")
    if tv:                                             # ТВ: вкладки — лише текст; «Деталі» — ще й «Статистика роздач ›»
        about, q, who = (_tvflow(_tvtext(about)), _tvflow(_tvtext(q)), _tvflow(_tvtext(who)))
        have = {(r["kind"], r["tmdb_id"]): r["id"] for r in core.db.q(
            "SELECT id, tmdb_id, COALESCE(kind,'movie') AS kind FROM kino_items WHERE guild_id=? AND state='ready' AND tmdb_id IS NOT NULL",
            (W.guild_id(),))}
        about += similar_section((tm or {}).get("similar") or [], have, it["kind"] == "series")   # картками: їх можна вибрати пультом
        details += '<p><a class="kn-btn kn-ghost" href="/kino/rating">Статистика роздач ›</a></p>'
    tabs = [("about", "Про фільм"), ("quality", "Якість"), ("who", f"Хто дивився{' · ' + str(n_who) if n_who else ''}"),
            ("details", "Деталі роздачі")]
    panes = {"about": about, "quality": q, "who": who, "details": details}
    tab_html = ('<nav class="kn-tabs" role="tablist" aria-label="Розділи сторінки">' + "".join(
        f'<button type="button" role="tab" class="kn-tab" data-tab="{k}" id="kntab-{k}" aria-controls="knpane-{k}">{v}</button>'
        for k, v in tabs) + '</nav>')
    pane_html = "".join(f'<section class="kn-pane" role="tabpanel" id="knpane-{k}" data-pane="{k}" aria-labelledby="kntab-{k}">'
                        f'{panes[k]}</section>' for k, _ in tabs)
    pane_html = calm(pane_html)
    franchise = seed_collection(collection or [], lst)
    if collection_pending:
        franchise = f'<div data-seed-collection="{esc(h)}">{franchise}</div>'
    vars_html = f'<div class="kn-vars">{variants}</div>' if variants else ""
    if tv:                                             # ТВ: порядок блоків як був — на ньому тримається навігація пультом
        page = f'{stage}{vars_html}{franchise}{tab_html}<div class="kn-panes">{pane_html}</div>'
    else:                                              # вкладки одразу під шапкою; стилі — як на сторінці фільму
        page = f'<div class="kn-film">{stage}{vars_html}{tab_html}<div class="kn-panes kn-u">{pane_html}</div>{franchise}</div>'
    return f'{K.take_flash(request)}{page}{report_dialog(name + " · роздача")}'
