"""Сайт статистики серверу: вхід через Discord, доступ — як у бота (адміни + ролі з /setup role-add).

Запуск: venv/bin/uvicorn web:app --host 127.0.0.1 --port 8080
Назовні його виставляє Tailscale Funnel (HTTPS), порт на роутері відкривати не треба.
Фронтенд: static/app2.css, static/app.js, static/chart.umd.min.js (Chart.js 4.4.1, свій, без CDN).
Жодних inline-скриптів і стилів — діє суворий Content-Security-Policy.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import datetime as dt
import hashlib
import hmac
import html
import json
import ipaddress
import os
import re
import secrets
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

import sqlite3

import bot as core  # та сама статистика, що й у Discord (бот при імпорті не запускається)
import fun
import stats_ui
import musiccontrol
import musiclists
import ytm_public
from musicview import music_html
import cs
import pubg
import steam
import gamehub
import liveview
import serverguide
import gamepick
import rustdata
import pubgview
import wot

# Своє з'єднання з базою, яким можна користуватись з будь-якого потоку (сайт лише читає).
core.db.c = sqlite3.connect(core.DB_PATH, isolation_level=None, check_same_thread=False)
core.db.c.row_factory = sqlite3.Row
musiclists.init(core.db)  # таблиці власних плейлистів (ідемпотентно)

API = "https://discord.com/api/v10"
def _client_id_from_token() -> str:
    """Перша частина токена бота — це base64 його ID, а він збігається з Client ID застосунку."""
    try:
        part = (core.TOKEN or "").split(".")[0]
        return base64.b64decode(part + "=" * (-len(part) % 4)).decode()
    except Exception:
        return ""


CLIENT_ID = os.getenv("DISCORD_CLIENT_ID") or _client_id_from_token()
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
WEB_URL = os.getenv("WEB_URL", "http://localhost:8080").rstrip("/")
REDIRECT_URI = WEB_URL + "/callback"
HTTPS = WEB_URL.startswith("https")
ADMIN_BITS = 0x8 | 0x20          # Administrator | Manage Server
# Ролі, які люди беруть самі через бота-адміна (#ролі). Шукаємо за назвою — не перейменовуй їх у Discord.
STATIST_ROLE = "📊 Статист"      # бачить статистику, нічого не змінює, крім своїх ігрових акаунтів
KINOLOH_ROLE = "🍿 Кінолох"      # кінозал: дивитись і додавати до KINOLOH_GB за раз, без видалення
KINOLOH_GB = float(os.getenv("KINOLOH_GB", "10"))
# «Локалка»: кінозал напряму по домашній мережі. Лише для цієї ролі (власника й адмінів автоматично НЕ пускаємо).
# Порівняння за назвою без регістру, емодзі й пробілів; типово приймаємо «Бох» і «Бог».
LAN_ROLE = os.getenv("KINO_LAN_ROLE", "Бох")


def role_key(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalpha())


LAN_ROLE_KEYS = {role_key(LAN_ROLE)} | (set() if os.getenv("KINO_LAN_ROLE") else {"бох", "бог"})
CACHE_TTL = 600                   # с: учасники, канали, ролі з Discord
ACCESS_TTL = 300                  # с: як часто перевіряти, чи доступ досі є
PERIOD_LABEL = {1: "24 години", 7: "Тиждень", 30: "Місяць", 0: "Весь час"}
PERIOD_IN = {1: "за 24 години", 7: "за тиждень", 30: "за місяць", 0: "за весь час"}
STATIC = os.path.join(core.BASE, "static")


def _secret_key() -> str:
    path = os.path.join(core.BASE, "data", "web_secret")
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48))
    with open(path) as f:
        return f.read().strip()


# ─── Статика (з хешем у назві → кеш на рік) ─────────────────────────────────

def _bar_classes() -> str:
    return "".join(f".w{i}{{width:{i}%}}" for i in range(101))


def _load_static() -> dict[str, tuple[bytes, str, str]]:
    out = {}
    for name, ctype in (("liveview.css", "text/css"), ("serverguide.css", "text/css"),
                        ("liveview.js", "text/javascript"), ("serverguide.js", "text/javascript"),
                        ("forest.svg", "image/svg+xml"), ("app2.css", "text/css"), ("gamehub.css", "text/css"),
                        ("gamepick.css", "text/css"), ("pubgview.css", "text/css"), ("stats-mono.css", "text/css"), ("app.js", "text/javascript"),
                        ("chart.umd.min.js", "text/javascript"), ("kino.css", "text/css"),
                        ("kino.js", "text/javascript"), ("hls.min.js", "text/javascript"),
                        ("kino2.css", "text/css"), ("kino2.js", "text/javascript"),
                        ("kinotour.css", "text/css"), ("kinotour.js", "text/javascript"),
                        ("music.css", "text/css"), ("music.js", "text/javascript"), ("musiclists.js", "text/javascript"),
                        ("music-wave.svg", "image/svg+xml"), ("nav.js", "text/javascript"), ("kinospeed.js", "text/javascript")):
        with open(os.path.join(STATIC, name), "rb") as f:
            data = f.read()
        if name == "app2.css":
            data += b"\n" + _bar_classes().encode()
        out[name] = (data, ctype + "; charset=utf-8", hashlib.sha256(data).hexdigest()[:10])
    binary_types = {"woff2": "font/woff2", "png": "image/png", "webp": "image/webp"}
    for name in ("unbounded-cyr.woff2", "unbounded-lat.woff2", "onest-cyr.woff2", "onest-lat.woff2", "kino-icon.png",
                 *(f"kinotour{n}.webp" for n in range(1, 8))):
        with open(os.path.join(STATIC, name), "rb") as f:
            data = f.read()
        out[name] = (data, binary_types[name.rsplit(".", 1)[1]], hashlib.sha256(data).hexdigest()[:10])
    return out


# Вигляд сайту один — «табло» (app2.css); кукі ui і перемикач «старий вигляд» прибрано.
_path = contextvars.ContextVar("path", default="/")


ASSETS = _load_static()


def asset(name: str) -> str:
    return f"/static/{name}?v={ASSETS[name][2]}"


_WSS = " wss://" + WEB_URL.split("://", 1)[-1] if WEB_URL.startswith("https://") else ""
_LAN_BASE = os.getenv("KINO_LAN_URL", "").rstrip("/")
_WSS += " ws://" + _LAN_BASE.split("://", 1)[-1] if _LAN_BASE.startswith("http://") else ""   # «Разом» на LAN-адресі: ws:// свого origin
CSP = ("default-src 'self'; media-src 'self' blob:; img-src 'self' https://image.tmdb.org https://cdn.discordapp.com https://i.ytimg.com https://*.googleusercontent.com https://*.sndcdn.com https://*.steamstatic.com https://*.wgcdn.co https://api.worldoftanks.eu https://api.worldoftanks.com https://api.worldoftanks.asia data:; script-src 'self'; "
       f"style-src 'self'; connect-src 'self'{_WSS}; font-src 'self'; frame-src https://www.youtube-nocookie.com; frame-ancestors 'none'; base-uri 'none'; "
       "form-action 'self'; object-src 'none'")

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


_LAN = tuple(ipaddress.ip_network(n) for n in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12"))
_LAN_OK = ("/kino/m/", "/kino/sv/", "/kino/lanping", "/kino/lan-in")
LAN_COOKIE_TTL = 7 * 86400
LAN_TOKEN_TTL = 60
_LAN_KEY = hashlib.sha256(b"kino-lan|" + _secret_key().encode()).digest()
_lan_used: dict[str, float] = {}               # використані одноразові токени (nonce → термін)


def _lan_sig(payload: str) -> str:
    return hmac.new(_LAN_KEY, payload.encode(), "sha256").hexdigest()[:32]


def lan_token(uid: int) -> str:
    """Підписаний одноразовий токен (≈60 с) для переходу з https-сайту на LAN-адресу."""
    p = f"t.{int(uid)}.{int(time.time()) + LAN_TOKEN_TTL}.{secrets.token_urlsafe(9)}"
    return f"{p}.{_lan_sig(p)}"


def lan_token_uid(tok: str) -> int | None:
    """→ uid, якщо підпис і термін дійсні й токен ще не використаний (спалюємо при першій перевірці)."""
    try:
        kind, uid_s, exp_s, nonce, sig = (tok or "").split(".")
        uid, exp = int(uid_s), int(exp_s)
    except ValueError:
        return None
    if kind != "t" or not hmac.compare_digest(sig, _lan_sig(f"{kind}.{uid_s}.{exp_s}.{nonce}")) or exp < time.time():
        return None
    now = time.time()
    for k in [k for k, v in _lan_used.items() if v < now]:
        del _lan_used[k]
    if nonce in _lan_used:
        return None
    _lan_used[nonce] = exp + 5
    return uid


def is_lan_scope(scope) -> bool:
    """Запит напряму з домашньої мережі (не через Tailscale/Funnel і не з самого сервера)."""
    c = (scope.get("client") or ("", 0))[0]
    if not c:
        return False
    hdr = {k for k, _ in scope.get("headers", ())}
    if b"x-forwarded-for" in hdr or b"tailscale-funnel-request" in hdr:
        return False
    try:
        a = ipaddress.ip_address(c)
    except ValueError:
        return False
    return not a.is_loopback and any(a in n for n in _LAN)


class _LanGate:
    """Усередині LAN-сесії: пускає на /kino* і /static лише людину з LAN-сесією, у якої ЗАРАЗ є роль (перевірка при кожному
    запиті, також для WebSocket). Решта з LAN — 403 у lan_guard (він бачить прапор lan_ok)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            ok = False
            try:
                uid = int((scope.get("session") or {}).get("uid") or 0)
            except (TypeError, ValueError):
                uid = 0
            if uid and (path == "/kino" or path.startswith(("/kino/", "/static/"))):
                await dirs.refresh(guild_id())
                ok = dirs.has_lan_role(uid)
            if ok:
                scope["lan_ok"] = True
            elif scope["type"] == "websocket" and not path.startswith(_LAN_OK):
                await receive()
                await send({"type": "websocket.close", "code": 4403})
                return
        await self.app(scope, receive, send)


class _Sess:
    """Сесія сайту. З домашньої мережі — ОКРЕМА сесія: кукі vm_lan (без Secure — на http інакше не збережеться), інший ключ
    підпису; кукі основного сайту сюди не потрапляє й навпаки."""

    def __init__(self, app):
        self.main = SessionMiddleware(app, secret_key=_secret_key(), session_cookie="vm_session",
                                      max_age=14 * 86400, same_site="lax", https_only=HTTPS)
        self.lan = SessionMiddleware(_LanGate(app), secret_key=_LAN_KEY.hex(), session_cookie="vm_lan",
                                     max_age=LAN_COOKIE_TTL, same_site="lax", https_only=False)

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and is_lan_scope(scope):
            scope["lan_client"] = True
            await self.lan(scope, receive, send)
        else:
            await self.main(scope, receive, send)


@app.middleware("http")
async def lan_guard(request: Request, call_next):
    """Сайт слухає й у домашній мережі (відео для ТВ напряму, без Tailscale). Звідти пускаємо лише потік і перевірку
    зв'язку — решта (вхід, сторінки, API) лише через Tailscale/Funnel, як і раніше."""
    c = request.client.host if request.client else ""
    if c and not request.scope.get("lan_ok") and not request.headers.get("x-forwarded-for") and not request.headers.get("tailscale-funnel-request"):
        try:
            a = ipaddress.ip_address(c)
        except ValueError:
            a = None
        if a and not a.is_loopback and any(a in n for n in _LAN) and not request.url.path.startswith(_LAN_OK):
            return Response("Forbidden", status_code=403)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    _path.set(request.url.path + (f"?{request.url.query}" if request.url.query else ""))
    resp = await call_next(request)
    h = resp.headers
    h["Content-Security-Policy"] = CSP
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "same-origin"
    h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), interest-cohort=()"
    h["Cross-Origin-Opener-Policy"] = "same-origin"
    if HTTPS:
        h["Strict-Transport-Security"] = "max-age=31536000"
    return resp


