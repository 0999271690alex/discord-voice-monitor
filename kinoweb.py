"""Кінозал на сайті: каталог, плеєр (hls.js), спільний перегляд (WebSocket) і вхід через ЛС від mon.

Підключається в кінці web.py (`import kinoweb`). Відео лежить у /srv/kino/library (тека з контейнера kino,
змонтована лише для читання). Медіа-файли віддаються за підписаним посиланням — так їх відкриває і VLC,
і телевізор без кукі.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

import kino
import web as W
from web import app, core, esc

LIB = os.getenv("KINO_LIBRARY", "/srv/kino/library")
TOKEN_TTL = 12 * 3600          # с: скільки живе посилання на відео (VLC, телевізор)
LOGIN_TTL = 180                # с: скільки чекаємо підтвердження входу в ЛС
SECRET = hashlib.sha256(b"kino-media|" + W._secret_key().encode()).digest()
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
MEDIA_TYPES = {".m3u8": "application/vnd.apple.mpegurl", ".m4s": "video/iso.segment", ".mp4": "video/mp4",
               ".vtt": "text/vtt; charset=utf-8"}
RE_FILE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
LOGIN_EMOJI = "🍿🎬🎞️📺🍕🌭🥤🎟️🦖🐙🚀🎸🍩🦊🐸🌵"

core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_watch(
    uid INTEGER, item_id INTEGER, n INTEGER, pos REAL, dur REAL, ts INTEGER,
    PRIMARY KEY(uid, item_id, n));
CREATE TABLE IF NOT EXISTS kino_login(
    token TEXT PRIMARY KEY, uid INTEGER, code TEXT, ts INTEGER, state TEXT, ip TEXT);
""")


# ─── Доступ ─────────────────────────────────────────────────────────────────

def kino_role_id() -> int | None:
    s = core.db.settings(W.guild_id())
    return s["kino_role"] if s and "kino_role" in s.keys() else None


def kino_ok(uid: int) -> bool:
    """Кіно бачать адміни й роль кіноклубу (та сама, що може додавати фільми)."""
    m = W.dirs.members.get(uid)
    if not m:
        return False
    if uid == W.dirs.owner:
        return True
    perms = W.dirs.roles.get(W.guild_id(), 0)
    for r in m["roles"]:
        perms |= W.dirs.roles.get(r, 0)
    if perms & W.ADMIN_BITS:
        return True
    rid = kino_role_id()
    return bool(rid and rid in m["roles"])


def kino_people() -> list[int]:
    """Кого показувати у списку «хто ти?» — учасники з роллю кіноклубу (і власник)."""
    rid = kino_role_id()
    out = [uid for uid, m in W.dirs.members.items() if (rid and rid in m["roles"]) or uid == W.dirs.owner]
    return sorted(out, key=lambda u: W.dirs.name(u).lower())


def client_ip(request: Request | WebSocket) -> str:
    return request.client.host if request.client else ""


def via_tailnet(request: Request | WebSocket) -> bool:
    """Чи людина прийшла через Tailscale напряму (а не через публічний Funnel)."""
    if request.headers.get("tailscale-funnel-request"):
        return False
    try:
        a = ipaddress.ip_address(client_ip(request))
    except ValueError:
        return False
    return any(a in n for n in TAILNET)


async def kgate(request: Request):
    """→ (user, None) або (None, відповідь). user["id"] — Discord id; user["denied"] — нема доступу до статистики."""
    uid = request.session.get("uid")
    if not uid:
        return None, RedirectResponse("/kino/login")
    await W.dirs.refresh(W.guild_id())
    user = await W.current_user(request)
    if not kino_ok(uid):
        return None, W.page("Немає доступу", f"""<div class="card center-card"><span class="big" aria-hidden="true">🍿</span>
<h1>Кінозал — лише для кіноклубу</h1>
<p>Попроси адміна видати роль кіноклубу в Discord.</p>
<p class="muted">Ти увійшов(-ла) як {esc(W.dirs.name(uid))}.</p>
<p><a class="btn" href="/logout">Вийти</a></p></div>""", user, status=403)
    return user, None


def same_origin(request: Request | WebSocket) -> bool:
    o = request.headers.get("origin")
    if not o:
        return isinstance(request, Request)          # звичайні переходи без Origin — ок; WebSocket — ні
    return urlsplit(o).netloc == request.headers.get("host", "")


