"""Кінозал: «Тест швидкості» (лише СКАЧУВАННЯ) із захистом від зловживань і статистикою по IP.

Сторінка /kino/speed, вимір /kino/speed/start → /kino/speed/dl (2–3 потоки) → /kino/speed/result,
статистика /kino/speed/stats (лише адмін). Геолокація IP — тільки офлайн (maxminddb + data/geo.mmdb), нікуди IP не шлемо.

Підключається в кінці kinoweb.py (`import kinospeed`).
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import math
import os
import secrets
import statistics
import time

import httpx
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

import kinonew as N
import kinoweb as K
import web as W
from web import app, core, esc

try:                                   # офлайн-геолокація: потрібні пакет maxminddb і файл data/geo.mmdb (див. звіт)
    import maxminddb
except Exception:  # noqa: BLE001 — нема пакета: просто «місце невідоме»
    maxminddb = None

# ─── Ліміти (усе в одному місці) ────────────────────────────────────────────
MB = 1024 * 1024
CHUNK = 256 * 1024            # розмір шматка, що віддаємо (один буфер urandom, повторюється)
STREAMS = 3                   # скільки паралельних потоків відкриває сторінка
STREAM_MB = 20                # скільки МБ просить кожен потік
MAX_REQ_MB = 40               # кап на один запит /dl (більше просять — віддаємо 40)
TEST_MAX_MB = 60              # усього на один тест (сума запитів)
MAX_DL_PER_TEST = 4           # скільки запитів /dl дозволено в одному тесті
TEST_TTL = 40                 # с: тест, що завис без /result, звільняє місце сам
PER_IP_ACTIVE = 1             # одночасних тестів з одного IP
GLOBAL_ACTIVE = 3             # одночасних тестів на весь сайт
PER_USER_HOUR = 6             # тестів на годину на людину
PER_USER_DAY = 20             # тестів на добу (24 год) на людину
PER_IP_DAY_MB = 150           # МБ на добу (24 год) з одного IP
KEEP_DAYS = 90                # записи старші — видаляємо при записі нового
CLIENT_TRUST = 1.3            # клієнтську швидкість беремо, лише якщо вона не більше ніж у стільки разів за серверну оцінку
MIN_BYTES = 256 * 1024        # менше — тест нічого не каже
MIN_SEC = 0.3
MBPS_4K = 25                  # орієнтири для слів на сторінці (Мбіт/с)
MBPS_1080 = 8
FEW = 3                       # менше стількох тестів — «≈ мало даних»
STATS_ROWS = 100

core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS speed_tests(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, uid INTEGER, ip TEXT, country TEXT,
  region TEXT, city TEXT, mbps REAL, bytes INTEGER, ms INTEGER, lan INTEGER, ua_kind TEXT);
CREATE INDEX IF NOT EXISTS speed_tests_ts ON speed_tests(ts);
CREATE INDEX IF NOT EXISTS speed_tests_ip ON speed_tests(ip, ts);
""")

_BUF = os.urandom(CHUNK)               # нестискуваний буфер, один на процес
_active: dict[str, dict] = {}          # tid → стан тесту
_starts: dict[int, list[float]] = {}   # uid → коли починав тести (пам'ять; після перезапуску добираємо з таблиці)
_ipbytes: dict[str, list[list]] = {}   # ip → [[ts, байти]] фактично віддані за добу
_ipbaseline: dict[str, list[list]] = {}  # збережені до першої перевірки процесу
_done: dict[str, tuple] = {}           # tid → (uid, mbps, коли почався): серверний результат для кімнати «Разом»


# ─── Геолокація (офлайн) ────────────────────────────────────────────────────
_PRIVATE = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
                                                    "169.254.0.0/16", "::1/128", "fc00::/7"))
_TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
_GEO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "geo.mmdb")
_geo = {"r": None, "tried": False}
_geo_cache: dict[str, dict] = {}
LOCAL, TAILSCALE = "Локальна мережа", "Tailscale"


def _geo_reader():
    if not _geo["tried"]:
        _geo["tried"] = True
        if maxminddb is not None and os.path.isfile(_GEO_FILE):
            try:
                _geo["r"] = maxminddb.open_database(_GEO_FILE)
            except Exception as e:  # noqa: BLE001
                core.log.warning("speed: geo.mmdb не відкрився: %s", e)
    return _geo["r"]