class _GZip(GZipMiddleware):
    """Відео (кінозал) не стискаємо — марна робота процесора."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith(("/kino/m/", "/kino/speed/dl")):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


app.add_middleware(_GZip, minimum_size=800)
app.add_middleware(_Sess)


@app.get("/static/{name}")
async def static_file(name: str):
    if name not in ASSETS:
        return Response("Not found", status_code=404)
    data, ctype, _ = ASSETS[name]
    return Response(data, media_type=ctype, headers={"Cache-Control": "public, max-age=31536000, immutable"})


# ─── Довідник із Discord (імена, аватарки, канали, ролі) ────────────────────

class Directory:
    def __init__(self):
        self.ts = 0.0
        self.tried = 0.0
        self.lock = asyncio.Lock()
        self.members: dict[int, dict] = {}
        self.channels: dict[int, str] = {}
        self.roles: dict[int, int] = {}
        self.role_names: dict[int, str] = {}
        self.owner = 0
        self.guild_name = "Сервер"
        self.guild_icon = ""

    async def refresh(self, gid: int) -> None:
        if time.time() - self.ts < CACHE_TTL:
            return
        if self.ts:
            # дані вже є — оновлюємо у фоні, а запит іде одразу. Раніше раз на 10 хв усі запити (і шматки відео
            # в кінозалі) чекали кілька запитів до Discord — відео підвисало, кімната розсинхронювалась.
            if not self.lock.locked() and time.time() - self.tried > 30:
                self.tried = time.time()
                task = asyncio.get_running_loop().create_task(self._fetch(gid))
                task.add_done_callback(lambda t: t.cancelled() or not t.exception() or core.log.warning(
                    "directory refresh: %s", t.exception()))
            return
        await self._fetch(gid)

    async def _fetch(self, gid: int) -> None:
        async with self.lock:
            if time.time() - self.ts < CACHE_TTL:
                return
            h = {"Authorization": f"Bot {core.TOKEN}"}
            async with httpx.AsyncClient(timeout=15, headers=h) as c:
                g = (await c.get(f"{API}/guilds/{gid}")).json()
                chans = (await c.get(f"{API}/guilds/{gid}/channels")).json()
                members, after = [], 0
                while True:
                    page_ = (await c.get(f"{API}/guilds/{gid}/members", params={"limit": 1000, "after": after})).json()
                    if not isinstance(page_, list) or not page_:
                        break
                    members += page_
                    if len(page_) < 1000:
                        break
                    after = page_[-1]["user"]["id"]
            if "id" not in g:
                raise RuntimeError("Discord guild fetch failed")
            self.owner = int(g["owner_id"])
            self.guild_name = g.get("name", "Сервер")
            self.guild_icon = (f"https://cdn.discordapp.com/icons/{gid}/{g['icon']}.png?size=64"
                               if g.get("icon") else "")
            self.roles = {int(r["id"]): int(r["permissions"]) for r in g.get("roles", [])}
            self.role_names = {int(r["id"]): r.get("name", "") for r in g.get("roles", [])}
            self.channels = {int(ch["id"]): ch["name"] for ch in chans if isinstance(ch, dict)}
            self.members = {}
            for m in members:
                u = m["user"]
                uid = int(u["id"])
                self.members[uid] = {"name": m.get("nick") or u.get("global_name") or u["username"],
                                     "avatar": u.get("avatar"), "roles": [int(r) for r in m.get("roles", [])],
                                     "user": u["username"], "bot": bool(u.get("bot"))}
            core.MUSIC_BOT_IDS = {uid for uid, m in self.members.items() if m.get("bot")}   # для музичної статистики
            self.ts = time.time()

    def name(self, uid: int) -> str:
        m = self.members.get(uid)
        return m["name"] if m else f"#{str(uid)[-4:]}"

    def avatar(self, uid: int, size: int = 64) -> str:
        m = self.members.get(uid)
        if m and m.get("avatar"):
            return f"https://cdn.discordapp.com/avatars/{uid}/{m['avatar']}.webp?size={size}"
        return f"https://cdn.discordapp.com/embed/avatars/{(uid >> 22) % 6}.png"

    def channel(self, cid: int | None) -> str:
        return self.channels.get(cid or 0, "канал")

    def has_role(self, uid: int, name: str) -> bool:
        m = self.members.get(uid)
        return bool(m) and any(self.role_names.get(r) == name for r in m["roles"])

    def has_lan_role(self, uid: int) -> bool:
        """Роль для «Локалки» (див. LAN_ROLE): без урахування регістру й емодзі. Нема даних про учасника — ні."""
        m = self.members.get(uid)
        return bool(m) and any(role_key(self.role_names.get(r, "")) in LAN_ROLE_KEYS for r in m["roles"])

    def can_see_net(self, uid: int) -> bool:
        """Сторінка «Хто дивиться»: власник і ролі «Бох» та «ГЕЙ БОХ»."""
        m = self.members.get(uid)
        keys = {"бох", "бог", "гейбох"}                  # окремий список: зміна ролі «Локалки» сюди не впливає
        return uid == self.owner or (bool(m) and any(role_key(self.role_names.get(r, "")) in keys for r in m["roles"]))

    def is_admin(self, gid: int, uid: int) -> bool:
        m = self.members.get(uid)
        if not m:
            return False
        if uid == self.owner:
            return True
        perms = self.roles.get(gid, 0)
        for r in m["roles"]:
            perms |= self.roles.get(r, 0)
        return bool(perms & ADMIN_BITS)

    def full_access(self, gid: int, uid: int) -> bool:
        """Адміни й ролі з /setup role-add — бачать і можуть змінювати своє (дні народження, акаунти)."""
        m = self.members.get(uid)
        return bool(m) and (self.is_admin(gid, uid) or bool(set(m["roles"]) & core.db.roles(gid)))

    def can_see(self, gid: int, uid: int) -> bool:
        return self.full_access(gid, uid) or self.has_role(uid, STATIST_ROLE)

    def read_only(self, gid: int, uid: int) -> bool:
        """Бачить статистику лише завдяки ролі Статист: змінювати може тільки свої ігрові акаунти."""
        return not self.full_access(gid, uid) and self.has_role(uid, STATIST_ROLE)


dirs = Directory()
_access: dict[int, tuple[bool, float]] = {}


def guild_id() -> int:
    if os.getenv("GUILD_ID"):
        return int(os.environ["GUILD_ID"])
    r = core.db.q("SELECT guild_id, COUNT(*) n FROM sessions GROUP BY guild_id ORDER BY n DESC LIMIT 1")
    if r:
        return r[0]["guild_id"]
    r = core.db.q("SELECT guild_id FROM settings LIMIT 1")
    return r[0]["guild_id"] if r else 0


# ─── HTML-цеглинки ──────────────────────────────────────────────────────────

esc = html.escape
CUR = ' aria-current="page"'
NUM = ' class="num"'

# Пункт меню: (посилання, назва) або (назва групи, [пункти]) — група розкривається списком.
NAV = [("/", "Огляд"), ("/leaderboard", "Лідерборд"), ("/kino", "🎬 Кіно"),
       ("🎮 Ігри", [("/games", "Усі ігри"), ("/tanks", "Танки"), ("/pubg", "PUBG"), ("/cs", "CS2"),
              ("/games/252490", "Rust"), ("/games/accounts", "🔗 Мої акаунти")]),
       ("/music", "Музика"), ("/records", "Рекорди"),
       ("Ще", [("/graph", "Хто з ким"), ("/history", "Історія"), ("/moderation", "Модерація"), ("/birthdays", "🎂 Дні народження"), ("/guide", "Довідка")])]


H2_EMOJI = re.compile(r'(<h2\b[^>]*>)[^\w\s<&"«(]{1,4}[ \u00a0]+')


def page(title: str, body: str, user: dict | None = None, active: str = "", charts: bool = False,
         status: int = 200) -> HTMLResponse:
    ok = bool(user and not user.get("denied") and status < 400)
    # 404, «нема доступу» та інші помилки статистики — з тією ж шапкою, що решта сайту
    error = status >= 400 and active != "/kino" and not _path.get().startswith("/kino")
    mono = error or (ok and stats_ui.stats_shell(_path.get(), active))
    head_only = ok and not mono and stats_ui.stats_head(_path.get(), active)
    mono_head = mono or head_only       # моно-шапка: і на статистиці, і на «Музиці» (там лише шапка)
    nav = ""
    if user and not user.get("denied"):
        parts = []
        for a, b in NAV:
            if isinstance(b, str):
                label = stats_ui.nav_label(a, b) if mono_head else b
                parts.append(f'<a href="{a}"{CUR if a == active else ""}>{label}</a>')
                continue
            path = _path.get().partition("?")[0].rstrip("/")
            current = path if active == "/games" and any(h == path for h, _ in b) else active
            cur = next((t for h, t in b if h == current), "")
            items = "".join(f'<a href="{h}"{CUR if h == current else ""}>'
                            f'{stats_ui.nav_label("", t) if mono_head else t}</a>' for h, t in b)
            label = f"{a} · {cur}" if not mono_head and cur and a == "Ще" else a
            if mono_head:
                label = stats_ui.nav_label("/games" if a == "🎮 Ігри" else "more", label)
            parts.append(f'<details class="more"><summary{" class=on" if cur else ""}>{label}'
                         f'<span aria-hidden="true"> ▾</span></summary><div class="more-menu">{items}</div></details>')
        links = "".join(parts)
        nav = f'<nav class="nav" aria-label="Розділи сайту">{links}</nav>'
    me = ""
    if user:
        me = (f'<div class="me"><img src="{esc(dirs.avatar(user["id"]))}" alt="" width="28" height="28">'
              f'<span class="name">{esc(dirs.name(user["id"]))}</span><a href="/logout">Вийти</a></div>')
    if mono:
        body = H2_EMOJI.sub(r"\1", body)
    logo = (f'<img src="{esc(dirs.guild_icon)}" alt="" width="32" height="32">' if dirs.guild_icon
            else '<span class="logo" aria-hidden="true">📊</span>')
    scripts = (f'<script src="{asset("chart.umd.min.js")}" defer></script>'
               f'<script src="{asset("app.js")}" defer></script>') if charts else ""
    scripts += f'<script src="{asset("nav.js")}" defer></script>'
    if active == "/music":
        scripts += (f'<link rel="stylesheet" href="{asset("music.css")}">'
                    f'<script src="{asset("music.js")}" defer></script>'
                    f'<script src="{asset("musiclists.js")}" defer></script>')
    module = {"/": "liveview", "/guide": "serverguide"}.get(active)
    if ok and module:
        scripts += (f'<link rel="stylesheet" href="{asset(module + ".css")}">'
                    f'<script src="{asset(module + ".js")}" defer></script>')
    for css in {"/games": ("gamehub.css","gamepick.css"), "/pubg": ("pubgview.css",)}.get(active, ()):
        scripts += f'<link rel="stylesheet" href="{asset(css)}">'
    mono_css = f'\n<link rel="stylesheet" href="{asset("stats-mono.css")}">' if mono_head else ""
    body_open = '<body class="stats-mono">' if mono else ('<body class="stats-head">' if head_only else "<body>")
    fonts = ('<link rel="preload" href="/static/onest-cyr.woff2" as="font" type="font/woff2" crossorigin>'
             '<link rel="preload" href="/static/unbounded-cyr.woff2" as="font" type="font/woff2" crossorigin>')
    if active == "/kino":   # вкладки Кінозалу — зі значком програми «Кінозал» (він же для «На головний екран»)
        icon = (f'<link rel="icon" type="image/png" href="{asset("kino-icon.png")}">\n'
                f'<link rel="apple-touch-icon" href="{asset("kino-icon.png")}">')
    else:
        icon = ("<link rel=\"icon\" href=\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E"
                "%3Ctext y='.9em' font-size='90'%3E%F0%9F%93%8A%3C/text%3E%3C/svg%3E\">")
    doc = f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} · {esc(dirs.guild_name)}</title>
<meta name="robots" content="noindex, nofollow">
<meta name="description" content="Статистика Discord-серверу: час у войсі, лідерборди, рекорди.">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#121110">
{icon}
<link rel="preconnect" href="https://cdn.discordapp.com">{fonts}
<link rel="stylesheet" href="{asset("app2.css")}">{mono_css}
{scripts}
</head>
{body_open}
<a class="skip" href="#main">Перейти до вмісту</a>
<header class="top"><div class="top-in">
<a class="brand" href="/">{logo}<span>{esc(dirs.guild_name)}<small>статистика серверу</small></span></a>
{nav}{me}
</div></header>
<main id="main" tabindex="-1">
{body}
</main>
<footer>Дані збирає бот mon · час — {esc(str(core.TZ))}</footer>
</body>
</html>"""
    return HTMLResponse(doc, status_code=status, headers={"Cache-Control": "no-store"})


def avatar_img(uid: int, size: int = 32) -> str:
    one = next(s for s in (32, 64, 128, 256) if s >= size)
    two = next(s for s in (64, 128, 256, 512) if s >= size * 2)
    u1, u2 = dirs.avatar(uid, one), dirs.avatar(uid, two)
    srcset = f' srcset="{esc(u1)} 1x, {esc(u2)} 2x"' if u1 != u2 else ""
    return (f'<img src="{esc(u2)}"{srcset}'
            f' alt="" width="{size}" height="{size}" loading="lazy" decoding="async">')


def who(uid: int, link: bool = True) -> str:
    inner = f'{avatar_img(uid)}<span title="{esc(dirs.name(uid))}">{esc(dirs.name(uid))}</span>'
    return f'<a class="who" href="/u/{uid}">{inner}</a>' if link else f'<span class="who">{inner}</span>'


def head(title: str, sub: str = "", right: str = "") -> str:
    s = f"<p>{sub}</p>" if sub else ""
    return f'<div class="head"><div><h1>{title}</h1>{s}</div>{right}</div>'


def periods(cur: int, base: str, extra: str = "") -> str:
    links = "".join(f'<a href="{base}?p={p}{extra}"{CUR if p == cur else ""}>{t}</a>'
                    for p, t in PERIOD_LABEL.items())
    return f'<nav class="seg" aria-label="Період">{links}</nav>'


def kpi(label: str, value: str, sub: str = "") -> str:
    s = f'<div class="sub">{sub}</div>' if sub else ""
    return f'<div class="card kpi"><div class="label">{esc(label)}</div><div class="value">{value}</div>{s}</div>'


def delta(cur: float, prev: float) -> str:
    """«▲ 12% до попереднього періоду» — або нічого, якщо порівнювати нема з чим."""
    if not prev:
        return ""
    ch = round((cur - prev) * 100 / prev)
    if ch == 0:
        return '<span class="delta">≈ як минулого разу</span>'
    cls, arrow = ("up", "▲") if ch > 0 else ("down", "▼")
    return f'<span class="delta {cls}">{arrow} {abs(ch)}%</span> до попереднього періоду'


def joke(text: str, small: bool = False) -> str:
    return f'<p class="joke{" small" if small else ""}">{esc(text)}</p>' if text else ""


def empty(text: str, icon: str = "😴") -> str:
    return f'<div class="empty"><span class="big" aria-hidden="true">{icon}</span>{esc(text)}</div>'


def pct_class(v: float, peak: float) -> str:
    return f"w{max(0, min(100, round(v * 100 / peak))) if peak else 0}"


def bar(v: float, peak: float) -> str:
    return f'<div class="bar" aria-hidden="true"><i class="{pct_class(v, peak)}"></i></div>'


def medal(i: int) -> str:
    return core.MEDALS[i] if i < 3 else str(i + 1)


def when(ts: int, fmt: str = "%d.%m %H:%M") -> str:
    return dt.datetime.fromtimestamp(ts, core.TZ).strftime(fmt)