# ─── Підписані посилання на медіа ───────────────────────────────────────────

def media_token(uid: int, iid: int, exp: int | None = None) -> str:
    exp = exp or int(time.time()) + TOKEN_TTL
    sig = hmac.new(SECRET, f"{uid}.{iid}.{exp}".encode(), "sha256").hexdigest()[:32]
    return f"{uid}.{exp}.{sig}"


def media_uid(tok: str, iid: int) -> int | None:
    try:
        uid_s, exp_s, sig = tok.split(".")
        uid, exp = int(uid_s), int(exp_s)
    except ValueError:
        return None
    good = hmac.new(SECRET, f"{uid}.{iid}.{exp}".encode(), "sha256").hexdigest()[:32]
    if exp < time.time() or not hmac.compare_digest(sig, good):
        return None
    return uid


def media_base(uid: int, iid: int, n: int) -> str:
    return f"/kino/m/{media_token(uid, iid)}/{iid}/{n}/"


# ─── Дані ───────────────────────────────────────────────────────────────────

def item(iid: int):
    r = core.db.q("SELECT * FROM kino_items WHERE id=? AND guild_id=?", (iid, W.guild_id()))
    return r[0] if r else None


def meta_of(it) -> dict:
    try:
        return json.loads(it["meta"] or "{}")
    except ValueError:
        return {}


def ep_label(f: dict, i: int) -> str:
    s, e = kino.episode_of(f.get("src", ""))
    if e:
        return f"S{s or 1:02d}E{e:02d}" if s else f"Серія {e}"
    return f"Файл {i + 1}"


def quality(f: dict) -> str:
    h = f.get("height") or 0
    w = f.get("width") or 0
    return "1080p" if h > 800 or w > 1600 else "720p" if h > 560 or w > 1100 else f"{h}p" if h else "?"