def _nm(d) -> str:
    n = (d or {}).get("names") or {}
    return n.get("uk") or n.get("en") or next(iter(n.values()), "") or ""


def geoip_lookup(ip: str) -> dict:
    """→ {country, region, city}; порожні рядки, якщо невідомо. Приватні й tailnet-адреси — без запиту до бази."""
    out = {"country": "", "region": "", "city": ""}
    if ip in _geo_cache:
        return dict(_geo_cache[ip])
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return out
    if any(a in n for n in _TAILNET):
        out["country"] = TAILSCALE
    elif a.is_private or a.is_loopback or a.is_link_local or any(a in n for n in _PRIVATE):
        out["country"] = LOCAL
    else:
        r = _geo_reader()
        if r is not None:
            try:
                rec = r.get(ip) or {}
                c = rec.get("country") or {}
                subs = rec.get("subdivisions") or [{}]
                out = {"country": _nm(c) or c.get("iso_code", ""), "region": _nm(subs[0]), "city": _nm(rec.get("city"))}
            except Exception as e:  # noqa: BLE001
                core.log.warning("speed: geo %s", e)
    if len(_geo_cache) > 2000:
        _geo_cache.clear()
    _geo_cache[ip] = dict(out)
    return out


def place(country: str, region: str, city: str) -> str:
    if not country:
        return "місце невідоме"
    if country in (LOCAL, TAILSCALE):
        return country
    return ", ".join(x for x in (city, country) if x)


# ─── Облік і ліміти ─────────────────────────────────────────────────────────
def busy() -> bool:
    """Чи міряє сайт когось зараз (кімната «Разом» пускає своїх по одному, коли канал вільний)."""
    _prune(time.time())
    return bool(_active)


def release(uid: int, since_mono: float) -> None:
    """Черга кімнати скінчилась без результату: спиняємо віддачу й звільняємо місце. Ліміти вже враховані."""
    for t, s in list(_active.items()):
        if s["uid"] == uid and s.get("mono", 0) >= since_mono:
            s["done"] = True
            del _active[t]


def result_for(tid: str, uid: int, since_mono: float):
    """Мбіт/с завершеного тесту цієї людини, почата не раніше since_mono; інакше None. Один раз."""
    r = _done.get(tid)
    if not r or r[0] != uid or r[2] < since_mono:
        return None
    del _done[tid]
    return r[1]


def _prune(now: float) -> None:
    for t, r in list(_done.items()):
        if time.monotonic() - r[2] > 300:
            del _done[t]
    for t, s in list(_active.items()):
        if now - s["ts"] > TEST_TTL:
            s["done"] = True
            del _active[t]
    for u, ts in list(_starts.items()):
        ts[:] = [t for t in ts if now - t < 86400]
        if not ts:
            del _starts[u]
    for ip, rows in list(_ipbytes.items()):
        rows[:] = [r for r in rows if now - r[0] < 86400]
        if not rows:
            del _ipbytes[ip]


def _times(uid: int, since: float) -> list[float]:
    mem = [t for t in _starts.get(uid, []) if t > since]
    db = [r["ts"] for r in core.db.q("SELECT ts FROM speed_tests WHERE uid=? AND ts>? ORDER BY ts", (uid, int(since)))]
    return sorted(mem if len(mem) >= len(db) else db)


def _used(ip: str, now: float) -> int:
    if ip not in _ipbaseline:
        rows = core.db.q("SELECT ts, bytes FROM speed_tests WHERE ip=? AND ts>?", (ip, int(now - 86400)))
        _ipbaseline[ip] = [[r["ts"], r["bytes"] or 0] for r in rows]
    baseline = _ipbaseline[ip]
    baseline[:] = [r for r in baseline if now - r[0] < 86400]
    return sum(r[1] for r in baseline) + sum(r[1] for r in _ipbytes.get(ip, []) if now - r[0] < 86400)


def _wait(sec: float) -> str:
    return f"Спробуй за {max(1, math.ceil(sec / 60))} хв"