def table(caption: str, head_cells: list[str], rows: list[str], cls: str = "") -> str:
    th = "".join(f'<th scope="col"{NUM if c.startswith("#") else ""}>{esc(c.lstrip("#"))}</th>' if c
                 else '<th scope="col"><span class="sr-only">Шкала</span></th>' for c in head_cells)
    attr = f' class="{cls}"' if cls else ""
    return (f'<div class="tbl-wrap"><table{attr}><caption class="sr-only">{esc(caption)}</caption>'
            f'<thead><tr>{th}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


_chart_n = 0


def json_block(obj) -> str:
    """JSON для <script type="application/json"> — без можливості закрити тег зсередини."""
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def chart(title: str, labels: list[str], seconds: list[float], unit_note: str = "", unit: str = "time",
          tips: list[str] | None = None, sub: str = "", card: bool = True) -> str:
    """Стовпчики (одна серія → без легенди), пік — помаранчевим; поруч таблиця для доступності.

    unit="time": значення в секундах; unit="people": кількість людей (дробова, «в середньому»).
    """
    global _chart_n
    _chart_n += 1
    cid = f"chart{_chart_n}"
    if unit == "time":
        values = [round(s / 60) for s in seconds]
        show = lambda v: core.fmt_dur(v) if v else "—"  # noqa: E731
        col = "Час"
    else:
        values = [round(v, 1) for v in seconds]
        show = lambda v: f"~{v:.1f}" if v else "—"  # noqa: E731
        col = "Людей"
    payload = {"labels": labels, "values": values, "label": title, "unit": unit}
    if tips:
        payload["tips"] = tips
    peak_i = max(range(len(values)), key=values.__getitem__) if values else -1
    rows = "".join(f'<tr><th scope="row">{esc(l)}</th><td class="num">{esc(show(s))}</td></tr>'
                   for l, s in zip(labels, seconds))
    peak_note = (f'<p class="legend-note"><span class="sw peak" aria-hidden="true"></span>пік — {esc(labels[peak_i])}'
                 f' · {esc(show(seconds[peak_i]))}{(" · " + esc(unit_note)) if unit_note else ""}</p>'
                 if values and values[peak_i] else "")
    inner = (f'<div class="chart"><canvas id="{cid}" role="img" aria-label="{esc(title)}: стовпчикова діаграма, '
             f'точні значення — у таблиці нижче"></canvas></div>'
             f'<script type="application/json" data-chart="{cid}">{json_block(payload)}</script>{peak_note}'
             f'<details class="table-view"><summary>Показати таблицею</summary>'
             f'<table><caption class="sr-only">{esc(title)}</caption><thead><tr><th scope="col">Період</th>'
             f'<th scope="col" class="num">{col}</th></tr></thead><tbody>{rows}</tbody></table></details>')
    if not card:
        return inner
    return (f'<figure class="card"><figcaption><h2>{esc(title)}</h2>{f"<p class=muted>{esc(sub)}</p>" if sub else ""}'
            f'</figcaption>{inner}</figure>')


def heatmap(rows, now: int, title: str, hid: str) -> str:
    """Теплова карта за рік, як на GitHub: стовпчик — тиждень, рядок — день тижня, колір — скільки у войсі."""
    today = core.local_date(now)
    start = today - dt.timedelta(days=today.weekday() + 52 * 7)   # понеділок 53 тижні тому
    t0 = int(dt.datetime.combine(start, dt.time(), core.TZ).timestamp())
    days = core.per_day(rows, t0, now)
    vals = sorted(v for d, v in days.items() if v >= 60 and d >= start)
    if not vals:
        return ""
    cuts = [vals[min(len(vals) - 1, int(len(vals) * q))] for q in (0.25, 0.5, 0.75)]
    cell, gap, left, top = 11, 3, 26, 16
    step = cell + gap
    rects, months = [], []
    last_month = None
    for i in range((today - start).days + 1):
        d = start + dt.timedelta(days=i)
        col, row = i // 7, d.weekday()
        v = days.get(d, 0) if days.get(d, 0) >= 60 else 0
        lvl = 0 if not v else 1 + sum(v > c for c in cuts)
        x, y = left + col * step, top + row * step
        label = f'{d.strftime("%d.%m.%Y")} · {core.fmt_dur(v) if v else "нікого"}'
        rects.append(f'<rect class="hm l{lvl}" x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2">'
                     f'<title>{esc(label)}</title></rect>')
        if d.month != last_month and row == 0:
            last_month = d.month
            if col < 52:
                months.append(f'<text class="hm-t" x="{x}" y="10">{MONTHS_SHORT[d.month - 1]}</text>')
    wd = "".join(f'<text class="hm-t" x="0" y="{top + r * step + 9}">{core.WEEKDAYS[r]}</text>' for r in (0, 2, 4))
    w, h = left + 53 * step, top + 7 * step
    active = len(vals)
    best_d = max(days, key=days.get)
    summary = (f"Активних днів: {active} з {(today - start).days + 1}. "
               f"Найдовший день — {best_d.strftime('%d.%m.%Y')}, {core.fmt_dur(days[best_d])}.")
    legend = "".join(f'<span class="hm-sw l{i}" aria-hidden="true"></span>' for i in range(5))
    return (f'<section class="card" aria-labelledby="{hid}"><h2 id="{hid}">{esc(title)}'
            f'<span class="hint">{esc(core.plural(active, "активний день", "активні дні", "активних днів"))}</span></h2>'
            f'<div class="hm-wrap"><svg class="heatmap" viewBox="0 0 {w} {h}" role="img" aria-label="{esc(title)}. {esc(summary)}">'
            f'{"".join(months)}{wd}{"".join(rects)}</svg></div>'
            f'<p class="legend-note hm-legend">менше {legend} більше · {esc(summary)}</p></section>')


MONTHS_SHORT = ["січ", "лют", "бер", "кві", "тра", "чер", "лип", "сер", "вер", "жов", "лис", "гру"]


def forecast_card(gid: int, now: int) -> str:
    expected, chance, n = core.forecast(gid, now)
    headline = core.forecast_headline(expected, chance, n, now)
    if not headline:
        return ""
    tips = [f"у {round(c * n)} з {n} тижнів хтось був" for c in chance]
    sub = (f"За {core.plural(n, 'минулий такий день', 'минулі такі дні', 'минулих таких днів')} — "
           f"скільки людей у середньому сиділо в кожній годині (хоча б 10 хв)")
    return (f'<section class="card forecast" aria-labelledby="fc-h"><h2 id="fc-h">🔮 Прогноз на сьогодні</h2>'
            f'<p class="fc-head">{esc(headline)}</p><p class="muted small">{esc(sub)}</p>'
            + chart("Очікувана кількість людей по годинах", [f"{h:02d}" for h in range(24)], expected,
                    unit="people", tips=tips, card=False)
            + "</section>")


def hours_charts(rows, since: int, now: int) -> str:
    hours, wdays = core.spread(rows, since, now)
    return ('<div class="grid g2">'
            + chart("По годинах доби", [f"{h:02d}" for h in range(24)], hours)
            + chart("По днях тижня", core.WEEKDAYS, wdays) + "</div>")


def daily_chart(rows, since: int, now: int, title: str = "Час у войсі по днях") -> str:
    if not rows:
        return ""
    start = max(since, min(r["start"] for r in rows), now - 90 * 86400)
    days = core.per_day(rows, start, now)
    d0, d1 = core.local_date(start), core.local_date(now)
    dates = [d0 + dt.timedelta(days=i) for i in range((d1 - d0).days + 1)]
    return chart(title, [d.strftime("%d.%m") for d in dates], [days.get(d, 0) for d in dates])


MENTION = re.compile(r"<([@#])(\d+)>")


def event_html(e) -> str:
    """Опис події з бота: <@id> → посилання на профіль, <#id> → назва каналу, **…** → жирний."""
    raw = core.describe(e["kind"], e["user_id"], e["actor_id"], e["channel_id"], e["other_channel_id"], e["duration"])
    parts, last = [], 0
    for m in MENTION.finditer(raw):
        parts.append(esc(raw[last:m.start()]))
        i = int(m.group(2))
        parts.append(f'<a href="/u/{i}">{esc(dirs.name(i))}</a>' if m.group(1) == "@"
                     else f"<b>#{esc(dirs.channel(i))}</b>")
        last = m.end()
    parts.append(esc(raw[last:]))
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", "".join(parts))


# ─── Доступ ─────────────────────────────────────────────────────────────────

async def current_user(request: Request) -> dict | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    gid = guild_id()
    await dirs.refresh(gid)
    ok, ts = _access.get(uid, (False, 0))
    if time.time() - ts > ACCESS_TTL:
        ok = dirs.can_see(gid, uid)
        _access[uid] = (ok, time.time())
    return {"id": uid} if ok else {"id": uid, "denied": True}


async def gate(request: Request):
    """→ (user, None) або (None, відповідь-редірект / відмова)."""
    user = await current_user(request)
    if not user:
        return None, RedirectResponse("/login-page")
    if user.get("denied"):
        return None, page("Немає доступу", f"""<div class="card center-card"><span class="big" aria-hidden="true">🔒</span>
<h1>Немає доступу</h1>
<p>Візьми роль <b>📊 Статист</b> у каналі <b>#ролі</b> в Discord — і статистика відкриється (оновлюється до 5 хвилин).</p>
<p class="muted">Ти увійшов(-ла) як {esc(dirs.name(user["id"]))}.</p>
<p><a class="btn sec" href="/logout">Вийти</a></p></div>""", user, status=403)
    return user, None


def period_arg(request: Request, default: int = 7) -> int:
    try:
        p = int(request.query_params.get("p", default))
    except ValueError:
        p = default
    return p if p in PERIOD_LABEL else default


# ─── Вхід через Discord ─────────────────────────────────────────────────────

DISCORD_SVG = ('<svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path fill="currentColor" '
               'd="M20.3 4.4A19.8 19.8 0 0 0 15.4 3l-.6 1.3a18.3 18.3 0 0 0-5.5 0L8.6 3a19.7 19.7 0 0 0-4.9 1.5C.6 9.1-.3 13.6.1 '
               '18.1a19.9 19.9 0 0 0 6 3l1.3-2a12.9 12.9 0 0 1-2-1l.5-.4a14.2 14.2 0 0 0 12.2 0l.5.4a12.9 12.9 0 0 1-2 1l1.3 2a19.8 '
               '19.8 0 0 0 6-3c.5-5.2-.9-9.7-3.7-13.7ZM8 15.3c-1.2 0-2.2-1.1-2.2-2.4S6.8 10.5 8 10.5s2.2 1.1 2.2 2.4-1 2.4-2.2 '
               '2.4Zm8 0c-1.2 0-2.2-1.1-2.2-2.4s1-2.4 2.2-2.4 2.2 1.1 2.2 2.4-1 2.4-2.2 2.4Z"/></svg>')


@app.get("/login-page", response_class=HTMLResponse)
async def login_page(request: Request):
    try:
        await dirs.refresh(guild_id())
    except Exception:  # noqa: BLE001 — сторінка входу має відкриватись завжди
        pass
    import kinoweb as K          # вхід за ніком + підтвердження в ЛС — той самий, що в кінозалі
    if request.session.get("uid"):
        return RedirectResponse("/")
    tok = K.csrf_token(request)
    err = ('<p class="k-err">Такого ніка серед людей з доступом не знайшлось — перевір написання.</p>'
           if request.query_params.get("e") == "nick" else "")
    resp = K.kpage("Вхід", f"""<div class="card center-card k-login"><span class="big" aria-hidden="true">🎧</span>
<h1>Статистика серверу</h1>
<p>Хто, коли і скільки сидів у войсі, лідерборди, рекорди й музика. Вхід — для адмінів і ролей з доступом.</p>
<p class="muted">Введи свій нік — mon надішле тобі в Discord кнопку підтвердження.</p>{err}
<form method="post" action="/kino/login" class="k-nick"><input type="hidden" name="csrf" value="{esc(tok)}">
<input type="hidden" name="next" value="/">
<input name="nick" required autocomplete="username" autocapitalize="none" spellcheck="false"
 placeholder="Твій нік у Discord" aria-label="Твій нік у Discord"><button type="submit">Увійти</button></form>
<p class="muted small">або</p>
<p><a class="btn" href="/login">{DISCORD_SVG}Увійти через Discord</a></p>
<p class="muted small">Бот бачить лише твоє ім'я та аватарку — більше нічого.</p>
</div>""", None)
    # шапка без меню — зі знаком того, куди людина заходить: статистика, а не «Кінозал»
    doc = resp.body.decode().replace('<span class="kn-k">К</span><span>Кінозал</span>',
                                     f'<span class="kn-k" aria-hidden="true">📊</span><span>{esc(dirs.guild_name)}</span>', 1)
    return HTMLResponse(doc.replace('class="kn-plainlogo" href="/kino" aria-label="Кінозал"',
                                    f'class="kn-plainlogo" href="/" aria-label="{esc(dirs.guild_name)}"', 1),
                        headers={"Cache-Control": "no-store"})


@app.get("/login")
async def login(request: Request):
    if not CLIENT_SECRET:
        return page("Налаштування", '<div class="card center-card"><h1>Ще не налаштовано</h1>'
                    '<p>У <code>.env</code> бракує <code>DISCORD_CLIENT_SECRET</code>.</p></div>', status=503)
    state = secrets.token_urlsafe(24)
    request.session["state"] = state
    nxt = request.query_params.get("next", "")
    if nxt.startswith("/") and not nxt.startswith("//") and chr(92) not in nxt:
        request.session["next"] = nxt
    q = urlencode({"client_id": CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT_URI,
                   "scope": "identify", "state": state, "prompt": "none"})
    return RedirectResponse(f"https://discord.com/oauth2/authorize?{q}")


@app.get("/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    expected = request.session.pop("state", None)
    nxt = request.session.pop("next", "/")
    if not code or not expected or not secrets.compare_digest(state, expected):
        return RedirectResponse("/login-page")
    async with httpx.AsyncClient(timeout=15) as c:
        tok = await c.post(f"{API}/oauth2/token", data={
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "authorization_code",
            "code": code, "redirect_uri": REDIRECT_URI})
        if tok.status_code != 200:
            return page("Помилка входу", '<div class="card center-card"><h1>Не вдалося увійти</h1>'
                        '<p><a class="btn" href="/login">Спробувати ще раз</a></p></div>', status=400)
        me = (await c.get(f"{API}/users/@me",
                          headers={"Authorization": f"Bearer {tok.json()['access_token']}"})).json()
    request.session.clear()
    request.session["uid"] = int(me["id"])
    _access.pop(int(me["id"]), None)
    return RedirectResponse(nxt)


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login-page")


@app.get("/healthz")
async def healthz():
    return Response("ok")


@app.exception_handler(404)
async def not_found(request: Request, exc):
    if request.url.path.startswith("/kino"):
        import kinonew
        r = await kinonew.kino_error(request, 404)
        if r is not None:
            return r
    try:
        user = await current_user(request)
    except Exception:  # noqa: BLE001 — 404 має відкриватись і без меню
        user = None
    return page("Не знайдено", '<div class="card center-card"><span class="big" aria-hidden="true">🕳️</span>'
                '<h1>Такої сторінки нема</h1><p><a class="btn" href="/">На головну</a></p></div>', user, status=404)


@app.exception_handler(Exception)
async def server_error(request: Request, exc):
    import secrets
    request.state.err_ref = secrets.token_hex(2).upper()            # той самий код — на сторінці помилки і в журналі з трасуванням
    core.log.exception("web error [%s] on %s", request.state.err_ref, request.url.path)
    if request.url.path.startswith("/kino"):
        try:
            import kinonew
            r = await kinonew.kino_error(request, 500)
            if r is not None:
                return r
        except Exception:  # noqa: BLE001 — обробник 500 не має сам падати: далі проста картка
            core.log.exception("kino error page failed [%s]", request.state.err_ref)
    return page("Помилка", '<div class="card center-card"><span class="big" aria-hidden="true">🛠️</span>'
                '<h1>Щось зламалось</h1><p>Спробуй оновити сторінку за хвилину.</p></div>', status=500)


# ─── Сторінки ───────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Огляд", overview_html(guild_id(), period_arg(request)), user, "/", charts=True)


@app.get("/guide", response_class=HTMLResponse)
async def server_guide(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Довідка", serverguide.render(), user, "/guide")


@app.get("/overview/live", response_class=HTMLResponse)
async def overview_live(request: Request):
    _, deny = await gate(request)
    headers = {"Cache-Control": "no-store"}
    if deny:
        return Response(status_code=403, headers=headers)
    return HTMLResponse(liveview.render(guild_id(), core.now_ts()), headers=headers)


def podium(items: list[tuple[int, str]]) -> str:
    """Топ-3: друге, перше, третє місце."""
    order = [1, 0, 2][:len(items)] if len(items) >= 2 else [0]
    cells = ""
    for i in order:
        if i >= len(items):
            continue
        uid, value = items[i]
        cells += (f'<a class="p p{i + 1}" href="/u/{uid}"><span class="medal" aria-hidden="true">{core.MEDALS[i]}</span>'
                  f'{avatar_img(uid, 72 if i == 0 else 56)}<span class="sr-only">{i + 1} місце: </span>'
                  f'<span class="n" title="{esc(dirs.name(uid))}">{esc(dirs.name(uid))}</span><span class="t">{esc(value)}</span></a>')
    return f'<div class="podium">{cells}</div>'


def overview_html(gid: int, p: int) -> str:
    now = core.now_ts()
    since = core.since_for(p, now)
    rows = core.session_rows(gid, since, now)
    times = core.per_user_time(gid, since, now)
    total = sum(times.values())
    hours, wdays = core.spread(rows, since, now)
    joins = core.count_events(gid, since, ("join",))
    prev_total = prev_people = prev_joins = 0
    if p:
        ps = since - (now - since)
        prev = core.per_user_time(gid, ps, since)
        prev_total, prev_people = sum(prev.values()), len(prev)
        prev_joins = core.count_events(gid, ps, ("join",)) - joins
    used: set = set()
    peak_h = max(range(24), key=hours.__getitem__) if total else None
    out = [f'<div class="head stats-overview-anchor" id="overview-stats"><div><h2>Статистика {PERIOD_IN[p]}</h2>'
           f'<p>Хто й скільки часу провів у голосових каналах</p></div>{periods(p, "/", "#overview-stats")}</div>']
    out.append('<section class="grid kpis" aria-label="Головні цифри">'
               + kpi("Разом у войсі", esc(core.fmt_dur(total)), delta(total, prev_total))
               + kpi("Людей", str(len(times)), delta(len(times), prev_people))
               + kpi("Заходів", str(joins), delta(joins, prev_joins))
               + kpi("Пікова година", f"{peak_h:02d}:00" if peak_h is not None else "—",
                     f"найактивніший день — {core.WEEKDAYS[max(range(7), key=wdays.__getitem__)]}" if total else "")
               + "</section>")
    server_joke = joke(fun.time_joke(total, "server", used))
    forecast = forecast_card(gid, now)

    top = sorted(times.items(), key=lambda kv: kv[1], reverse=True)[:20]
    peak = top[0][1] if top else 1
    trs = [f'<tr><td class="rank">{medal(i)}</td><td>{who(u)}</td><td>{bar(t, peak)}</td>'
           f'<td class="num">{esc(core.fmt_dur(t))}</td><td class="num small">'
           f'{"🔥 " + str(s) if (s := core.user_streak(gid, u)[0]) >= 2 else ""}</td></tr>'
           for i, (u, t) in enumerate(top)]
    top_html = (podium([(u, core.fmt_dur(t)) for u, t in top[:3]])
                + table("Топ за часом у войсі", ["Місце", "Хто", "", "#Час", "#Стрік"], trs[3:],
                        "stats-rank-table stats-streak-table") if len(top) > 3
                else podium([(u, core.fmt_dur(t)) for u, t in top[:3]])) if top else empty("Поки нікого")
    lead = joke(fun.time_joke(top[0][1], "total", used), small=True) if top else ""
    pairs = core.overlaps(rows, since, now)
    prs = [f'<tr><td>{who(a)}</td><td>{who(b)}</td><td class="num">{esc(core.fmt_dur(t))}</td></tr>'
           for (a, b), t in sorted(pairs.items(), key=lambda kv: kv[1], reverse=True)[:6]]
    pj = joke(fun.time_joke(max(pairs.values()), "together", used), small=True) if pairs else ""
    ranking = ('<section class="card stats-overview-anchor" id="overview-rank" aria-labelledby="top-h">'
               f'<h2 id="top-h">🏆 Хто найбільше сидить</h2>{top_html}{lead}</section>')
    pair_data = (table("Пари за спільним часом", ["Хто", "З ким", "#Разом"], prs, "stats-pair-table")
                 if prs else empty("Поки всі поодинці", "🧍"))
    pair_list = ('<section class="card" aria-labelledby="pair-h"><h2 id="pair-h">💞 Хто з ким сидить</h2>'
                 f'{pair_data}{pj}</section>')
    daily = daily_chart(rows, since, now)
    yearly = heatmap(core.session_rows(gid, now - 372 * 86400, now), now,
                     "🗓️ Активність сервера за рік", "hm-srv")
    jumps = [(("overview-forecast", "Прогноз") if forecast else None),
             ("overview-live", "Зараз на сервері"), ("overview-rank", "Лідерборд"),
             ("overview-charts", "Графіки"), (("overview-year", "За рік") if yearly else None)]
    links = "".join(f'<a href="#{jump[0]}">{jump[1]}</a>' for jump in jumps if jump)
    if forecast:
        forecast = f'<div class="stats-overview-anchor" id="overview-forecast">{forecast}</div>'
    year_block = f'<div class="stats-overview-anchor" id="overview-year">{yearly}</div>' if yearly else ""
    return (liveview.render(gid, now) + out[0] + f'<nav class="stats-jump" aria-label="Блоки огляду">{links}</nav>'
            + '<div class="stats-overview">' + out[1]
            + stats_ui.overview_columns([("forecast", forecast), ("daily", daily),
                                       ("pairs", pair_list if len(top) >= 12 else "")],
                                      [("rank", ranking)])
            + f'<div class="stats-overview-anchor" id="overview-charts">{hours_charts(rows, since, now)}</div>'
            + ("" if len(top) >= 12 else pair_list) + year_block + server_joke + "</div>")


@app.get("/graph", response_class=HTMLResponse)
async def graph(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Хто з ким", graph_html(guild_id(), period_arg(request, 30)), user, "/graph", charts=True)


def graph_html(gid: int, p: int) -> str:
    """Павутинка: люди — вузли, спільний час в одному каналі — товщина лінії."""
    now = core.now_ts()
    since = core.since_for(p, now)
    rows = core.session_rows(gid, since, now)
    pairs = {k: t for k, t in core.overlaps(rows, since, now).items() if t >= 600}
    top_pairs = sorted(pairs.items(), key=lambda kv: kv[1], reverse=True)[:80]
    times = core.per_user_time(gid, since, now)
    ids = sorted({u for (a, b), _ in top_pairs for u in (a, b)}, key=lambda u: -times.get(u, 0))
    out = [head(f"Хто з ким {PERIOD_IN[p]}", "Чим товща лінія — тим довше люди сиділи разом в одному каналі",
                periods(p, "/graph"))]
    if not top_pairs:
        return "".join(out) + f'<section class="card">{empty("Поки всі сидять поодинці", "🧍")}</section>'
    index = {u: i for i, u in enumerate(ids)}
    data = {
        "nodes": [{"id": str(u), "n": dirs.name(u), "a": dirs.avatar(u, 64), "t": core.fmt_dur(times.get(u, 0)),
                   "w": times.get(u, 0)} for u in ids],
        "edges": [{"s": index[a], "t": index[b], "w": t, "l": core.fmt_dur(t)} for (a, b), t in top_pairs],
    }
    trs = [f'<tr><td class="rank">{medal(i)}</td><td>{who(a)}</td><td>{who(b)}</td><td class="num">{esc(core.fmt_dur(t))}</td></tr>'
           for i, ((a, b), t) in enumerate(top_pairs[:30])]
    best = top_pairs[0]
    out.append(joke(f"{dirs.name(best[0][0])} і {dirs.name(best[0][1])} — найміцніша пара: "
                    + fun.time_joke(best[1], "together", set())))
    out.append(f'<section class="card graph-card" aria-labelledby="g-h"><h2 id="g-h">🕸️ Павутинка'
               f'<span class="hint">{len(ids)} людей · {len(top_pairs)} зв\'язків</span></h2>'
               f'<div class="graph" id="graph" role="group" aria-label="Граф: хто з ким сидить. '
               f'Обери людину, щоб підсвітити її зв\'язки; повторно — профіль. Те саме — у таблиці нижче.">'
               f'<p class="muted graph-wait">Малюю павутинку…</p></div>'
               f'<script type="application/json" data-graph="graph">{json_block(data)}</script>'
               f'<p class="legend-note">Торкнись людини або наведи на неї курсор — підсвітяться її зв\'язки. '
               f'Ще дотик чи клік — профіль. Вузли можна перетягувати.</p></section><div class="stack"></div>'
               f'<section class="card" aria-labelledby="gp-h"><h2 id="gp-h">💞 Найміцніші пари</h2>'
               f'{table("Пари за спільним часом", ["Місце", "Хто", "З ким", "#Разом"], trs, "stats-pair-table stats-graph-pairs")}</section>')
    return "".join(out)


def game_img(appid: int, name: str, w: int = 92, h: int = 35) -> str:
    url = steam.capsule(appid)
    return (f'<img class="cap" src="{esc(url)}" alt="" width="{w}" height="{h}" loading="lazy" decoding="async">'
            if url else '<span class="cap cap-none" aria-hidden="true">🎮</span>')


def game_cell(appid: int, name: str) -> str:
    return f'<a class="game" href="/games/{appid}">{game_img(appid, name)}<span>{esc(name)}</span></a>'


def now_playing(gid: int, now: int, uid: int | None = None) -> list:
    rows = [r for r in core.game_rows(gid, now - 1, now, uid) if r["live"]]
    return sorted(rows, key=lambda r: r["start"])


def steam_section(gid: int, uid: int, since: int, now: int, p: int) -> str:
    links = core.steam_links_of(gid, uid)
    if not links:
        return ""
    live = now_playing(gid, now, uid)
    head_ = ", ".join(f'<a href="{esc(steam.profile_url(a["steam_id"]))}" rel="noopener noreferrer">'
                      f'{esc(a["persona"] or "профіль Steam")}</a>' for a in links)
    link = {"public": any(a["public"] for a in links)}
    parts = []
    if live:
        r = live[0]
        parts.append(f'<p class="playing"><span class="live-dot" aria-hidden="true"></span>Зараз грає: '
                     f'{game_cell(r["appid"], r["name"])} <span class="muted">з {when(r["start"], "%H:%M")}</span></p>')
    period = sorted(core.per_game_time(gid, since, now, uid).items(), key=lambda kv: -kv[1][1])[:8]
    peak = period[0][1][1] if period else 1
    rows_p = [f'<tr><td>{game_cell(a, n)}</td><td>{bar(t, peak)}</td><td class="num">{esc(core.fmt_dur(t))}</td></tr>'
              for a, (n, t) in period]
    lib = core.steam_library_of(gid, uid)
    total = sum(r["forever"] for r in lib) * 60
    lpeak = lib[0]["forever"] if lib else 1
    rows_l = [f'<tr><td>{game_cell(r["appid"], r["name"])}</td><td>{bar(r["forever"], lpeak)}</td>'
              f'<td class="num">{esc(core.fmt_hours(r["forever"]))}</td></tr>' for r in lib[:10]]
    recent = sorted((r for r in lib if r["two_weeks"]), key=lambda r: -r["two_weeks"])[:10]
    rpeak = recent[0]["two_weeks"] if recent else 1
    rows_r = [f'<tr><td>{game_cell(r["appid"], r["name"])}</td><td>{bar(r["two_weeks"], rpeak)}</td>'
              f'<td class="num">{esc(core.fmt_hours(r["two_weeks"]))}</td></tr>' for r in recent]
    left = (table("Ігри за останні 2 тижні", ["Гра", "", "#Час"], rows_r)
            + f'<p class="muted small">Разом {esc(core.fmt_hours(sum(r["two_weeks"] for r in recent)))} — дані Steam</p>'
            if rows_r else empty("За останні 2 тижні Steam не бачив ігор" if lib
                                 else "Бібліотека прихована або ще завантажується", "🎮"))
    if rows_p:
        left += f'<h3>Бот бачив {PERIOD_IN[p]}</h3>' + table(f"Ігри {PERIOD_IN[p]}", ["Гра", "", "#Час"], rows_p)
    elif not link["public"]:
        left += '<p class="muted small">Профіль Steam закритий — Steam не каже, у що людина грає.</p>'
    right = (table("Бібліотека Steam за годинами", ["Гра", "", "#Усього"], rows_l)
             + joke(fun.time_joke(total, "total", set()), small=True) if rows_l
             else empty("Бібліотека прихована або ще завантажується", "🔒"))
    return (f'<div class="stack"></div><section class="card" aria-labelledby="st-h"><h2 id="st-h">🎮 Steam · {head_}'
            f'<span class="hint">{esc(core.fmt_hours(total // 60)) + " у Steam за весь час" if total else ""}</span></h2>'
            + "".join(parts)
            + f'<div class="grid g2"><div><h3>🔥 Останні 2 тижні</h3>{left}</div>'
              f'<div><h3>Найбільше годин у Steam</h3>{right}</div></div></section>')


@app.get("/games/pick", response_class=HTMLResponse)
async def game_picker(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("У що зіграти?", gamepick.picker(request, guild_id(), int(user["id"])), user, "/games")


@app.post("/games/pick/vote")
async def game_vote(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    form = await kinoweb.post_form(request)
    if not form:
        return Response("Онови сторінку", status_code=403)
    users = {int(u) for u in form.get("u", []) if u.isascii() and u.isdigit() and len(u)<=20}
    request.session["game_vote"] = await gamepick.vote(guild_id(), int(user["id"]), users, form.get("app", []))
    return RedirectResponse("/games/pick?" + urlencode({"pick":1,"u":sorted(users)},doseq=True),303)


@app.post("/games/252490/server")
async def rust_server(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    try:
        form = await kinoweb.post_form(request)
    except TypeError:  # не-ASCII значення CSRF
        form = None
    if not form:
        return HTMLResponse('<a href="/games/252490#rust-servers">Повернися на сторінку Rust</a>'
                            ' та спробуй ще раз.', status_code=403)
    game = form.get("game_id", [""])[0]
    label = form.get("label", [""])[0].strip()
    period = form.get("p", ["7"])[0]
    if period not in {str(p) for p in PERIOD_LABEL}:
        period = "7"
    ok = (game.isascii() and game.isdigit() and len(game) <= 19 and 0 < int(game) < 2**63
          and rustdata.assign(core.db.c, guild_id(), int(user["id"]), int(game), label))
    request.session["rust_msg"] = (("Назву сервера збережено." if label else "Назву сервера прибрано.")
                                   if ok else "Вибери свою завершену сесію без даних про сервер від Steam. "
                                   "Назва може містити до 80 символів без «<» і «>».")
    return RedirectResponse(f"/games/252490?p={period}#rust-servers", 303)


@app.get("/games/{appid:int}", response_class=HTMLResponse)
async def game_profile(request: Request, appid: int):
    user, deny = await gate(request)
    if deny:
        return deny
    if not 0 < appid < 2**63:
        return page("Не знайдено", NO_GAME, user, "/games", status=404)
    body = gamehub.profile(guild_id(), int(user["id"]), period_arg(request), appid, request=request)
    return page("Гра" if body else "Не знайдено", body or NO_GAME, user, "/games", status=200 if body else 404)


NO_GAME = ('<div class="card center-card"><span class="big" aria-hidden="true">🕳️</span>'
           '<h1>Гру не знайдено</h1><p><a class="btn" href="/games">До ігор</a></p></div>')


@app.get("/games", response_class=HTMLResponse)
async def games_page(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Ігри", games_html(guild_id(), period_arg(request), int(user["id"])), user, "/games")


def games_html(gid: int, p: int, uid: int = 0) -> str:
    now = core.now_ts()
    since = core.since_for(p, now)
    out = [head(f"Ігри {PERIOD_IN[p]}", "У що грають люди зі Steam, хто найбільше і з ким разом", periods(p, "/games"))]
    links = core.db.q("SELECT * FROM steam_links WHERE guild_id=? ORDER BY ts", (gid,))
    if not steam.KEY or not links:
        how = ("Адмін має вписати <code>STEAM_API_KEY</code> у <code>.env</code> бота (ключ безкоштовний: "
               '<a href="https://steamcommunity.com/dev/apikey" rel="noopener noreferrer">steamcommunity.com/dev/apikey</a>), '
               "а потім прив'язати акаунти: <code>/steam link посилання @людина</code>." if not steam.KEY else
               "Прив'яжи Steam прямо тут — сторінка <a href='/games/accounts'>🔗 Ігрові акаунти</a> — або в Discord: <code>/steam link посилання</code>.")
        return "".join(out) + f'<section class="card center-card"><span class="big" aria-hidden="true">🎮</span><p>{how}</p></section>'

    out.append(gamehub.hub(gid,uid,p))
    games = sorted(core.per_game_time(gid, since, now).items(), key=lambda kv: -kv[1][1])
    if not games:
        out.append(f'<section class="card">{empty(f"Бот рахує ігри з моменту привʼязки акаунтів — {PERIOD_IN[p]} поки нічого", "🎮")}</section>')
    else:
        total = sum(t for _, (_, t) in games)
        out.append(joke(f"Разом {core.fmt_dur(total)} в іграх — " + fun.time_joke(total, "total", set())))
        rows = core.game_rows(gid, since, now)
        who_plays: dict[int, set] = {}
        for r in rows:
            who_plays.setdefault(r["appid"], set()).add(r["user_id"])
        peak = games[0][1][1]
        trs = [f'<tr><td class="rank">{medal(i)}</td><td>{game_cell(a, n)}</td><td>{bar(t, peak)}</td>'
               f'<td class="num">{esc(core.fmt_dur(t))}</td><td class="num">{len(who_plays.get(a, ()))}</td></tr>'
               for i, (a, (n, t)) in enumerate(games[:20])]
        players = sorted(core.per_user_game_time(gid, since, now).items(), key=lambda kv: -kv[1])[:15]
        ppeak = players[0][1] if players else 1
        prs = [f'<tr><td class="rank">{medal(i)}</td><td>{who(u)}</td><td>{bar(t, ppeak)}</td>'
               f'<td class="num">{esc(core.fmt_dur(t))}</td></tr>' for i, (u, t) in enumerate(players)]
        duo = [c for c in core.coplay(gid, since, now) if c[3] >= 600][:10]
        drs = [f'<tr><td>{who(a)}</td><td>{who(b)}</td><td>{esc(g)}</td><td class="num">{esc(core.fmt_dur(t))}</td></tr>'
               for a, b, g, t in duo]
        out.append(f'<section class="card" aria-labelledby="gt-h"><h2 id="gt-h">🏆 Що грали {PERIOD_IN[p]}<span class="hint">бот бачить з моменту привʼязки</span></h2>'
                   f'{table("Ігри за часом", ["Місце", "Гра", "", "#Час", "#Гравців"], trs)}</section><div class="stack"></div>'
                   f'<div class="grid g2"><section class="card" aria-labelledby="gp-h"><h2 id="gp-h">🕹️ Хто найбільше грав {PERIOD_IN[p]}</h2>'
                   f'{table("Гравці за часом", ["Місце", "Хто", "", "#Час"], prs)}</section>'
                   f'<section class="card" aria-labelledby="gd-h"><h2 id="gd-h">Одночасно в грі {PERIOD_IN[p]}</h2>'
                   f'{table("Хто з ким грав в одну гру одночасно", ["Хто", "З ким", "Гра", "#Разом"], drs) if drs else empty("Немає збігів від 10 хвилин", "🧍")}'
                   f'</section></div>')
    recent = core.db.q("SELECT appid, MAX(name) name, SUM(two_weeks) t, COUNT(DISTINCT user_id) n FROM steam_library JOIN steam_links USING(guild_id,user_id,steam_id) "
                       "WHERE guild_id=? AND library_ts>=? AND two_weeks>0 GROUP BY appid ORDER BY t DESC LIMIT 15", (gid,now-43200))
    if recent:
        rpeak = recent[0]["t"]
        rtr = [f'<tr><td class="rank">{medal(i)}</td><td>{game_cell(r["appid"], r["name"])}</td><td>{bar(r["t"], rpeak)}</td>'
               f'<td class="num">{esc(core.fmt_hours(r["t"]))}</td><td class="num">{r["n"]}</td></tr>' for i, r in enumerate(recent)]
        rpl = core.db.q("SELECT user_id, SUM(two_weeks) t FROM steam_library JOIN steam_links USING(guild_id,user_id,steam_id) WHERE guild_id=? AND library_ts>=? AND two_weeks>0 "
                        "GROUP BY user_id ORDER BY t DESC LIMIT 15", (gid,now-43200))
        ppeak = rpl[0]["t"] if rpl else 1
        rpr = [f'<tr><td class="rank">{medal(i)}</td><td>{who(r["user_id"])}</td><td>{bar(r["t"], ppeak)}</td>'
               f'<td class="num">{esc(core.fmt_hours(r["t"]))}</td></tr>' for i, r in enumerate(rpl)]
        out.append('<details class="steam-more"><summary>За даними Steam · останні 14 днів</summary><div class="grid g2"><section class="card" aria-labelledby="g2-h"><h2 id="g2-h">🔥 Ігри за останні 2 тижні'
                   '<span class="hint">дані Steam</span></h2>'
                   + table("Ігри за 2 тижні", ["Місце", "Гра", "", "#Час", "#Гравців"], rtr) + '</section>'
                   '<section class="card" aria-labelledby="g2p-h"><h2 id="g2p-h">🕹️ Хто найбільше грав за 2 тижні</h2>'
                   + table("Гравці за 2 тижні", ["Місце", "Хто", "", "#Час"], rpr) + '</section></div></details><div class="stack"></div>')
    by_user: dict[int, list] = {}
    for r in links:
        by_user.setdefault(r["user_id"], []).append(r)
    linked = "".join(f'<li class="chip">{avatar_img(u, 22)}{esc(dirs.name(u))}'
                     f'{" · " + str(len(accs)) + " акаунти" if len(accs) > 1 else ""}'
                     f'{"" if all(a["public"] for a in accs) else " · 🔒 закритий профіль"}</li>'
                     for u, accs in by_user.items())
    out.append(f'<div class="stack"></div><section class="card" aria-labelledby="gk-h"><h2 id="gk-h">🔗 Прив\'язані акаунти'
               f'<span class="hint">{len(links)}</span></h2><ul class="chips" role="list">{linked}</ul>'
               f'<p class="muted small">Прив\'язати: <a href="/games/accounts">🔗 Ігрові акаунти</a> на сайті або <code>/steam link посилання</code> у Discord. '
               f'У профілі Steam «Інформація про ігри» має бути відкрита.</p></section>')
    return "".join(out)


# ─── World of Tanks ──────────────────────────────────────────────────────────

def tank_cell(tank_id: int) -> str:
    v = core.vehicle(tank_id)
    icon = str(v.get("icon") or "").replace("http://", "https://", 1) if v else ""
    icon = icon if icon.startswith("https://") else ""
    img = (f'<img class="tank" src="{esc(icon)}" alt="" width="60" height="36" loading="lazy" decoding="async">'
           if icon else '<span class="tank tank-none" aria-hidden="true">🪖</span>')
    return f'<span class="game">{img}<span>{esc(wot.tank_label(v, tank_id))}</span></span>'


def wot_nums(st: dict) -> tuple[str, str, str, str]:
    b = st["battles"]
    if not b:
        return "0", "—", "—", "—"
    return (str(b), f"{st['wins'] * 100 / b:.1f}%", f"{st['damage'] / b:.0f}", f"{st['frags'] / b:.2f}")


def wot_how() -> str:
    if not wot.APP_ID:
        return ("Адмін має вписати <code>WG_APP_ID</code> у <code>.env</code> бота (безкоштовно: "
                '<a href="https://developers.wargaming.net/applications/" rel="noopener noreferrer">developers.wargaming.net</a> '
                "→ My Applications → Add application), а потім прив'язати акаунти: <code>/wot link нік @людина</code>.")
    return ("Прив'яжи акаунт прямо тут — сторінка <a href='/games/accounts'>🔗 Ігрові акаунти</a> — або в Discord: <code>/wot link нік</code>. "
            "Можна кілька акаунтів на людину.")


def wot_section(gid: int, uid: int, since: int, now: int, p: int) -> str:
    links = core.wot_links_of(gid, uid)
    if not links:
        return ""
    names = ", ".join(f'<a href="{esc(wot.profile_url(a["account_id"], a["nickname"], a["region"]))}" '
                      f'rel="noopener noreferrer">{esc(a["nickname"])}</a>' for a in links)
    st = core.wot_period(gid, uid, since, now)
    if not st:
        body = empty("Бот ще не отримав статистику — зачекай кілька хвилин після прив'язки", "⏳")
    else:
        bp, wr, dmg, fr = wot_nums(st["p"])
        ba, wra, dmga, fra = wot_nums(st["all"])
        kp = (kpi(f"Боїв {PERIOD_IN[p]}", bp, f"усього {ba}") + kpi("Перемог", wr, f"за весь час {wra}")
              + kpi("Шкода за бій", dmg, f"за весь час {dmga}") + kpi("Фрагів за бій", fr, f"за весь час {fra}"))
        tanks = core.wot_tanks_period(gid, uid, st)[:8]
        tpeak = tanks[0][1] if tanks else 1
        trs = [f'<tr><td>{tank_cell(t)}</td><td>{bar(b, tpeak)}</td><td class="num">{b}</td>'
               f'<td class="num">{w * 100 / b:.0f}%</td></tr>' for t, b, w in tanks]
        note = []
        if st["partial"] and since:
            note.append("рахується від прив'язки акаунта")
        if st["rating"]:
            note.append(f"особистий рейтинг {st['rating']}")
        if st["last_battle"]:
            note.append(f"останній бій {when(st['last_battle'])}")
        body = (f'<div class="grid kpis">{kp}</div>'
                + (f'<h3>Улюблені танки {PERIOD_IN[p]}</h3>' + table("Танки за боями", ["Танк", "", "#Боїв", "#Перемог"], trs)
                   if trs else empty("За цей період боїв не було", "🪖"))
                + (f'<p class="muted small">{esc(" · ".join(note))}</p>' if note else ""))
    return (f'<div class="stack"></div><section class="card" aria-labelledby="wt-h"><h2 id="wt-h">🪖 World of Tanks · {names}</h2>'
            f'{body}</section>')


@app.get("/tanks", response_class=HTMLResponse)
async def tanks_page(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Танки", tanks_html(guild_id(), period_arg(request)), user, "/tanks")


def tanks_html(gid: int, p: int) -> str:
    now = core.now_ts()
    since = core.since_for(p, now)
    out = [head(f"Танки {PERIOD_IN[p]}", "World of Tanks: хто скільки катав, вінрейт, шкода й улюблені танки",
                periods(p, "/tanks"))]
    links = core.db.q("SELECT * FROM wot_links WHERE guild_id=? ORDER BY ts", (gid,))
    if not wot.APP_ID or not links:
        return "".join(out) + f'<section class="card center-card"><span class="big" aria-hidden="true">🪖</span><p>{wot_how()}</p></section>'
    ranking = core.wot_ranking(gid, since, now)
    if not ranking:
        out.append(f'<section class="card">{empty("За цей період ще ніхто не грав — бот рахує нові бої від прив’язки акаунта. Нижче — статистика за весь час.", "🪖")}</section>')
    else:
        battles = sum(st["battles"] for _, st in ranking)
        out.append(joke(f"Разом {core.plural(battles, 'бій', 'бої', 'боїв')} — " + (fun.count_joke(battles, set()) or "так тримати")))
        peak = ranking[0][1]["battles"]
        trs = []
        for i, (u, st) in enumerate(ranking):
            b, wr, dmg, fr = wot_nums(st)
            per = core.wot_period(gid, u, since, now)
            fav = core.wot_tanks_period(gid, u, per) if per else []
            trs.append(f'<tr><td class="rank">{medal(i)}</td><td>{who(u)}</td><td>{bar(st["battles"], peak)}</td>'
                       f'<td class="num" data-label="Боїв">{b}</td><td class="num" data-label="Перемог">{wr}</td>'
                       f'<td class="num" data-label="Шкода/бій">{dmg}</td><td class="num" data-label="Фраги/бій">{fr}</td>'
                       f'<td data-label="Улюблений танк">{tank_cell(fav[0][0]) if fav else "—"}</td></tr>')
        out.append(f'<section class="card" aria-labelledby="tk-h"><h2 id="tk-h">🏆 Танкісти {PERIOD_IN[p]}</h2>'
                   + table("Гравці за кількістю боїв", ["Місце", "Хто", "", "#Боїв", "#Перемог", "#Шкода/бій", "#Фраги/бій",
                                                         "Улюблений танк"], trs, "stats-tanks") + "</section>")
        serious = [(u, st) for u, st in ranking if st["battles"]]
        if len(serious) >= 2:   # «найкращий» серед одного — не змагання; рахуємо в середньому за 1 бій
            best = [("🎯 Найкращий вінрейт", max(serious, key=lambda x: x[1]["wins"] / x[1]["battles"]),
                     lambda st: f"{st['wins'] * 100 / st['battles']:.1f}%"),
                    ("💥 Найбільша середня шкода за бій", max(serious, key=lambda x: x[1]["damage"] / x[1]["battles"]),
                     lambda st: f"{st['damage'] / st['battles']:.0f}"),
                    ("🔪 Найбільше фрагів за бій", max(serious, key=lambda x: x[1]["frags"] / x[1]["battles"]),
                     lambda st: f"{st['frags'] / st['battles']:.2f}")]
            out.append('<div class="stack"></div><div class="grid kpis">'
                       + "".join(kpi(t, esc(f(st)), who(u) + f' <span class="muted">· '
                                     f'{esc(core.plural(st["battles"], "бій", "бої", "боїв"))}</span>')
                                 for t, (u, st), f in best) + "</div>")
    if p != 0:
        career = core.wot_ranking(gid, 0, now)
        if career:
            cpeak = career[0][1]["battles"]
            crs = []
            for i, (u, st) in enumerate(career):
                b, wr, dmg, fr = wot_nums(st)
                full = core.wot_period(gid, u, 0, now)
                fav = core.wot_tanks_period(gid, u, full) if full else []
                crs.append(f'<tr><td class="rank">{medal(i)}</td><td>{who(u)}</td><td>{bar(st["battles"], cpeak)}</td>'
                           f'<td class="num">{b}</td><td class="num">{wr}</td><td class="num">{dmg}</td><td class="num">{fr}</td>'
                           f'<td class="num">{full["rating"] if full and full["rating"] else "—"}</td>'
                           f'<td>{tank_cell(fav[0][0]) if fav else "—"}</td></tr>')
            out.append('<div class="stack"></div><section class="card" aria-labelledby="tc-h"><h2 id="tc-h">📜 За весь час'
                       '<span class="hint">дані Wargaming</span></h2>'
                       + table("Гравці за весь час", ["Місце", "Хто", "", "#Боїв", "#Перемог", "#Шкода/бій", "#Фраги/бій",
                                                      "#Рейтинг", "Улюблений танк"], crs) + "</section>")
    by_user: dict[int, list] = {}
    for r in links:
        by_user.setdefault(r["user_id"], []).append(r["nickname"])
    chips = "".join(f'<li class="chip">{avatar_img(u, 22)}{esc(dirs.name(u))} · <b>{esc(", ".join(n))}</b></li>'
                    for u, n in by_user.items())
    out.append(f'<div class="stack"></div><section class="card" aria-labelledby="tl-h"><h2 id="tl-h">🔗 Прив\'язані акаунти'
               f'<span class="hint">{len(links)}</span></h2><ul class="chips" role="list">{chips}</ul>'
               f'<p class="muted small">{wot_how()} Wargaming не показує, хто грає зараз, — бот раз на 20 хв '
               f'запам\'ятовує лічильники й рахує різницю.</p></section>')
    return "".join(out)


# ─── PUBG ────────────────────────────────────────────────────────────────────

def pubg_nums(st: dict) -> tuple[str, str, str, str, str]:
    n = st["rounds"]
    if not n:
        return "0", "0", "—", "—", "—"
    return (str(n), str(st["wins"]), f"{st['top10'] * 100 / n:.0f}%", f"{core.pubg_kd(st):.2f}", f"{st['damage'] / n:.0f}")


def pubg_recent_html(gid: int, uid: int) -> str:
    """Останні 20 матчів, як на pubg.op.gg: плитки місць, середнє місце, K/D, шкода, виживання, напарники."""
    rc = core.pubg_recent(gid, uid)
    if not rc:
        return ""
    tiles = "".join(f'<li class="{"pl-win" if x == 1 else "pl-top" if 1 <= (x or 0) <= 10 else ""}">{x or "–"}</li>' for x in rc["places"])
    mates = "".join(
        "<li>" + (who(u) + ' <span class="muted">(' + esc(nm) + ")</span>" if u else esc(nm))
        + '<span class="num">' + esc(core.plural(c, "матч", "матчі", "матчів")) + "</span></li>"
        for nm, c, u in rc["mates"])
    n = core.plural(rc["n"], "матч", "матчі", "матчів")
    avg = core.pubg_avg(rc["avg_place"])
    kpis = (kpi("K/D", "%.2f" % rc["kd"], "топ-10: %d з %d" % (rc["top10"], rc["n"]))
            + kpi("Шкода за матч", "%.0f" % rc["damage"]) + kpi("Час виживання", core.fmt_mmss(rc["survived"])))
    return (f'<div class="stack"></div><h3>🎯 Останні {esc(n)} — середнє місце <b>{avg}</b></h3>'
            f'<ol class="places" aria-label="Місця в останніх матчах, від найновішого; зелені — топ-10, золоті — перемога">'
            f'{tiles}</ol><div class="grid kpis">{kpis}</div>'
            + (f'<div class="stack"></div><h3>👥 Недавні напарники</h3><ul class="mates" role="list">{mates}</ul>' if mates else ""))


def pubg_section(gid: int, uid: int, since: int, now: int, p: int) -> str:
    links = core.pubg_links_of(gid, uid)
    if not links:
        return ""
    names = ", ".join(f'<a href="{esc(pubg.profile_url(a["name"]))}" rel="noopener noreferrer">{esc(a["name"])}</a>' for a in links)
    st = core.pubg_period(gid, uid, since, now)
    if not st:
        body = empty("Бот ще не отримав статистику — зачекай до 30 хв після прив'язки", "⏳")
    else:
        n, w, t10, kd, dmg = pubg_nums(st["p"])
        na, wa, t10a, kda, dmga = pubg_nums(st["all"])
        a = st["all"]
        body = (f'<div class="grid kpis">{kpi(f"Матчів {PERIOD_IN[p]}", n, f"усього {na}")}{kpi("🍗 Перемог", w, f"усього {wa}")}'
                f'{kpi("Топ-10", t10, f"за весь час {t10a}")}{kpi("K/D", kd, f"за весь час {kda}")}'
                f'{kpi("Шкода за матч", dmg, f"за весь час {dmga}")}</div>'
                + (f'<p class="muted small">{"рахується від прив’язки · " if st["partial"] and since else ""}'
                   f'хедшоти {a["headshots"] * 100 / max(a["kills"], 1):.0f}% кілів · підняв(-ла) друзів {a["revives"]} · '
                   f'найдальший кіл {a["longest"]:.0f} м</p>' if a["rounds"] else ""))
    if st and st.get("unavailable"):
        body = empty("Дані за період ще не підтверджено", "⏳")
    body += pubg_recent_html(gid, uid)
    return (f'<div class="stack"></div><section class="card" aria-labelledby="pb-h"><h2 id="pb-h">🍗 PUBG · {names}</h2>'
            f'{body}</section>')


@app.get("/pubg", response_class=HTMLResponse)
async def pubg_page(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    mp = request.query_params.get("mp", "")
    mp = int(mp) if mp.isascii() and mp.isdigit() and len(mp)<7 else 1
    return page("PUBG", pubg_html(guild_id(), period_arg(request), int(user["id"]),max(1,mp)), user, "/pubg")


def pubg_html(gid: int, p: int, uid: int = 0, mp: int = 1) -> str:
    now = core.now_ts()
    since = core.since_for(p, now)
    out = [head(f"PUBG {PERIOD_IN[p]}", "Хто скільки грав, перемоги, топ-10, K/D і шкода", periods(p, "/pubg"))]
    links = core.db.q("SELECT * FROM pubg_links WHERE guild_id=? ORDER BY ts", (gid,))
    how = ("Адмін має вписати <code>PUBG_API_KEY</code> у <code>.env</code> бота (безкоштовно: "
           '<a href="https://developer.pubg.com" rel="noopener noreferrer">developer.pubg.com</a>), а потім '
           "прив'язати акаунти: <code>/pubg link нік @людина</code>." if not pubg.KEY else
           "Прив'яжи акаунт прямо тут — сторінка <a href='/games/accounts'>🔗 Ігрові акаунти</a> — або в Discord: <code>/pubg link нік</code> "
           "(нік точно як у грі).")
    if not pubg.KEY or not links:
        return "".join(out) + f'<section class="card center-card"><span class="big" aria-hidden="true">🍗</span><p>{how}</p></section>'

    out.append(pubgview.render(gid, uid, since, now, period=p, page=mp))

    def rows_for(rk):
        peak = rk[0][1]["rounds"] if rk else 1
        return [f'<tr><td class="rank">{medal(i)}</td><td>{who(u)}</td><td>{bar(st["rounds"], peak)}</td>'
                + "".join(f'<td class="num">{v}</td>' for v in pubg_nums(st)) + "</tr>" for i, (u, st) in enumerate(rk)]
    cols = ["Місце", "Хто", "", "#Матчів", "#🍗", "#Топ-10", "#K/D", "#Шкода/матч"]
    rk = core.pubg_ranking(gid, since, now)
    if rk:
        out.append(f'<section class="card" aria-labelledby="pt-h"><h2 id="pt-h">🏆 Гравці {PERIOD_IN[p]}</h2>'
                   + table("Гравці PUBG за період", cols, rows_for(rk)) + "</section>")
    else:
        out.append(f'<section class="card">{empty("За цей період немає підтверджених результатів.", "🍗")}</section>')
    two = []   # останні 2 тижні — з матчів (саме стільки PUBG зберігає історію)
    for u in {r["user_id"] for r in links}:
        st = core.pubg_match_stats([r["account_id"] for r in links if r["user_id"] == u], now - 14 * core.DAY, now)
        if st:
            two.append((u, st))
    if two:
        two.sort(key=lambda x: -x[1]["rounds"])
        peak2 = two[0][1]["rounds"]
        rows2 = [f'<tr><td class="rank">{medal(i)}</td><td>{who(u)}</td><td>{bar(st["rounds"], peak2)}</td>'
                 + "".join(f'<td class="num">{v}</td>' for v in pubg_nums(st))
                 + f'<td class="num">{core.pubg_avg(st["avg_place"])}</td><td class="num">{core.fmt_mmss(st["avg_survived"])}</td></tr>'
                 for i, (u, st) in enumerate(two)]
        two = [x for x in two if x[1]["avg_place"]]
        best = min(two, key=lambda x: x[1]["avg_place"]) if len(two) >= 2 else None
        note = (f'<p class="muted small">Найвище в середньому фінішує <b>{esc(dirs.name(best[0]))}</b> — #{best[1]["avg_place"]:.1f} ({esc(core.plural(best[1]["rounds"], "матч", "матчі", "матчів"))}). '
                f'Рахується з матчів PUBG (вони зберігаються 14 днів).</p>' if best else "")
        out.append('<div class="stack"></div><section class="card" aria-labelledby="p2-h"><h2 id="p2-h">📅 Останні 2 тижні'
                   '<span class="hint">з матчів PUBG</span></h2>'
                   + table("Гравці PUBG за 2 тижні", cols + ["#Сер. місце", "#Виживання"], rows2) + note + "</section>")
    if p != 0:
        career = core.pubg_ranking(gid, 0, now)
        if career:
            out.append('<div class="stack"></div><section class="card" aria-labelledby="pc-h"><h2 id="pc-h">📜 За весь час'
                       '<span class="hint">дані PUBG</span></h2>' + table("Гравці PUBG за весь час", cols, rows_for(career)) + "</section>")
    by_user: dict[int, list] = {}
    for r in links:
        by_user.setdefault(r["user_id"], []).append(r["name"])
    chips = "".join(f'<li class="chip">{avatar_img(u, 22)}{esc(dirs.name(u))} · <b>{esc(", ".join(n))}</b></li>'
                    for u, n in by_user.items())
    out.append(f'<div class="stack"></div><section class="card" aria-labelledby="pl-h"><h2 id="pl-h">🔗 Прив\'язані акаунти'
               f'<span class="hint">{len(links)}</span></h2><ul class="chips" role="list">{chips}</ul>'
               f'<p class="muted small">{how}</p></section>')
    return "".join(out)


# ─── Counter-Strike 2 ────────────────────────────────────────────────────────

def cs_nums(st: dict) -> tuple[str, str, str, str, str]:
    n = st["matches"]
    return (str(n), f"{st['matches_won'] * 100 / max(n, 1):.0f}%" if n else "—", f"{st['kills'] / max(st['deaths'], 1):.2f}",
            f"{st['headshots'] * 100 / max(st['kills'], 1):.0f}%", str(st["mvps"]))


def faceit_badge(f: dict) -> str:
    return (f'<a href="{esc(cs.faceit_url(f["nickname"]))}" rel="noopener noreferrer">{cs.LEVEL_EMOJI.get(f["level"], "")} '
            f'<b>{f["elo"]}</b> ELO · рівень {f["level"]}</a>')


def cs_section(gid: int, uid: int, since: int, now: int, p: int) -> str:
    if not core.steam_links_of(gid, uid):
        return ""
    st = core.cs_period(gid, uid, since, now)
    if not st:
        return ""
    parts = []
    if "p" in st:
        n, wr, kd, hs, mvp = cs_nums(st["p"])
        na, wra, kda, hsa, mvpa = cs_nums(st["all"])
        parts.append(f'<div class="grid kpis">{kpi(f"Матчів {PERIOD_IN[p]}", n, f"усього {na}")}'
                     f'{kpi("Перемог", wr, f"за весь час {wra}")}{kpi("K/D", kd, f"за весь час {kda}")}'
                     f'{kpi("Хедшоти", hs, f"за весь час {hsa}")}{kpi("MVP", mvp, f"усього {mvpa}")}</div>')
    f = st.get("faceit")
    if f:
        d = f["d_elo"]
        parts.append(f'<p>FACEIT {esc(f["nickname"])}: {faceit_badge(f)}'
                     + (f' <span class="delta {"up" if d >= 0 else "down"}">{"▲" if d >= 0 else "▼"} {abs(d)}</span> {PERIOD_IN[p]}'
                        if since and (d or f["d_matches"]) else "")
                     + f' · {f["matches"]} матчів, {f["wins"] * 100 / max(f["matches"], 1):.0f}% перемог · '
                       f'K/D {f["kd"]:.2f} · HS {f["hs"]}%</p>')
    note = "Дані Steam (CS2 рахує не всі режими) і FACEIT" + (" · рахується від прив’язки" if st.get("partial") and since else "")
    return (f'<div class="stack"></div><section class="card" aria-labelledby="cs-h"><h2 id="cs-h">💣 Counter-Strike 2'
            f'<span class="hint">{esc(note)}</span></h2>{"".join(parts)}</section>')


@app.get("/cs", response_class=HTMLResponse)
async def cs_page(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("CS2", cs_html(guild_id(), period_arg(request)), user, "/cs")


def cs_html(gid: int, p: int) -> str:
    now = core.now_ts()
    since = core.since_for(p, now)
    out = [head(f"CS2 {PERIOD_IN[p]}", "Counter-Strike 2: статистика зі Steam" + (" і рейтинг FACEIT" if cs.FACEIT_KEY else ""), periods(p, "/cs"))]
    users = sorted({r["user_id"] for r in core.db.q("SELECT user_id FROM steam_links WHERE guild_id=?", (gid,))})
    data = {u: s for u in users if (s := core.cs_period(gid, u, since, now))}
    if not data:
        return "".join(out) + ('<section class="card center-card"><span class="big" aria-hidden="true">💣</span><p>'
                               "CS2 бот бере з прив’язаного Steam (<a href='/games/accounts'>🔗 Ігрові акаунти</a> або <code>/steam link</code>). У профілі Steam має бути відкрита "
                               "«Інформація про ігри». Перша статистика з’явиться за кілька хвилин після запуску.</p></section>")
    elo = sorted(((u, s["faceit"]) for u, s in data.items() if s.get("faceit")), key=lambda x: -x[1]["elo"])
    if elo:
        trs = [f'<tr><td class="rank">{medal(i)}</td><td>{who(u)}</td><td>{faceit_badge(f)}</td>'
               f'<td class="num">{(("+" if f["d_elo"] >= 0 else "") + str(f["d_elo"])) if since and f["d_matches"] else "—"}</td>'
               f'<td class="num">{f["d_matches"]}</td><td class="num">{f["d_wins"]}</td>'
               f'<td class="num">{f["kd"]:.2f}</td><td class="num">{f["hs"]}%</td></tr>' for i, (u, f) in enumerate(elo)]
        out.append('<section class="card" aria-labelledby="fc-h"><h2 id="fc-h">🏆 FACEIT</h2>'
                   + table("Рейтинг FACEIT", ["Місце", "Хто", "ELO", f"#Зміна {PERIOD_IN[p]}", "#Матчів за період", "#Перемог за період", "#K/D за кар’єру", "#HS за кар’єру"], trs)
                   + "</section><div class=\"stack\"></div>")
    cols = ["Місце", "Хто", "", "#Матчів", "#Перемог", "#K/D", "#HS", "#MVP"]

    def rows_for(items):
        peak = items[0][1]["matches"] if items else 1
        return [f'<tr><td class="rank">{medal(i)}</td><td>{who(u)}</td><td>{bar(st["matches"], peak)}</td>'
                + "".join(f'<td class="num">{v}</td>' for v in cs_nums(st)) + "</tr>" for i, (u, st) in enumerate(items)]
    period = sorted(((u, s["p"]) for u, s in data.items() if "p" in s and s["p"]["matches"] > 0), key=lambda x: -x[1]["matches"])
    if since:
        out.append(f'<section class="card" aria-labelledby="cp-h"><h2 id="cp-h">💣 Матчі {PERIOD_IN[p]}<span class="hint">дані Steam</span></h2>'
                   + (table("CS2 за період", cols, rows_for(period)) if period
                      else empty("За цей період ще ніхто не грав — бот рахує від прив’язки Steam", "💣")) + "</section>")
    career = sorted(((u, s["all"]) for u, s in data.items() if "all" in s and s["all"]["matches"] > 0), key=lambda x: -x[1]["matches"])
    if career:
        out.append('<div class="stack"></div><section class="card" aria-labelledby="cc-h"><h2 id="cc-h">📜 За весь час'
                   '<span class="hint">дані Steam</span></h2>' + table("CS2 за весь час", cols, rows_for(career)) + "</section>")
    out.append('<p class="muted small">Статистику CS2 у Steam Valve оновлює не для всіх режимів, тож вона може відрізнятися від '
               "внутрішньоігрової. Когось немає? У Steam: Профіль → Редагувати → Приватність → «Інформація про ігри» — "
               "<b>Відкрита</b>; бот підхопить за пів години." + ("" if cs.FACEIT_KEY else " FACEIT не підключений.") + "</p>")
    return "".join(out)


@app.get("/leaderboard", response_class=HTMLResponse)
async def leaderboard(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Лідерборд", leaderboard_html(guild_id(), period_arg(request)), user, "/leaderboard")


def leaderboard_html(gid: int, p: int) -> str:
    data = core.week_data(SimpleNamespace(id=gid), core.now_ts(), p or 3650)
    used: set = set()
    cards = []
    for n, (title, kind, value, show, elig) in enumerate(core.LB_ITEMS):
        ranked = sorted(((value(w), -w.first, uid, w) for uid, w in data.items() if not elig or elig(w)),
                        key=lambda x: (x[0], x[1]), reverse=True)
        ranked = [x for x in ranked if x[0] > 0][:10]
        if not ranked:
            continue
        peak = ranked[0][0] or 1
        trs = [f'<tr><td class="rank">{medal(i)}</td><td>{who(uid)}</td><td>{bar(v, peak)}</td>'
               f'<td class="num">{esc(show(v, w))}</td></tr>' for i, (v, _, uid, w) in enumerate(ranked)]
        cards.append(f'<section class="card" aria-labelledby="lb{n}"><h2 id="lb{n}">{esc(title)}</h2>'
                     f'{table(title, ["Місце", "Хто", "", "#Значення"], trs, "stats-rank-table")}'
                     f'{joke(core.joke_for(kind, ranked[0][0], used), small=True)}</section>')
    body = "".join(cards) or f'<div class="card">{empty("Поки нема кого рахувати")}</div>'
    return (head(f"Лідерборд {PERIOD_IN[p]}", "Топ-10 по кожному показнику. Перші місця тижня отримують ролі.",
                 periods(p, "/leaderboard")) + f'<div class="grid g2 start">{body}</div>')


@app.get("/u/{uid}", response_class=HTMLResponse)
async def profile(request: Request, uid: int):
    user, deny = await gate(request)
    if deny:
        return deny
    return page(dirs.name(uid), profile_html(guild_id(), uid, period_arg(request, 0)), user, "", charts=True)


def profile_html(gid: int, uid: int, p: int) -> str:
    now = core.now_ts()
    since = core.since_for(p, now)
    rows = core.session_rows(gid, since, now, uid)
    cur, best = core.user_streak(gid, uid)
    got = core.earned(gid, uid)
    fakes = core.fake_achs(gid, uid)          # 🎭 видані для приколу
    ranking = sorted(core.per_user_time(gid, since, now).items(), key=lambda kv: kv[1], reverse=True)
    place = next((i for i, (u, _) in enumerate(ranking, 1) if u == uid), 0)
    live = next((r for r in rows if r["live"]), None)
    chips = []
    if live:
        chips.append(f'<span class="chip"><span class="live-dot" aria-hidden="true"></span>'
                     f'зараз у #{esc(dirs.channel(live["channel_id"]))}</span>')
    elif rows:
        chips.append(f'<span class="chip">востаннє {when(max(r["end"] for r in rows))}</span>')
    if place:
        chips.append(f'<span class="chip">{core.MEDALS[place - 1] if place <= 3 else "🏅"} {place} місце з {len(ranking)}</span>')
    if cur >= 1:
        chips.append(f'<span class="chip">🔥 стрік {esc(core.plural(cur, "день", "дні", "днів"))}</span>')
    bd = core.db.q("SELECT day, month FROM birthdays WHERE guild_id=? AND user_id=?", (gid, uid))
    if bd:
        chips.append(f'<span class="chip">🎂 {esc(core.bday_label(bd[0]["day"], bd[0]["month"]))}</span>')
    lvl, _lt, left = core.level_info(gid, uid, now)
    chips.append(f'<span class="chip" title="до {lvl + 1}-го ще {esc(core.fmt_dur(left))}">⭐ рівень {lvl}</span>')
    chips.append(f'<span class="chip">🏅 {len(got)} з {len(core.ACHIEVEMENTS)} · {esc(core.tier_counts(got))}</span>')
    if fakes:
        chips.append(f'<span class="chip">🎭 {len(fakes)} фальшивих</span>')
    perfect = core.perfect_games(gid, uid)
    if perfect:
        chips.append(f'<span class="chip" title="{esc(", ".join(r["name"] for r in perfect))}">'
                     f'🏆 100% у {len(perfect)} {"грі" if len(perfect) == 1 else "іграх"}</span>')
    hero = (f'<section class="hero" aria-label="Профіль">{avatar_img(uid, 96)}<div><h1>{esc(dirs.name(uid))}</h1>'
            f'<div class="chips">{"".join(chips)}</div></div></section>')
    out = [hero, f'<div class="head"><div><p>Статистика {PERIOD_IN[p]}</p></div>{periods(p, f"/u/{uid}")}</div>']
    if not rows:
        return ("".join(out) + f'<div class="card">{empty("За цей час у войсі не зʼявлявся(-лась)")}</div>'
            + steam_section(gid, uid, since, now, p) + wot_section(gid, uid, since, now, p)
            + pubg_section(gid, uid, since, now, p) + cs_section(gid, uid, since, now, p))
    used: set = set()
    total = sum(core.clip(r, since, now) for r in rows)
    visits = core.count_events(gid, since, ("join",), uid=uid) or len(rows)
    longest = max(rows, key=lambda r: r["end"] - r["start"])
    muted = sum(r["muted"] for r in rows)
    stream = sum(r["streaming"] for r in rows)
    video = sum(r["video"] or 0 for r in rows)
    alone = core.alone_time(gid, uid, since, now)
    out.append('<section class="grid kpis kpis-4" aria-label="Головні цифри">'
               + kpi("Загалом", esc(core.fmt_dur(total)))
               + kpi("Заходів", str(visits), f"⌀ {esc(core.fmt_dur(total / max(visits, 1)))} за раз")
               + kpi("Найдовша сесія", esc(core.fmt_dur(longest["end"] - longest["start"])), when(longest["start"], "%d.%m.%Y"))
               + kpi("З вимкненим мікро", f"{muted * 100 // max(total, 1)}%", esc(core.fmt_dur(muted)))
               + kpi("Стрімив(-ла)", esc(core.fmt_dur(stream)) if stream else "—")
               + kpi("Камера", esc(core.fmt_dur(video)) if video else "—")
               + kpi("Сам(а) в каналі", f"{alone * 100 // max(total, 1)}%", esc(core.fmt_dur(alone)))
               + kpi("Стрік", esc(core.plural(cur, "день", "дні", "днів")), f"рекорд — {best}")
               + "</section>")
    facts = [fun.time_joke(total, "total", used), fun.time_joke(longest["end"] - longest["start"], "session", used),
             fun.time_joke(muted, "mute", used) if muted >= 600 else "", fun.count_joke(visits, used)]
    out.append(next((joke(f) for f in facts if f), ""))                 # один жарт, щоб графіки не тікали за екран
    out.append('<div class="stack">' + daily_chart(rows, since, now) + hours_charts(rows, since, now)
               + heatmap(core.session_rows(gid, now - 372 * 86400, now, uid), now, "🗓️ Активність за рік", "hm-u")
               + "</div>")

    by_ch: dict[int, int] = {}
    for r in rows:
        by_ch[r["channel_id"]] = by_ch.get(r["channel_id"], 0) + core.clip(r, since, now)
    ch_peak = max(by_ch.values())
    chs = [f'<tr><th scope="row">#{esc(dirs.channel(c))}</th><td>{bar(t, ch_peak)}</td><td class="num">{esc(core.fmt_dur(t))}</td></tr>'
           for c, t in sorted(by_ch.items(), key=lambda kv: kv[1], reverse=True)[:8]]
    pairs = core.overlaps(core.session_rows(gid, since, now), since, now)
    mine = sorted(((b if a == uid else a, t) for (a, b), t in pairs.items() if uid in (a, b)),
                  key=lambda kv: kv[1], reverse=True)[:8]
    fr = [f'<tr><td>{who(u)}</td><td class="num">{esc(core.fmt_dur(t))}</td></tr>' for u, t in mine]
    out.append(f'<div class="stack"></div><div class="grid g2">'
               f'<section class="card" aria-labelledby="ch-h"><h2 id="ch-h">📍 Улюблені канали</h2>'
               f'{table("Канали за часом", ["Канал", "", "#Час"], chs)}</section>'
               f'<section class="card" aria-labelledby="fr-h"><h2 id="fr-h">🤝 З ким сидить</h2>'
               f'{table("Люди за спільним часом", ["Хто", "#Разом"], fr) if fr else empty("Сам(а) по собі", "🧍")}</section></div>')

    out.append(steam_section(gid, uid, since, now, p))
    out.append(wot_section(gid, uid, since, now, p))
    out.append(pubg_section(gid, uid, since, now, p))
    out.append(cs_section(gid, uid, since, now, p))

    def hidden(a):   # секретне й ще не отримане — не видно навіть назви
        return a.secret and a.key not in got

    achs = "".join(
        f'<li class="ach tier-{a.tier}{"" if a.key in got else " locked"}"><span class="ico" aria-hidden="true">{"🔒" if hidden(a) else esc(a.name.split(" ")[0])}</span>'
        f'<div><strong>{"???" if hidden(a) else esc(" ".join(a.name.split(" ")[1:]))}</strong>'
        f' <span class="tier">{core.TIERS[a.tier][0]} {core.TIERS[a.tier][1]}</span>'
        f'{" <span class=tier>" + esc(core.FAKE_MARK) + "</span>" if a.key in fakes else ""}'
        f'<span class="sr-only">{" — отримано" if a.key in got else " — ще не отримано"}</span><br>'
        f'<span class="muted small">{esc("???" if a.secret and a.key not in got else a.desc)}'
        f'{(" · " + when(got[a.key], "%d.%m.%Y")) if a.key in got else ""}</span></div></li>'
        for a in sorted(core.ACHIEVEMENTS, key=lambda a: (a.key not in got, core.TIER_ORDER.index(a.tier))))
    evs = core.db.q("SELECT * FROM events WHERE guild_id=? AND (user_id=? OR actor_id=?) ORDER BY ts DESC LIMIT 30",
                    (gid, uid, uid))
    evh = [f"<tr><td>{when(e['ts'])}</td><td>{event_html(e)}</td></tr>" for e in evs]
    out.append(f'<div class="stack"></div><div class="grid g2">'
               f'<section class="card" aria-labelledby="ach-h"><h2 id="ach-h">🏅 Досягнення'
               f'<span class="hint">{esc(core.tier_counts(got))}</span></h2>'
               f'<ul class="ach-list" role="list">{achs}</ul></section>'
               f'<section class="card" aria-labelledby="ev-h"><h2 id="ev-h">🕓 Останні події</h2>'
               f'{table("Останні події", ["Коли", "Що"], evh, "ev")}'
               f'<p><a href="/history?user={uid}">Уся історія {esc(dirs.name(uid))} →</a></p></section></div>')
    return "".join(out)


KIND_NAMES = {"join": "вхід", "leave": "вихід", "switch": "перехід", "kick": "викинули", "move": "перекинули",
              "server_mute": "серверний мут", "server_deaf": "серверно без звуку", "self_mute": "мут (сам)",
              "self_deaf": "без звуку (сам)", "stream_on": "стрім", "video_on": "камера"}


@app.get("/history", response_class=HTMLResponse)
async def history(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    q = request.query_params
    try:
        uid = int(q.get("user") or 0)
        pg = max(1, int(q.get("page") or 1))
    except ValueError:
        uid, pg = 0, 1
    kind = q.get("kind") or ""
    return page("Історія", history_html(guild_id(), uid, kind if kind in KIND_NAMES else "", pg), user, "/history")


def history_html(gid: int, uid: int, kind: str, pg: int, per: int = 100) -> str:
    sql, params = "SELECT * FROM events WHERE guild_id=?", [gid]
    if uid:
        sql += " AND (user_id=? OR actor_id=?)"
        params += [uid, uid]
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    evs = core.db.q(sql + " ORDER BY ts DESC LIMIT ? OFFSET ?", (*params, per + 1, (pg - 1) * per))
    more = len(evs) > per
    people = sorted({r["user_id"] for r in core.db.q("SELECT DISTINCT user_id FROM sessions WHERE guild_id=?", (gid,))},
                    key=lambda u: dirs.name(u).lower())
    uopts = '<option value="">усі люди</option>' + "".join(
        f'<option value="{u}"{" selected" if u == uid else ""}>{esc(dirs.name(u))}</option>' for u in people)
    kopts = '<option value="">усі події</option>' + "".join(
        f'<option value="{k}"{" selected" if k == kind else ""}>{v}</option>' for k, v in KIND_NAMES.items())
    rows = [f"<tr><td>{when(e['ts'])}</td><td>{event_html(e)}</td></tr>" for e in evs[:per]]
    base = f"/history?user={uid or ''}&amp;kind={kind}"
    pager = ('<nav class="pager" aria-label="Сторінки">'
             + (f'<a href="{base}&amp;page={pg - 1}" rel="prev">← Новіші події</a>' if pg > 1 else "")
             + (f'<a href="{base}&amp;page={pg + 1}" rel="next">Старіші події →</a>' if more else "") + "</nav>")
    return (head("Історія подій", "Хто куди заходив, хто кого перекидав і глушив")
            + '<form class="filters" method="get" action="/history" role="search">'
            f'<label for="f-user">Людина<select id="f-user" name="user">{uopts}</select></label>'
            f'<label for="f-kind">Подія<select id="f-kind" name="kind">{kopts}</select></label>'
            '<button type="submit">Показати</button></form>'
            f'<section class="card flat">{table("Події", ["Коли", "Що сталося"], rows, "ev") if rows else empty("Подій немає", "🗒️")}'
            f'</section>{pager}')


@app.get("/moderation", response_class=HTMLResponse)
async def moderation(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Модерація", moderation_html(guild_id(), period_arg(request, 30)), user, "/moderation")


def moderation_html(gid: int, p: int) -> str:
    since = core.since_for(p, core.now_ts())
    kinds = core.MOD_KINDS
    ph = ",".join("?" * len(kinds))
    actors = core.db.q(f"SELECT actor_id, kind, COUNT(*) n FROM events WHERE guild_id=? AND ts>=? AND kind IN ({ph})"
                       f" GROUP BY actor_id, kind", (gid, since, *kinds))
    victims = core.db.q(f"SELECT user_id, COUNT(*) n FROM events WHERE guild_id=? AND ts>=? AND kind IN ({ph})"
                        f" GROUP BY user_id ORDER BY n DESC LIMIT 10", (gid, since, *kinds))
    by_actor: dict[int, dict] = {}
    for r in actors:
        by_actor.setdefault(r["actor_id"] or 0, {})[r["kind"]] = r["n"]
    labels = {"kick": "#👢 Викинув", "move": "#↪️ Перекинув", "server_mute": "#🔇 Заглушив", "server_deaf": "#🙉 Без звуку"}
    arows = [f"<tr><td>{who(a) if a else '<span class=muted>невідомо хто</span>'}</td>"
             + "".join(f"<td class='num' data-label='{labels[k].lstrip('#')}'>{d.get(k, 0) or '—'}</td>" for k in kinds) + "</tr>"
             for a, d in sorted(by_actor.items(), key=lambda kv: -sum(kv[1].values()))]
    v_peak = victims[0]["n"] if victims else 1
    vrows = [f"<tr><td class='rank'>{medal(i)}</td><td>{who(r['user_id'])}</td><td>{bar(r['n'], v_peak)}</td>"
             f"<td class='num'>{r['n']}</td></tr>" for i, r in enumerate(victims)]
    evs = core.db.q(f"SELECT * FROM events WHERE guild_id=? AND ts>=? AND kind IN ({ph}) ORDER BY ts DESC LIMIT 100",
                    (gid, since, *kinds))
    evh = [f"<tr><td>{when(e['ts'])}</td><td>{event_html(e)}</td></tr>" for e in evs]
    return (head(f"Модерація {PERIOD_IN[p]}", "Хто викидав, перекидав і глушив — дані з журналу аудиту",
                 periods(p, "/moderation"))
            + f'<div class="grid g2"><section class="card" aria-labelledby="m1"><h2 id="m1">🩴 Хто модерував</h2>'
            f'{table("Дії модераторів", ["Модератор"] + [labels[k] for k in kinds], arows, "stats-actors") if arows else empty("Тихо й мирно", "🕊️")}</section>'
            f'<section class="card" aria-labelledby="m2"><h2 id="m2">🥊 Кому найбільше діставалось</h2>'
            f'{table("Кого модерували", ["Місце", "Хто", "", "#Разів"], vrows, "stats-victims") if vrows else empty("Нікому", "🕊️")}</section></div>'
            f'<div class="stack"></div><section class="card flat" aria-labelledby="m3"><h2 id="m3">Останні дії</h2>'
            f'{table("Останні дії модераторів", ["Коли", "Що сталося"], evh, "ev") if evh else empty("Немає", "🕊️")}</section>')


@app.get("/music", response_class=HTMLResponse)
async def music(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    uid = int(request.session.get("uid") or 0)
    html = music_html(guild_id(), period_arg(request, 30), bool(uid), kinoweb.csrf_token(request) if uid else "", uid)
    response = page("Музика", html, user, "/music")
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.get("/music/picks")
async def music_picks(request: Request):
    """Публічні добірки YouTube Music (кеш у ytm_public)."""
    from fastapi.responses import JSONResponse
    user, deny = await gate(request)
    if deny:
        return musiccontrol.error("forbidden", 403)
    return JSONResponse(await ytm_public.picks(), headers={"Cache-Control": "private, no-store"})


@app.get("/music/now")
async def music_now(request: Request):
    """Що грає в Діскорді зараз (кеш 3 с). Бот не відповідає → {playing:false, down:true}, а не 500."""
    from fastapi.responses import JSONResponse
    user, deny = await gate(request)
    if deny:
        return musiccontrol.error("forbidden", 403)
    data = dict(await musiccontrol.now(guild_id()))
    requester = data.pop("requester_id", 0)
    if data.get("playing") and requester:
        data["requester"] = {"id": str(requester), "name": dirs.name(requester), "avatar": dirs.avatar(requester, 64)}
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


@app.post("/music/play")
async def music_play(request: Request):
    user, deny = await gate(request)
    if deny:
        return musiccontrol.error("forbidden", 403)
    return await musiccontrol.play(request, int(request.session.get("uid") or 0), guild_id(), core.music_q)


@app.post("/music/add")
async def music_add(request: Request):
    user, deny = await gate(request)
    if deny:
        return musiccontrol.error("forbidden", 403)
    return await musiccontrol.add(request, int(request.session.get("uid") or 0), guild_id())


@app.get("/music/lists")
async def music_lists(request: Request):
    """Мої плейлисти й плейлисти друзів (лише показані). Лише короткі дані, треки: /music/lists/{id}."""
    from fastapi.responses import JSONResponse
    user, deny = await gate(request)
    if deny:
        return musiccontrol.error("forbidden", 403)
    uid = int(request.session.get("uid") or 0)
    data = musiclists.overview(core.db, guild_id(), uid, dirs.name, dirs.is_admin(guild_id(), uid))
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


@app.get("/music/lists/{lid}")
async def music_list_one(lid: int, request: Request):
    """Один плейлист із треками. Чужий приватний не відрізняється від неіснуючого: 404."""
    from fastapi.responses import JSONResponse
    user, deny = await gate(request)
    if deny:
        return musiccontrol.error("forbidden", 403)
    uid = int(request.session.get("uid") or 0)
    data = musiclists.detail(core.db, guild_id(), uid, lid, dirs.name, dirs.is_admin(guild_id(), uid))
    if data is None:
        return musiclists.fail("missing", 404)
    return JSONResponse(data, headers={"Cache-Control": "private, no-store"})


@app.post("/music/lists/{action}")
async def music_lists_post(action: str, request: Request):
    from fastapi.responses import JSONResponse
    user, deny = await gate(request)
    if deny:
        return musiccontrol.error("forbidden", 403)
    uid = int(request.session.get("uid") or 0)
    result = await musiclists.post(action, request, uid, guild_id(), core.db, core.music_q, dirs.name,
                                   dirs.is_admin(guild_id(), uid))
    return JSONResponse(result, headers={"Cache-Control": "private, no-store"}) if isinstance(result, dict) else result


@app.get("/birthdays", response_class=HTMLResponse)
async def birthdays_page(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    import bdayweb
    return page("Дні народження", await birthdays_html(guild_id(), bdayweb.form_html(request, user["id"])), user,
                "/birthdays")


async def birthdays_html(gid: int, form: str = "") -> str:
    import datetime as _dt
    today = _dt.datetime.now(core.TZ).date()
    items = core.upcoming_birthdays(gid, today)
    out = [head("Дні народження", "Хто й коли святкує. Свою дату додай тут або командою <code>/birthday set</code> у Discord"),
           form]
    if items:
        trs = []
        for uid, d, left, age in items:
            soon = "🥳 сьогодні!" if left == 0 else ("⏰ завтра" if left == 1 else f"через {core.plural(left, 'день', 'дні', 'днів')}")
            trs.append(f'<tr><td>{esc(core.bday_label(d.day, d.month))}</td><td>{who(uid)}</td>'
                       f'<td class="num"{" data-age" if age else ""}>{age or "—"}</td><td>{esc(soon)}</td></tr>')
        out.append(f'<section class="card">{table("Найближчі дні народження", ["Коли", "Хто", "#Виповниться", "Скоро"], trs, "stats-bday")}</section>')
    else:
        out.append(f'<section class="card">{empty("Поки ніхто не вказав свій день народження", "🎂")}</section>')
    facts = await core.onthisday(today.month, today.day)
    rnd = core.random.Random(today.isoformat())

    def lst(items_, n):
        pick = sorted(rnd.sample(items_, min(n, len(items_))), key=lambda x: x[0] or 0)
        return "".join(f"<li><b>{esc(str(y))}</b> — {esc(t)}</li>" for y, t in pick)
    born = lst(facts.get("famous") or facts.get("births") or [], 8)
    ev = lst(facts.get("events") or [], 6)
    if born or ev:
        out.append(f'<div class="stack"></div><div class="grid g2">'
                   f'<section class="card"><h2>⭐ {esc(core.bday_label(today.day, today.month))} народились</h2><ul>{born}</ul></section>'
                   f'<section class="card"><h2>📜 Цей день в історії</h2><ul>{ev}</ul></section></div>'
                   f'<p class="muted small">Факти з української Вікіпедії</p>')
    return "".join(out)


@app.get("/records", response_class=HTMLResponse)
async def records(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Рекорди", records_html(guild_id()), user, "/records")


def records_html(gid: int) -> str:
    stored = {r["key"]: r for r in core.db.q("SELECT * FROM records WHERE guild_id=?", (gid,))}
    cards = ""
    for key, (title, fmt, _) in core.RECORD_INFO.items():
        r = stored.get(key)
        val = esc(fmt(r["value"])) if r else "—"
        sub = (f'{esc(dirs.name(r["user_id"])) + " · " if r and r["user_id"] else ""}{when(r["ts"], "%d.%m.%Y")}'
               if r else "ще не встановлено")
        cards += kpi(title, val, sub)
    ach = core.db.q("SELECT user_id, COUNT(*) n, GROUP_CONCAT(key) ks, SUM(fake) fk FROM achievements WHERE guild_id=?"
                    " GROUP BY user_id ORDER BY n DESC", (gid,))
    total_a = len(core.ACHIEVEMENTS)
    ar = [f'<tr><td class="rank">{medal(i)}</td><td>{who(r["user_id"])}'
          f'<br><span class="muted small">{esc(core.tier_counts(r["ks"].split(",")))}</span></td><td>{bar(r["n"], total_a)}</td>'
          f'<td class="num">{r["n"]} з {total_a}'
          f'{"<br><span class=muted small>🎭 " + str(r["fk"]) + " фальшивих</span>" if r["fk"] else ""}</td></tr>'
          for i, r in enumerate(ach)]
    cnt = {r["key"]: r["n"] for r in core.db.q("SELECT key, COUNT(*) n FROM achievements WHERE guild_id=? AND fake=0 GROUP BY key", (gid,))}
    rl = [f'<tr><th scope="row">{esc(core.ach_label(a) if not a.secret or cnt.get(a.key) else core.TIERS[a.tier][0] + " ???")}</th><td class="muted small">{esc("???" if a.secret and not cnt.get(a.key) else a.desc)}'
          f'</td><td class="num">{cnt.get(a.key, 0)}</td></tr>'
          for a in sorted(core.ACHIEVEMENTS, key=lambda a: cnt.get(a.key, 0))]
    return (head("Рекорди сервера", "Найкращі результати за весь час і хто збирає досягнення")
            + f'<section class="grid kpis" aria-label="Рекорди">{cards}</section><div class="stack"></div>'
            f'<div class="grid g2 start"><section class="card" aria-labelledby="r1"><h2 id="r1">🏅 Мисливці за досягненнями</h2>'
            f'{table("Хто має найбільше досягнень", ["Місце", "Хто", "", "#Досягнень"], ar, "stats-hunters") if ar else empty("Поки ні в кого", "🥚")}</section>'
            f'<section class="card" aria-labelledby="r2"><h2 id="r2">💎 Від найрідкісніших</h2>'
            f'{table("Досягнення за рідкісністю", ["Досягнення", "Умова", "#У скількох"], rl)}</section></div>')


import kinoweb  # noqa: E402,F401 — кінозал (/kino): маршрути реєструються при імпорті
import gamelinks  # noqa: E402,F401 — ігрові акаунти (/games/accounts)
import bdayweb  # noqa: E402,F401