def fmt_time(sec: float) -> str:
    sec = int(sec or 0)
    h, m = divmod(sec // 60, 60)
    return f"{h}:{m:02d}:{sec % 60:02d}" if h else f"{m}:{sec % 60:02d}"


def watchers(iid: int) -> list:
    return core.db.q("SELECT uid, MAX(ts) ts, SUM(pos) pos, SUM(dur) dur, COUNT(*) files FROM kino_watch "
                     "WHERE item_id=? GROUP BY uid ORDER BY ts DESC", (iid,))


def poster_html(it, cls: str = "") -> str:
    grad = f"g{it['id'] % 8 + 1}"
    img = (f'<img src="{esc(it["poster"])}" alt="" loading="lazy" decoding="async">'
           if (it["poster"] or "").startswith("https://image.tmdb.org/") else "")
    return f'<div class="k-poster {grad} {cls}">{img}<span class="k-ttl">{esc(it["title"])}</span></div>'


# ─── Каталог ────────────────────────────────────────────────────────────────

@app.get("/kino", response_class=HTMLResponse)
async def kino_catalog(request: Request):
    user, deny = await kgate(request)
    if deny:
        return deny
    uid = user["id"]
    gid = W.guild_id()
    rows = core.db.q("SELECT * FROM kino_items WHERE guild_id=? AND state!='removed' ORDER BY COALESCE(ready_ts, ts) DESC",
                     (gid,))
    ready = [r for r in rows if r["state"] == "ready"]
    busy = [r for r in rows if r["state"] in ("meta", "choosing", "downloading", "processing")]
    seen = {r["item_id"]: r["c"] for r in core.db.q(
        "SELECT item_id, COUNT(DISTINCT uid) c FROM kino_watch GROUP BY item_id")}
    mine = core.db.q("SELECT w.*, k.title FROM kino_watch w JOIN kino_items k ON k.id=w.item_id "
                     "WHERE w.uid=? AND k.state='ready' AND w.pos>60 AND w.pos<w.dur*0.93 ORDER BY w.ts DESC LIMIT 6",
                     (uid,))
    by_id = {r["id"]: r for r in ready}

    parts = [W.head("🎬 Кінозал", "Фільми й серіали кіноклубу. Додати — командою <code>/кіно знайти</code> у Discord.",
                    '<input id="kq" class="k-search" type="search" placeholder="Пошук у кінозалі…" aria-label="Пошук у кінозалі">')]
    if not via_tailnet(request):
        parts.append(tailnet_note())

    if mine:
        cards = []
        for w in mine:
            it = by_id.get(w["item_id"])
            if not it:
                continue
            f = next((x for x in meta_of(it).get("files", []) if x["n"] == w["n"]), {})
            sub = ep_label(f, w["n"]) + " · " if it["kind"] == "series" else ""
            pct = int(100 * w["pos"] / w["dur"]) if w["dur"] else 0
            cards.append(f'<a class="k-cont" href="/kino/{it["id"]}?n={w["n"]}">{poster_html(it, "mini")}'
                         f'<span><b>{esc(it["title"])}</b><span class="muted small">{sub}зупинка на {fmt_time(w["pos"])}</span>'
                         f'<span class="bar k-thin"><i class="w{pct}"></i></span></span></a>')
        parts.append(f'<section class="card"><h2>Продовжити</h2><div class="k-conts">{"".join(cards)}</div></section>')

    if busy:
        rows_html = []
        for it in busy:
            pct = int(100 * (it["pct"] or 0))
            what = {"downloading": "качається", "processing": "готую до перегляду"}.get(it["state"], "готую торент")
            extra = ""
            if it["state"] == "downloading" and it["speed"]:
                extra = f' · {it["speed"] / 2**20:.1f} МБ/с'.replace(".", ",")
                if 0 < (it["eta"] or 0) < 8640000:
                    extra += f" · ще {fmt_time(it['eta'])}"
            rows_html.append(f'<div class="k-dl"><b>{esc(it["title"])}</b><span class="k-pct">{pct}%</span>'
                             f'<span class="muted small">{what}{extra} · додав(-ла) {esc(W.dirs.name(it["added_by"]))}</span>'
                             f'<span class="bar{" k-check" if it["state"] == "processing" else ""}"><i class="w{pct}"></i></span></div>')
        parts.append(f'<section class="card"><h2>Зараз готується</h2><div class="k-dls">{"".join(rows_html)}</div></section>')

    if ready:
        cards = []
        for it in ready:
            files = meta_of(it).get("files", [])
            q = quality(files[0]) if files else ""
            tags = [f'<span class="k-q{" hd" if q == "1080p" else ""}">{q}</span>'] if q else []
            if it["kind"] == "series":
                tags.append(f'<span class="k-q">📺 {len(files)} сер.</span>')
            if any(f.get("vcodec") == "hevc" for f in files):
                tags.append('<span class="k-q" title="H.265: у деяких браузерах — лише через VLC">H.265</span>')
            n_seen = seen.get(it["id"], 0)
            eye = f'<span class="k-seen">👁 {n_seen}</span>' if n_seen else ""
            name = it["title"] + (f" ({it['year']})" if it["year"] else "")
            cards.append(f'<a class="k-film" href="/kino/{it["id"]}" data-name="{esc(name.lower())}">'
                         f'<span class="k-pwrap">{poster_html(it)}{eye}</span>'
                         f'<span class="k-name">{esc(name)}</span><span class="k-tags">{"".join(tags)}</span></a>')
        parts.append(f'<section><div class="k-grid" id="kgrid">{"".join(cards)}</div>'
                     '<p class="muted" id="knone" hidden>Нічого не знайшлося.</p></section>')
    elif not busy:
        parts.append(W.empty("Поки порожньо. Знайди щось командою /кіно знайти у Discord.", "🍿"))
    return kpage("Кінозал", "".join(parts), user)


def tailnet_note() -> str:
    return ('<div class="k-note">⚠️ Ти зайшов(-ла) не через Tailscale — відео йтиме через повільний публічний канал. '
            'Увімкни Tailscale на цьому пристрої й онови сторінку.</div>')


def kpage(title: str, body: str, user: dict | None, status: int = 200, player: bool = False) -> HTMLResponse:
    """Звичайна сторінка сайту + стилі й скрипти кінозалу."""
    resp = W.page(title, body, user, active="/kino", status=status)
    extra = f'<link rel="stylesheet" href="{W.asset("kino.css")}">'
    if player:
        extra += f'<script src="{W.asset("hls.min.js")}" defer></script>'
    extra += f'<script src="{W.asset("kino.js")}" defer></script>'
    doc = resp.body.decode().replace("</head>", extra + "\n</head>", 1)
    return HTMLResponse(doc, status_code=status, headers={"Cache-Control": "no-store"})


# ─── Сторінка фільму з плеєром ──────────────────────────────────────────────

@app.get("/kino/{iid:int}", response_class=HTMLResponse)
async def kino_film(request: Request, iid: int, n: int | None = None):
    user, deny = await kgate(request)
    if deny:
        return deny
    uid = user["id"]
    it = item(iid)
    if not it or it["state"] == "removed":
        return W.page("Не знайдено", '<div class="card center-card"><span class="big" aria-hidden="true">🕳️</span>'
                      '<h1>Такого фільму вже немає</h1><p><a class="btn" href="/kino">До кінозалу</a></p></div>',
                      user, status=404)
    name = it["title"] + (f" ({it['year']})" if it["year"] else "")
    if it["state"] != "ready":
        pct = int(100 * (it["pct"] or 0))
        body = (f'<div class="card center-card"><span class="big" aria-hidden="true">⏳</span><h1>{esc(name)}</h1>'
                f'<p>Ще готується — {pct}%. Бот напише в Discord, коли можна дивитись.</p>'
                f'<span class="bar"><i class="w{pct}"></i></span><p><a class="btn" href="/kino">До кінозалу</a></p></div>')
        return kpage(name, body, user)

    files = meta_of(it).get("files", [])
    if not files:
        return kpage(name, W.empty("Файли фільму не знайдено. Спробуй додати його ще раз.", "🛠️"), user)
    mine = {r["n"]: r for r in core.db.q("SELECT * FROM kino_watch WHERE uid=? AND item_id=?", (uid, iid))}
    if n is None:                                    # без ?n= — продовжити з того, що дивився останнім
        last = max(mine.values(), key=lambda r: r["ts"], default=None)
        n = last["n"] if last else files[0]["n"]
        if last and last["dur"] and last["pos"] > last["dur"] * 0.93:   # досмотрів — наступна серія
            nxt = [f["n"] for f in files if f["n"] > n]
            n = nxt[0] if nxt else n
    f = next((x for x in files if x["n"] == n), files[0])
    n = f["n"]
    resume = mine[n]["pos"] if n in mine and mine[n]["pos"] < (f.get("duration") or 1e9) * 0.93 else 0
    base = media_base(uid, iid, n)
    absolute = W.WEB_URL + base + "master.m3u8"
    tracks = "".join(f'<track kind="subtitles" src="{esc(base + s["file"])}" srclang="{esc(lang2(s["lang"]))}" '
                     f'label="{esc(s["label"])}">' for s in f.get("subs", []))
    audio_opts = "".join(f'<option value="{a["i"]}">{esc(a["label"])}</option>' for a in f.get("audio", []))
    sub_opts = '<option value="-1">Без субтитрів</option>' + "".join(
        f'<option value="{i}">{esc(s["label"])}</option>' for i, s in enumerate(f.get("subs", [])))
    idx = [x["n"] for x in files].index(n)
    next_n = files[idx + 1]["n"] if idx + 1 < len(files) else ""

    player = f"""<div class="k-player" id="kp" data-src="{esc(base)}master.m3u8" data-iid="{iid}" data-n="{n}"
 data-resume="{int(resume)}" data-dur="{int(f.get('duration') or 0)}" data-hevc="{1 if f.get('vcodec') == 'hevc' else 0}"
 data-next="{next_n}" data-me="{uid}">
<video id="kv" controls playsinline preload="metadata">{tracks}</video>
<div class="k-over" id="kover" hidden><div><p id="kovertext"></p><button type="button" id="kgo">▶ Приєднатись</button></div></div>
<div class="k-toast" id="ktoast" hidden></div>
</div>
<div class="k-ctl">
 <button type="button" class="k-room" id="kroom" aria-pressed="true" title="Пауза, перемотка й старт — у всіх однаково">👥 Разом</button>
 <span class="k-peers" id="kpeers"></span>
 <span class="k-sp"></span>
 <label class="k-sel">🔊 <select id="kaudio" aria-label="Озвучка">{audio_opts}</select></label>
 <label class="k-sel">💬 <select id="ksubs" aria-label="Субтитри">{sub_opts}</select></label>
 <a class="k-btn" href="/kino/vlc/{iid}/{n}.m3u" download="{esc(safe_name(name))}.m3u" title="Відкрити у VLC на комп'ютері">VLC</a>
</div>
<div class="k-hevc" id="khevc" hidden>
 <b>Цей браузер не відтворює H.265.</b> Відкрий у VLC: на комп'ютері — кнопка «VLC» вище;
 на телефоні — <a href="vlc://{esc(absolute)}">відкрити у VLC</a>
 або скопіюй посилання: <input class="k-url" readonly value="{esc(absolute)}" aria-label="Посилання для VLC">
 <span class="muted small">Посилання діє 12 годин. Синхронна пауза у VLC не працює.</span>
</div>"""

    eps = ""
    if len(files) > 1:
        links = []
        for x in files:
            w = mine.get(x["n"])
            mark = " ✓" if w and w["dur"] and w["pos"] > w["dur"] * 0.93 else ""
            cur = ' aria-current="page"' if x["n"] == n else ""
            links.append(f'<a href="/kino/{iid}?n={x["n"]}"{cur}>{esc(ep_label(x, x["n"]))}{mark}</a>')
        eps = f'<section class="card"><h2>Серії</h2><nav class="k-eps" aria-label="Серії">{"".join(links)}</nav></section>'

    who_rows = []
    for w in watchers(iid):
        pct = min(100, int(100 * w["pos"] / w["dur"])) if w["dur"] else 0
        when = W.when(w["ts"])
        who_rows.append(f'<li>{W.who(w["uid"], link=False)}<span class="muted small">{pct}% · {when}</span></li>')
    who = (f'<ul class="k-who">{"".join(who_rows)}</ul>' if who_rows else '<p class="muted small">Ще ніхто — будь першим.</p>')
    sub = []
    if it["kind"] == "series":
        sub.append(esc(ep_label(f, n)))
    sub.append(quality(f) + (" · H.265" if f.get("vcodec") == "hevc" else "") + (" · HDR" if f.get("hdr") else ""))
    if f.get("duration"):
        sub.append(fmt_time(f["duration"]))
    side = f"""<aside class="k-side">
<div class="card">{poster_html(it, "side")}
<h1 class="k-h1">{esc(name)}</h1>
<p class="muted small">{" · ".join(sub)}</p>
{f'<p class="small">{esc(it["overview"])}</p>' if it["overview"] else ""}
<p class="muted small">Додав(-ла) {esc(W.dirs.name(it["added_by"]))}</p></div>
<section class="card"><h2>Хто дивився</h2>{who}</section>
{eps}
</aside>"""
    note = "" if via_tailnet(request) else tailnet_note()
    body = f'{note}<div class="k-watch"><div class="k-main">{player}</div>{side}</div>'
    return kpage(name, body, user, player=True)


def lang2(code: str) -> str:
    return {"ukr": "uk", "eng": "en", "rus": "ru", "pol": "pl", "jpn": "ja", "fre": "fr", "fra": "fr", "ger": "de",
            "deu": "de", "spa": "es", "ita": "it", "kor": "ko"}.get(code, code[:2] if code and code != "und" else "und")


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', " ", s).strip()[:80] or "kino"


# ─── Медіа, VLC, позиція ────────────────────────────────────────────────────

@app.get("/kino/m/{tok}/{iid:int}/{n:int}/{name}")
async def kino_media(tok: str, iid: int, n: int, name: str):
    uid = media_uid(tok, iid)
    ext = os.path.splitext(name)[1]
    if uid is None or not RE_FILE.match(name) or ext not in MEDIA_TYPES or n < 0:
        return Response("Forbidden", status_code=403)
    await W.dirs.refresh(W.guild_id())
    if not kino_ok(uid):
        return Response("Forbidden", status_code=403)
    it = item(iid)
    if not it or it["state"] != "ready":
        return Response("Not found", status_code=404)
    path = os.path.join(LIB, f"k{iid}", str(n), name)
    if not os.path.isfile(path):
        return Response("Not found", status_code=404)
    cache = "private, max-age=86400" if ext in (".m4s", ".mp4") else "private, no-cache"
    return FileResponse(path, media_type=MEDIA_TYPES[ext], headers={"Cache-Control": cache})


@app.get("/kino/vlc/{iid:int}/{n:int}.m3u")
async def kino_vlc(request: Request, iid: int, n: int):
    user, deny = await kgate(request)
    if deny:
        return deny
    it = item(iid)
    if not it or it["state"] != "ready":
        return Response("Not found", status_code=404)
    url = W.WEB_URL + media_base(user["id"], iid, n) + "master.m3u8"
    body = f"#EXTM3U\n#EXTINF:-1,{it['title']}\n{url}\n"
    return Response(body, media_type="audio/x-mpegurl",
                    headers={"Cache-Control": "no-store",
                             "Content-Disposition": f'attachment; filename="kino-{iid}-{n}.m3u"'})


@app.post("/kino/api/pos")
async def kino_pos(request: Request):
    uid = request.session.get("uid")
    if not uid or not same_origin(request):
        return JSONResponse({"ok": False}, status_code=403)
    try:
        d = json.loads(await request.body())
        iid, n, pos, dur = int(d["iid"]), int(d["n"]), float(d["pos"]), float(d["dur"])
    except (ValueError, KeyError, TypeError):
        return JSONResponse({"ok": False}, status_code=400)
    await W.dirs.refresh(W.guild_id())
    it = item(iid)
    if not kino_ok(uid) or not it or not (0 <= pos <= dur <= 6 * 3600) or n < 0:
        return JSONResponse({"ok": False}, status_code=403)
    now = int(time.time())
    core.db.x("INSERT INTO kino_watch(uid, item_id, n, pos, dur, ts) VALUES(?,?,?,?,?,?) "
              "ON CONFLICT(uid, item_id, n) DO UPDATE SET pos=excluded.pos, dur=excluded.dur, ts=excluded.ts",
              (uid, iid, n, round(pos, 1), round(dur, 1), now))
    core.db.x("UPDATE kino_items SET last_watch=? WHERE id=?", (now, iid))
    return JSONResponse({"ok": True})


@app.get("/kino/api/whoami")
async def kino_whoami(request: Request):
    """Для перевірки: чи пристрій бачить сайт через Tailscale."""
    return JSONResponse({"tailnet": via_tailnet(request), "ip": client_ip(request)},
                        headers={"Cache-Control": "no-store"})


# ─── Спільний перегляд ──────────────────────────────────────────────────────
# Кімната = фільм + серія. Сервер тримає «правду»: грає чи пауза, позиція і коли її задали.
# Будь-хто тисне паузу/старт/перемотку → усі отримують той самий стан і підганяються.

class Room:
    def __init__(self) -> None:
        self.playing = False
        self.pos = 0.0
        self.at = time.monotonic()
        self.by = 0
        self.peers: dict[WebSocket, int] = {}

    def now_pos(self) -> float:
        return self.pos + (time.monotonic() - self.at if self.playing else 0.0)

    def state(self, why: str = "") -> dict:
        uids = list(dict.fromkeys(self.peers.values()))
        return {"t": "state", "playing": self.playing, "pos": round(self.now_pos(), 3), "by": str(self.by),
                "byName": W.dirs.name(self.by) if self.by else "", "why": why,
                "who": [{"id": str(u), "name": W.dirs.name(u), "ava": W.dirs.avatar(u, 32)} for u in uids]}

    async def broadcast(self, why: str = "") -> None:
        msg = self.state(why)
        dead = []
        for ws in list(self.peers):
            try:
                await ws.send_json(msg)
            except Exception:  # noqa: BLE001 — з'єднання вже закрите
                dead.append(ws)
        for ws in dead:
            self.peers.pop(ws, None)


rooms: dict[tuple[int, int], Room] = {}


@app.websocket("/kino/ws/{iid:int}/{n:int}")
async def kino_ws(ws: WebSocket, iid: int, n: int):
    uid = ws.session.get("uid") if "session" in ws.scope else None
    if not uid or not same_origin(ws):
        await ws.close(code=4403)
        return
    await W.dirs.refresh(W.guild_id())
    it = item(iid)
    if not kino_ok(uid) or not it or it["state"] != "ready":
        await ws.close(code=4403)
        return
    await ws.accept()
    key = (iid, n)
    room = rooms.setdefault(key, Room())
    first = not room.peers
    stamps: list[float] = []
    try:
        hello = await asyncio.wait_for(ws.receive_json(), timeout=15)
        if first and hello.get("t") == "hello":
            room.playing, room.pos, room.at, room.by = False, clamp(hello.get("pos")), time.monotonic(), 0
        room.peers[ws] = uid
        await room.broadcast("join")
        while True:
            d = await ws.receive_json()
            t = d.get("t")
            if t == "ping":
                await ws.send_json({"t": "pong", "c": d.get("c")})
                continue
            now = time.monotonic()
            stamps = [s for s in stamps if now - s < 5] + [now]
            if len(stamps) > 20:                       # хтось клацає як скажений — ігноруємо
                continue
            if t in ("play", "pause", "seek"):
                pos = clamp(d.get("pos"))
                if t == "play":
                    room.playing = True
                elif t == "pause":
                    room.playing = False
                room.pos, room.at, room.by = pos, now, uid
                await room.broadcast(t)
    except (WebSocketDisconnect, asyncio.TimeoutError, ValueError, KeyError, TypeError, RuntimeError):
        pass
    finally:
        room.peers.pop(ws, None)
        if room.peers:
            await room.broadcast("leave")
        elif rooms.get(key) is room:
            rooms.pop(key, None)


def clamp(v) -> float:
    try:
        return max(0.0, min(float(v), 6 * 3600.0))
    except (TypeError, ValueError):
        return 0.0


# ─── Вхід через ЛС від mon (телефон, телевізор) ─────────────────────────────

_login_rate: list[float] = []


@app.get("/kino/login", response_class=HTMLResponse)
async def kino_login(request: Request):
    if request.session.get("uid"):
        return RedirectResponse("/kino")
    try:
        await W.dirs.refresh(W.guild_id())
    except Exception:  # noqa: BLE001 — сторінка входу має відкриватись завжди
        pass
    discord_btn = f'<p><a class="btn" href="/login?next=/kino">{W.DISCORD_SVG}Увійти через Discord</a></p>'
    if not via_tailnet(request):
        return kpage("Вхід у кінозал", f"""<div class="card center-card"><span class="big" aria-hidden="true">🍿</span>
<h1>Кінозал</h1><p>Увійди через Discord. Вхід кнопкою в ЛС від mon працює лише з увімкненим Tailscale.</p>
{discord_btn}</div>""", None)
    csrf = request.session.get("kcsrf") or secrets.token_urlsafe(16)
    request.session["kcsrf"] = csrf
    people = "".join(
        f'<button type="submit" name="uid" value="{u}" class="k-person">{W.avatar_img(u, 48)}<span>{esc(W.dirs.name(u))}</span></button>'
        for u in kino_people())
    return kpage("Вхід у кінозал", f"""<div class="card k-login"><h1>🍿 Хто дивиться?</h1>
<p class="muted">Обери себе — mon надішле тобі в Discord кнопку підтвердження.</p>
<form method="post" action="/kino/login" class="k-people"><input type="hidden" name="csrf" value="{esc(csrf)}">{people}</form>
<p class="muted small">Або звичайний вхід:</p>{discord_btn}</div>""", None)


@app.post("/kino/login")
async def kino_login_start(request: Request):
    if not via_tailnet(request) or not same_origin(request):
        return RedirectResponse("/kino/login", status_code=303)
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode(errors="replace")[:2000]).items()}
    if not secrets.compare_digest(str(form.get("csrf", "")), request.session.get("kcsrf", "") or "-"):
        return RedirectResponse("/kino/login", status_code=303)
    try:
        uid = int(str(form.get("uid", "")))
    except ValueError:
        return RedirectResponse("/kino/login", status_code=303)
    await W.dirs.refresh(W.guild_id())
    if uid not in kino_people():
        return RedirectResponse("/kino/login", status_code=303)
    now = time.time()
    _login_rate[:] = [t for t in _login_rate if now - t < 600]
    recent = core.db.q("SELECT 1 FROM kino_login WHERE uid=? AND ts>?", (uid, int(now) - 60))
    if recent or len(_login_rate) >= 20:
        return kpage("Зачекай", '<div class="card center-card"><span class="big" aria-hidden="true">⏳</span>'
                     '<h1>Запит уже надіслано</h1><p>Глянь ЛС від mon або спробуй за хвилину.</p>'
                     '<p><a class="btn" href="/kino/login">Назад</a></p></div>', None, status=429)
    _login_rate.append(now)
    token = secrets.token_urlsafe(18)
    code = f"{secrets.choice(list(LOGIN_EMOJI.replace(chr(0xFE0F), '')))} {secrets.randbelow(90) + 10}"
    core.db.x("DELETE FROM kino_login WHERE ts<?", (int(now) - 3600,))
    core.db.x("INSERT INTO kino_login(token, uid, code, ts, state, ip) VALUES(?,?,?,?,?,?)",
              (token, uid, code, int(now), "pending", client_ip(request)))
    ok = await send_login_dm(uid, token, code)
    if not ok:
        core.db.x("DELETE FROM kino_login WHERE token=?", (token,))
        return kpage("Не вийшло", '<div class="card center-card"><span class="big" aria-hidden="true">📭</span>'
                     '<h1>mon не зміг написати тобі в ЛС</h1><p>Дозволь особисті повідомлення від учасників серверу '
                     '(Налаштування серверу → Приватність) або увійди через Discord.</p>'
                     '<p><a class="btn" href="/kino/login">Назад</a></p></div>', None, status=502)
    request.session["klogin"] = token
    return RedirectResponse("/kino/login/wait", status_code=303)