def _deny(uid: int, ip: str, now: float):
    """→ None або (текст, секунд до повтору)."""
    if sum(1 for s in _active.values() if s["ip"] == ip) >= PER_IP_ACTIVE:
        return "З цієї адреси тест уже йде. Дочекайся результату.", 20
    if len(_active) >= GLOBAL_ACTIVE:
        return "Зараз сайт уже перевіряє інших. Спробуй за хвилину.", 30
    for win, lim in ((3600, PER_USER_HOUR), (86400, PER_USER_DAY)):
        ts = _times(uid, now - win)
        if len(ts) >= lim:
            return f"Забагато перевірок. {_wait(ts[len(ts) - lim] + win - now)}", ts[len(ts) - lim] + win - now
    rows = sorted(_ipbytes.get(ip, []))
    if _used(ip, now) + 5 * MB > PER_IP_DAY_MB * MB:
        wait = (rows[0][0] + 86400 - now) if rows else 3600
        return f"Забагато перевірок. {_wait(wait)}", wait
    return None


def _who(request: Request):
    """uid, якщо це людина з доступом до кінозалу (як у інших API кінозалу), інакше None."""
    uid = request.session.get("uid")
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return None
    return uid if K.kino_ok(uid) else None


def _ua_kind(request: Request) -> str:
    app_, tv = N.app_ua(request)
    if tv:
        return "tv"
    if app_:
        return "app"
    ua = request.headers.get("user-agent", "")
    return "mobile" if any(x in ua for x in ("Mobile", "Android", "iPhone")) else "desktop"


def _no_store(d: dict, status: int = 200, **h) -> JSONResponse:
    return JSONResponse(d, status_code=status, headers={"Cache-Control": "no-store", **h})


# ─── Вимір ──────────────────────────────────────────────────────────────────
@app.post("/kino/speed/start")
async def speed_start(request: Request):
    uid = _who(request)
    if not uid or not K.same_origin(request):
        return _no_store({"ok": False, "msg": "Немає доступу."}, 403)
    await W.dirs.refresh(W.guild_id())
    now, ip = time.time(), K.client_ip(request)
    _prune(now)
    d = _deny(uid, ip, now)
    if d:
        why = "busy" if d[1] <= 30 else "limit"        # кімнаті «Разом»: зачекати чи вже ліміт
        return _no_store({"ok": False, "msg": d[0], "retry": int(d[1]), "why": why}, 429, **{"Retry-After": str(max(1, int(d[1])))})
    tid = secrets.token_urlsafe(12)
    _active[tid] = {"uid": uid, "ip": ip, "ts": now, "mono": time.monotonic(), "promised": 0, "dl": 0, "bytes": 0, "t_first": None, "t_last": None,
                    "open": 0, "done": False, "lan": bool(request.scope.get("lan_client")), "ua": _ua_kind(request)}
    _starts.setdefault(uid, []).append(now)
    return _no_store({"ok": True, "tid": tid, "streams": STREAMS, "mb": STREAM_MB})


@app.get("/kino/speed/dl")
async def speed_dl(request: Request, t: str = "", mb: int = 1):
    uid = _who(request)
    if not uid:
        return _no_store({"ok": False}, 403)
    now, ip = time.time(), K.client_ip(request)
    _prune(now)
    s = _active.get(t)
    if not s or s["uid"] != uid or s["ip"] != ip or s["done"]:
        return _no_store({"ok": False, "msg": "Тест не знайдено або вже завершений."}, 404)
    mb = max(1, min(int(mb), MAX_REQ_MB))
    total = mb * MB
    if s["dl"] >= MAX_DL_PER_TEST or s["promised"] + total > TEST_MAX_MB * MB:
        return _no_store({"ok": False, "msg": "Для цього тесту вже досить даних."}, 429)
    if _used(ip, now) + total > PER_IP_DAY_MB * MB:
        return _no_store({"ok": False, "msg": "Забагато перевірок. Спробуй завтра."}, 429)
    s["dl"] += 1
    s["promised"] += total
    # Резервуємо до першого await: паралельні потоки бачать уже зайнятий ліміт.
    reservation = [now, total]
    _ipbytes.setdefault(ip, []).append(reservation)

    async def gen():
        sent = 0
        s["open"] += 1
        try:
            while sent < total and not s["done"]:
                n = min(CHUNK, total - sent)
                if s["t_first"] is None:
                    s["t_first"] = time.monotonic()
                sent += n
                s["bytes"] += n
                yield _BUF if n == CHUNK else _BUF[:n]       # await send: чекає, поки клієнт вичитає — це й міряємо
                s["t_last"] = time.monotonic()
        finally:
            s["open"] -= 1
            # Невикористаний залишок повертається після завершення потоку.
            reservation[1] = sent

    return StreamingResponse(gen(), media_type="application/octet-stream",
                             headers={"Cache-Control": "no-store", "Content-Length": str(total),
                                      "X-Content-Type-Options": "nosniff"})


