"""«Хто дивиться» (/kino/net): хто зараз дивиться, як підключений і чи підвисало за 7 днів.

Бачать лише власник сервера й ролі «Бох» та «ГЕЙ БОХ». IP-адрес на сторінці нема. Дані — з kino_netlog: запити відео
(пристрій, шлях) і те, що повідомив сам плеєр (швидкість, запас, підвисання, помилки). Швидкість віддачі, яку
міряє сервер, тут не показуємо: через буфери Funnel вона в рази більша за справжню.

Підключається в кінці kinoweb.py (`import kino_netpage`).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import sqlite3
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse, Response

import kino_netlog as NL
import kinonew as N
import kinoweb as K
import web as W
from web import app, core, esc

DAYS = 7
ROWS = 200                      # найбільше рядків історії на сторінці
LIVE_SECS = 90                  # стільки мовчання — і людина вже не «зараз дивиться»
FRESH_SECS = 90                 # замір плеєра, свіжіший за це, — «зараз»
SKIP_SHORT = 60                 # коротші перегляди без проблем (відкрив і закрив) в історію не беремо
PART_EVERY = 2.0                # с між оновленнями сторінки від однієї людини
_part_last: dict[int, float] = {}

PATHS = {"lan": ("вдома", "home"), "funnel": ("публічне посилання", "pub"), "other": ("невідомо", "")}
LINKS = {"direct": ("Tailscale напряму", "home"), "relay": ("Tailscale через ретранслятор", "relay"),
         "": ("Tailscale, шлях невідомий", "")}
SILENT = ("VLC", "інше")        # ці плеєри нічого нам не повідомляють


def allowed(uid: int) -> bool:
    return bool(uid) and W.dirs.can_see_net(uid)


def connection(path: str, link: str) -> tuple[str, str]:
    """→ (підпис, клас кольору)."""
    if path == "tailscale":
        return LINKS.get(link or "", LINKS[""])
    return PATHS.get(path, PATHS["other"])


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


def mbit(kbit) -> str:
    v = kbit / 1000
    return f"{v:.0f}" if v >= 100 else f"{v:.1f}".replace(".", ",")      # «291», щоб влізло в картку телефона


def secs(s: float) -> str:
    s = int(round(s))
    if s < 60:
        return f"{s} с"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} хв {s} с" if s and m < 10 else f"{m} хв"
    return f"{m // 60} год {m % 60} хв"


def verdict(r: dict) -> tuple[str, bool]:
    """Один рядок про перегляд → (текст, чи були проблеми). r — рядок kino_net."""
    stalls, rec = r.get("stalls") or 0, r.get("reconnects") or 0
    cant, errors = r.get("cant") or 0, r.get("errors") or 0
    film = r.get("film_kbit") or 0
    out = []
    if cant:
        out.append("пристрій не зміг показати відео")
    if stalls:
        t = f"{stalls} {plural(stalls, 'підвисання', 'підвисання', 'підвисань')}"
        if r.get("stall_s"):
            t += f" (разом {secs(r['stall_s'])})"
        out.append(t)
    if rec:
        out.append(f"з'єднання завмирало {rec} {plural(rec, 'раз', 'рази', 'разів')}")
    if errors:
        out.append(f"помилки плеєра: {errors}")
    if out:
        if stalls or rec:
            seen = r.get("player_kbit") or r.get("avg_kbit")
            if seen and film and seen < film:
                out.append(f"швидкість {mbit(seen)} Мбіт/с, а фільму треба {mbit(film)}")
            elif r.get("path") == "tailscale" and r.get("link") == "relay":
                out.append("ішло через ретранслятор")
            elif r.get("path") == "funnel":
                out.append("ішло через публічне посилання")
        return ", ".join(out), True
    if (r.get("client") or "") in SILENT:
        return "цей плеєр нічого не повідомляє", False
    if r.get("avg_kbit") and film and r["avg_kbit"] < film * 1.2:
        return "без підвисань, але швидкість ледь вистачає", False
    if not (r.get("client") or "").startswith("програма") and not (r.get("avg_kbit") or r.get("player_kbit")):
        return "проблем не видно, але даних ще мало", False      # браузер мовчить — не кажемо «усе гаразд»
    return "усе гаразд", False


def _episode(src: str, item: str, n: int, cache: dict) -> str:
    """«Сезон 1 · Серія 2» для серіалів із кінозалу; для решти — порожньо."""
    if src != "k":
        return ""
    key = (item, n)
    if key not in cache:
        label = ""
        try:
            it = K.item(int(item))
            if it and it["kind"] == "series":
                f = next((x for x in K.meta_of(it).get("files", []) if x.get("n") == n), None)
                label = K.ep_label(f, n) if f else ""
        except Exception as e:  # noqa: BLE001 — без номера серії сторінка теж корисна
            core.log.warning("kino net: серія: %s", type(e).__name__)
        cache[key] = label
    return cache[key]


def _device(r: dict) -> str:
    out = r.get("client") or "невідомий пристрій"
    if r.get("ver"):
        out += f" v{r['ver']}"
    if r.get("height"):
        out += f" · {r['height']}p"
    return out


def _row(s) -> dict:
    return dict(zip(NL.COLS, s.row()))


def _metric(name: str, value: str, note: str = "") -> str:
    return (f'<div><dt>{name}</dt><dd>{esc(value)}'
            + (f'<small>{esc(note)}</small>' if note else "") + '</dd></div>')


def _sample(value, at: float, now: float, fmt, app_player: bool, fresh_note: str) -> tuple[str, str]:
    if value is None:
        return "—", "програма каже лише при підвисанні" if app_player else "ще нема даних"
    age = now - at
    if age <= FRESH_SECS:
        return fmt(value), fresh_note
    return fmt(value), f"{secs(age)} тому"


def live_card(s, now: float, cache: dict) -> str:
    r = _row(s)
    label, cls = connection(s.path, s.link_now or s.link())
    text, bad = verdict(r)
    app_player = s.client.startswith("програма")
    film = f"фільму треба {mbit(s.film_kbit)}" if s.film_kbit else ""
    speed = _sample(s.cur_kbit, s.kbit_at, now, lambda v: f"{mbit(v)} Мбіт/с", app_player, film)
    if s.src == "w" and s.cur_kbit is None:
        speed = ("—", "для роздачі в браузері не міряємо")
    buf = _sample(s.cur_buf, s.buf_at, now, secs, app_player, "")
    rec = f"ще перепідключень: {s.reconnects}" if s.reconnects else ""
    what = s.title + (f" · {ep}" if (ep := _episode(s.src, s.item, s.n, cache)) else "")
    return (f'<article class="knet-card{" bad" if bad else ""}">'
            f'<div class="knet-who"><h3>{esc(s.name or str(s.uid))}</h3>'
            f'<span class="knet-chip {cls}">{esc(label)}</span></div>'
            f'<p class="knet-what">{esc(what)}</p>'
            f'<p class="knet-dev">{esc(_device(r))} · дивиться вже {secs(time.time() - s.started)}</p>'
            '<dl class="knet-m">'
            + _metric("Швидкість (оцінка плеєра)", *speed) + _metric("Відео наперед", *buf)
            + _metric("Підвисання", str(s.stalls), f"разом {secs(s.stall_s)}" if s.stall_s else "")
            + _metric("Помилки", str(s.errors + s.cant), rec)
            + f'</dl><p class="knet-v">{esc(text[:1].upper() + text[1:])}</p></article>')


def history(path: str) -> list[dict]:
    """Перегляди за DAYS днів, новіші зверху (лише читає; бази ще нема — порожньо)."""
    if not path or not os.path.isfile(path):
        return []
    c = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(
            "SELECT * FROM kino_net WHERE started >= ? AND (ended - started >= ? OR stalls > 0 OR reconnects > 0 "
            "OR cant > 0) ORDER BY started DESC LIMIT ?",
            (int(time.time()) - DAYS * 86400, SKIP_SHORT, ROWS))]
    finally:
        c.close()


def history_html(rows: list[dict], cache: dict) -> str:
    if not rows:
        return '<p class="knet-empty">За останні 7 днів переглядів нема.</p>'
    out, day = [], None
    today = dt.datetime.now(core.TZ).date()
    bad_count = 0
    for r in rows:
        when = dt.datetime.fromtimestamp(r["started"], core.TZ)
        if when.date() != day:
            if day:
                out.append("</ul>")
            day = when.date()
            ago = (today - day).days
            name = "Сьогодні" if ago == 0 else "Учора" if ago == 1 else f"{day:%d.%m}"
            out.append(f'<h3 class="knet-day">{name}</h3><ul class="knet-list">')
        label, cls = connection(r["path"], r.get("link") or "")
        text, bad = verdict(r)
        bad_count += bad
        ep = _episode(r["src"], r["item"], r["n"], cache)
        what = (r["title"] or r["item"]) + (f" · {ep}" if ep else "")
        meta = f"{_device(r)} · {secs(max(0, r['ended'] - r['started']))}"
        if r.get("avg_kbit"):
            meta += f" · швидкість {mbit(r['avg_kbit'])} Мбіт/с"
        out.append(f'<li class="knet-row{" bad" if bad else ""}"><time>{when:%H:%M}</time>'
                   f'<div class="knet-rb"><div class="knet-who"><b>{esc(r["name"] or str(r["uid"]))}</b>'
                   f'<span class="knet-chip {cls}">{esc(label)}</span></div>'
                   f'<p class="knet-what">{esc(what)}</p><p class="knet-dev">{esc(meta)}</p>'
                   f'<p class="knet-v">{esc(text[:1].upper() + text[1:])}</p></div></li>')
    out.append("</ul>")
    total = len(rows)
    head = (f'<p class="knet-sum">{total} {plural(total, "перегляд", "перегляди", "переглядів")}, '
            f'з проблемами: {bad_count}</p>')
    return head + "".join(out)


async def fragment() -> str:
    """Вміст, що оновлюється: «Зараз дивляться» й історія."""
    await NL.refresh_links()
    now = time.monotonic()
    live = sorted((s for k, s in list(NL.SESSIONS.items())
                   if k[0] != "closed" and (s.active or now - s.seen < LIVE_SECS)),
                  key=lambda s: (s.name.lower(), -s.seen))
    cache: dict = {}
    cards = "".join(live_card(s, now, cache) for s in live)
    try:
        rows = await asyncio.to_thread(history, NL._db["path"])
        ids = {s.sid for s in live}
        past = history_html([r for r in rows if r["sid"] not in ids], cache)
    except sqlite3.Error as e:
        core.log.warning("kino net: історія: %s", type(e).__name__)
        past = '<p class="knet-empty">Історію зараз не вдалося прочитати — спробую ще раз.</p>'
    return ('<div class="knet-body"><section class="kn-sec"><h2>Зараз дивляться</h2>'
            + (f'<div class="knet-live">{cards}</div>' if cards else '<p class="knet-empty">Зараз ніхто не дивиться.</p>')
            + f'</section><section class="kn-sec"><h2>За {DAYS} днів</h2>{past}</section></div>')


@app.get("/kino/net", response_class=HTMLResponse)
async def net_page(request: Request, part: int = 0):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    uid = int(user["id"])
    if not allowed(uid):
        return K.kpage("Немає доступу", N._head("Хто дивиться")
                       + '<p class="muted">Ця сторінка лише для власника й ролей «Бох» та «ГЕЙ БОХ».</p>', user, status=403)
    if part:
        now = time.monotonic()
        if now - _part_last.get(uid, -1e9) < PART_EVERY:
            return Response(status_code=429)
        if len(_part_last) > 200:
            _part_last.clear()
        _part_last[uid] = now
        return HTMLResponse(await fragment(), headers={"Cache-Control": "no-store"})
    body = (N._head("Хто дивиться", "оновлюється саме")
            + f'<div class="knet" id="knet">{await fragment()}</div>'
            + '<p class="knet-note">Швидкість і запас — зі слів самого плеєра. Сайт у браузері повідомляє їх кожні '
              '15 секунд, програма — лише коли відео підвисає.</p>')
    return K.kpage("Хто дивиться", body, user)