async def send_login_dm(uid: int, token: str, code: str) -> bool:
    h = {"Authorization": f"Bot {core.TOKEN}"}
    try:
        async with httpx.AsyncClient(timeout=10, headers=h) as c:
            ch = (await c.post(f"{W.API}/users/@me/channels", json={"recipient_id": str(uid)})).json()
            if "id" not in ch:
                return False
            r = await c.post(f"{W.API}/channels/{ch['id']}/messages", json={
                "content": (f"🍿 Хтось входить у **кінозал** під твоїм іменем.\nКод на екрані: **{code}**\n"
                            "-# Якщо це не ти — тисни «Ні», нічого не станеться."),
                "components": [{"type": 1, "components": [
                    {"type": 2, "style": 3, "label": "Так, це я", "emoji": {"name": "✅"},
                     "custom_id": f"kinologin:ok:{token}"},
                    {"type": 2, "style": 4, "label": "Ні", "custom_id": f"kinologin:no:{token}"}]}]})
            return r.status_code == 200
    except httpx.HTTPError:
        return False


@app.get("/kino/login/wait", response_class=HTMLResponse)
async def kino_login_wait(request: Request):
    token = request.session.get("klogin")
    r = core.db.q("SELECT * FROM kino_login WHERE token=?", (token or "",))
    if not r:
        return RedirectResponse("/kino/login")
    r = r[0]
    return kpage("Підтверди вхід", f"""<div class="card center-card k-wait" id="kwait">
<span class="big" aria-hidden="true">📨</span><h1>Глянь ЛС від mon</h1>
<p>Натисни «Так, це я» в Discord. Код має збігатися:</p>
<p class="k-code">{esc(r["code"])}</p>
<p class="muted small" id="kwaitmsg">Чекаю підтвердження…</p>
<p><a href="/kino/login">Скасувати</a></p></div>""", None)


@app.get("/kino/login/check")
async def kino_login_check(request: Request):
    token = request.session.get("klogin")
    r = core.db.q("SELECT * FROM kino_login WHERE token=?", (token or "",))
    if not r:
        return JSONResponse({"state": "expired"})
    r = r[0]
    if r["state"] == "pending" and time.time() - r["ts"] > LOGIN_TTL:
        return JSONResponse({"state": "expired"})
    if r["state"] == "ok":
        core.db.x("UPDATE kino_login SET state='used' WHERE token=?", (token,))
        request.session.clear()
        request.session["uid"] = int(r["uid"])
        W._access.pop(int(r["uid"]), None)
        return JSONResponse({"state": "ok"})
    return JSONResponse({"state": r["state"] if r["state"] in ("pending", "no") else "expired"})