@app.post("/kino/speed/result")
async def speed_result(request: Request):
    uid = _who(request)
    if not uid or not K.same_origin(request):
        return _no_store({"ok": False, "msg": "Немає доступу."}, 403)
    try:
        d = json.loads((await request.body())[:2000])
        tid, c_mbps = str(d["tid"]), float(d["mbps"])
    except (ValueError, KeyError, TypeError):
        return _no_store({"ok": False}, 400)
    ip = K.client_ip(request)
    s = _active.get(tid)
    if not s or s["uid"] != uid or s["ip"] != ip or s["done"]:
        return _no_store({"ok": False, "msg": "Тест не знайдено або вже завершений."}, 404)
    dur = (s["t_last"] - s["t_first"]) if s["t_first"] is not None and s["t_last"] is not None else 0
    if s["bytes"] < MIN_BYTES or dur < MIN_SEC:
        s["done"] = True
        _active.pop(tid, None)
        return _no_store({"ok": False, "msg": "Замало даних для виміру. Спробуй ще раз."}, 422)
    srv = s["bytes"] * 8 / dur / 1e6                              # сервер міряє сам: віддані байти / час
    mbps = c_mbps if 0 < c_mbps <= srv * CLIENT_TRUST else srv    # клієнтові не віримо сліпо
    mbps = round(mbps, 2)
    s["done"] = True
    _active.pop(tid, None)
    now = int(time.time())
    g = geoip_lookup(ip)
    core.db.x("INSERT INTO speed_tests(ts, uid, ip, country, region, city, mbps, bytes, ms, lan, ua_kind) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
              (now, uid, ip, g["country"], g["region"], g["city"], mbps, s["bytes"], int(dur * 1000), 1 if s["lan"] else 0, s["ua"]))
    core.db.x("DELETE FROM speed_tests WHERE ts<?", (now - KEEP_DAYS * 86400,))      # старе прибираємо тут же, без окремого потоку
    _done[tid] = (uid, mbps, s.get("mono", 0))
    return _no_store({"ok": True, "mbps": mbps})


# ─── Сторінки ───────────────────────────────────────────────────────────────
def _fmt(v: float) -> str:
    return f"{v:.1f}".replace(".", ",")


# ─── «Хочу налаштувати Tailscale»: бот пише людині в особисті, як це зробити ───
TS_PREFIX = "https://login.tailscale.com/"
TS_GAP = 600                                              # не частіше разу на 10 хв на людину


def _ts_guide() -> str:
    link = os.getenv("TAILSCALE_INVITE_URL", "").strip()   # посилання на доступ до сервера — лише в .env, не в коді
    step1 = (f"Відкрий посилання, увійди через **Google / Microsoft / GitHub** і натисни **Accept**:\n{link}\n"
             if link.startswith(TS_PREFIX) else
             f"Попроси посилання на доступ до сервера: <@{W.dirs.owner}>.\n" if W.dirs.owner else
             "Попроси власника сервера надіслати посилання на доступ.\n")
    return ("🎬 **Як підключитись до нашого кіно через Tailscale**\n"
            "Це безкоштовний захищений тунель: через нього відео йде швидко. Налаштувати треба один раз, ~5 хвилин.\n\n"
            f"**1️⃣ Прийми доступ до сервера**\n{step1}"
            "⚠️ Запам'ятай, яким акаунтом увійшов: на всіх пристроях входь саме ним.\n\n"
            "**2️⃣ Телефон**\n"
            "• iPhone: https://apps.apple.com/app/tailscale/id1470499037\n"
            "• Android: https://play.google.com/store/apps/details?id=com.tailscale.ipn\n"
            "Натисни **Log in**, увійди тим самим акаунтом, дозволь VPN-конфігурацію. Угорі має бути **Connected**.\n\n"
            "**3️⃣ Комп'ютер**\n"
            "• Windows: https://tailscale.com/download/windows\n"
            "• Mac: https://tailscale.com/download/mac\n"
            "Встанови, натисни значок біля годинника → **Log in** → той самий акаунт.\n\n"
            "**✅ Перевірка:** у списку пристроїв Tailscale має бути **voicestats**.\n"
            "-# Коли дивишся кіно, Tailscale має бути увімкнений. Exit Node — None. Інший VPN вимкни. "
            "Потім онови сторінку «Тест швидкості» і перевір ще раз.")


async def _send_dm(uid: int, text: str) -> bool:
    if not core.TOKEN:
        return False
    try:
        async with httpx.AsyncClient(timeout=10, headers={"Authorization": f"Bot {core.TOKEN}"}) as c:
            ch = (await c.post(f"{W.API}/users/@me/channels", json={"recipient_id": str(uid)})).json()
            if "id" not in ch:
                return False
            r = await c.post(f"{W.API}/channels/{ch['id']}/messages",
                             json={"content": text[:1990], "allowed_mentions": {"parse": []}, "flags": 4})
            return r.status_code == 200
    except (httpx.HTTPError, ValueError):
        return False


@app.post("/kino/speed/tailscale")
async def speed_tailscale(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    if await K.post_form(request) is None:
        return RedirectResponse("/kino/speed", status_code=303)
    uid, key, now = int(user["id"]), f"tsguide:{int(user['id'])}", time.time()
    try:
        last = float(core.db.meta(key) or 0)
    except ValueError:
        last = 0.0
    if now - last < TS_GAP:
        K.flash(request, "Інструкція вже надіслана — глянь особисті повідомлення в Discord. Нову можна попросити за кілька хвилин.")
        return RedirectResponse("/kino/speed", status_code=303)
    core.db.set_meta(key, str(now))
    if await _send_dm(uid, _ts_guide()):
        K.flash(request, "Надіслав інструкцію в особисті повідомлення в Discord.")
    else:
        core.db.set_meta(key, str(now - TS_GAP + 60))      # DM не вдався — наступна спроба за хвилину, не частіше
        K.flash(request, "Не вдалося написати в Discord. Дозволь особисті повідомлення від учасників сервера й спробуй ще раз.")
    return RedirectResponse("/kino/speed", status_code=303)


@app.get("/kino/speed", response_class=HTMLResponse)
async def speed_page(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    adm = W.dirs.is_admin(W.guild_id(), user["id"])
    tok = K.csrf_token(request)
    ts = ('<section class="kn-sec kn-spd"><h2>Хочеш швидше?</h2>'
          + ('<p class="kn-hint">Ти вже заходиш через Tailscale — це найшвидший шлях.</p>' if K.via_tailnet(request) else
             '<p class="kn-hint">Через Tailscale відео йде набагато швидше, ніж через публічний канал. '
             'Бот напише тобі в Discord, як його налаштувати.</p>'
             f'<form method="post" action="/kino/speed/tailscale"><input type="hidden" name="csrf" value="{esc(tok)}">'
             '<button type="submit" class="kn-btn kn-ghost">Хочу налаштувати Tailscale</button></form>')
          + '</section>')
    body = (K.take_flash(request) + N._head("Тест швидкості", "скільки даних до тебе доходить за секунду")
            + '<section class="kn-sec kn-spd" id="knsp" data-1080="%d" data-4k="%d">' % (MBPS_1080, MBPS_4K)
            + '<p class="kn-lead">Перевіримо, чи вистачить інтернету на кіно. Тест качає дані близько 8 секунд '
              '(це кілька десятків мегабайтів) — вмикай не на мобільному трафіку.</p>'
            + '<div class="kn-spv"><b id="knspv" aria-live="polite">—</b><span>Мбіт/с</span></div>'
            + '<div class="kn-spbar" aria-hidden="true"><i id="knspb"></i></div>'
            + '<p class="kn-spm" id="knspm" role="status">Натисни «Перевірити».</p>'
            + '<p><button type="button" class="kn-btn kn-pri kn-spgo" id="knspgo" data-start>Перевірити</button></p>'
            + '<noscript><p class="muted">Для тесту потрібен JavaScript.</p></noscript></section>'
            + ts
            + (f'<p class="kn-hint kn-flush"><a href="/kino/speed/stats">Статистика швидкості ›</a></p>' if adm else ""))
    return K.kpage("Тест швидкості", body, user)


def _stat_rows(rows: list, key) -> str:
    g: dict = {}
    for r in rows:
        g.setdefault(key(r), []).append(r["mbps"])
    out = []
    for k, v in sorted(g.items(), key=lambda kv: -len(kv[1])):
        few = len(v) < FEW
        out.append(f'<tr><td>{esc(k)}</td><td class="kn-num">{len(v)}</td><td class="kn-num">{_fmt(statistics.mean(v))}</td>'
                   f'<td class="kn-num">{_fmt(statistics.median(v))}</td><td class="kn-num">{_fmt(min(v))}</td>'
                   f'<td class="kn-num">{_fmt(max(v))}</td><td>{"≈ мало даних" if few else ""}</td></tr>')
    return "".join(out)


def _tbl(first: str, rows_html: str) -> str:
    return (f'<div class="kn-tw"><table class="kn-tbl"><thead><tr><th scope="col">{first}</th><th scope="col" class="kn-num">Тестів</th>'
            '<th scope="col" class="kn-num">Середня</th><th scope="col" class="kn-num">Медіана</th>'
            '<th scope="col" class="kn-num">Мін</th><th scope="col" class="kn-num">Макс</th><th scope="col"></th></tr></thead>'
            f'<tbody>{rows_html}</tbody></table></div>')


@app.get("/kino/speed/stats", response_class=HTMLResponse)
async def speed_stats(request: Request):
    user, deny = await K.kgate(request)
    if deny:
        return deny
    if not W.dirs.is_admin(W.guild_id(), user["id"]):                     # адмін = власник сервера або право Administrator / Manage Server
        return K.kpage("Немає доступу", N._head("Статистика швидкості")
                       + '<p class="muted">Ця сторінка лише для адмінів.</p>', user, status=403)
    allr = core.db.q("SELECT * FROM speed_tests ORDER BY ts DESC LIMIT 5000")
    head = N._head("Статистика швидкості", "лише скачування, за 90 днів · Мбіт/с")
    if not allr:
        return K.kpage("Статистика швидкості", head + '<p class="muted">Тестів ще не було.</p>', user)
    last = "".join(
        f'<tr><td>{W.when(r["ts"])}</td><td class="kn-num"><b>{_fmt(r["mbps"])}</b></td><td>{esc(W.dirs.name(r["uid"]))}</td>'
        f'<td class="kn-ip">{esc(r["ip"])}</td><td>{esc(place(r["country"] or "", r["region"] or "", r["city"] or ""))}</td>'
        f'<td>{"вдома" if r["lan"] else "ні"}</td></tr>' for r in allr[:STATS_ROWS])
    body = (head
            + '<section class="kn-sec"><h2>Останні тести</h2><div class="kn-tw"><table class="kn-tbl"><thead><tr>'
              '<th scope="col">Коли</th><th scope="col" class="kn-num">Мбіт/с</th><th scope="col">Хто</th>'
              f'<th scope="col" class="kn-ip">IP</th><th scope="col">Місце</th><th scope="col">Вдома</th></tr></thead><tbody>{last}</tbody></table></div></section>'
            + '<section class="kn-sec"><h2>По людях</h2>' + _tbl("Хто", _stat_rows(allr, lambda r: W.dirs.name(r["uid"]))) + '</section>'
            + '<section class="kn-sec"><h2>По країнах</h2>'
            + _tbl("Країна", _stat_rows(allr, lambda r: r["country"] or "місце невідоме")) + '</section>'
            + '<section class="kn-sec"><h2>По містах</h2>'
            + _tbl("Місто", _stat_rows(allr, lambda r: place(r["country"] or "", r["region"] or "", r["city"] or ""))) + '</section>')
    return K.kpage("Статистика швидкості", body, user)
