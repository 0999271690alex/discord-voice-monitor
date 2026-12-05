"""Сайт статистики голосових: вхід через Discord, доступ — як у бота (адміни + ролі з /setup role-add).

Запуск: venv/bin/uvicorn web:app --host 127.0.0.1 --port 8080
Назовні його виставляє Tailscale Funnel (HTTPS), порт на роутері відкривати не треба.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import os
import re
import secrets
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.middleware.sessions import SessionMiddleware

import bot as core  # та сама статистика, що й у Discord (бот при імпорті не запускається)
import fun

API = "https://discord.com/api/v10"
CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "1578762023351881952")
CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "")
WEB_URL = os.getenv("WEB_URL", "http://localhost:8080").rstrip("/")
REDIRECT_URI = WEB_URL + "/callback"
ADMIN_BITS = 0x8 | 0x20          # Administrator | Manage Server
CACHE_TTL = 600                   # с: учасники, канали, ролі з Discord
ACCESS_TTL = 300                  # с: як часто перевіряти, чи доступ досі є
PERIOD_LABEL = {1: "24 години", 7: "Тиждень", 30: "Місяць", 0: "Весь час"}


def _secret_key() -> str:
    path = os.path.join(core.BASE, "data", "web_secret")
    if not os.path.exists(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(48))
    with open(path) as f:
        return f.read().strip()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SessionMiddleware, secret_key=_secret_key(), session_cookie="vm_session",
                   max_age=14 * 86400, same_site="lax", https_only=WEB_URL.startswith("https"))


# ─── Довідник із Discord (імена, аватарки, канали, ролі) ────────────────────

class Directory:
    def __init__(self):
        self.ts = 0.0
        self.lock = asyncio.Lock()
        self.members: dict[int, dict] = {}
        self.channels: dict[int, str] = {}
        self.roles: dict[int, int] = {}
        self.owner = 0
        self.guild_name = "Сервер"
        self.guild_icon = ""

    async def refresh(self, gid: int) -> None:
        if time.time() - self.ts < CACHE_TTL:
            return
        async with self.lock:
            if time.time() - self.ts < CACHE_TTL:
                return
            h = {"Authorization": f"Bot {core.TOKEN}"}
            async with httpx.AsyncClient(timeout=15, headers=h) as c:
                g = (await c.get(f"{API}/guilds/{gid}")).json()
                chans = (await c.get(f"{API}/guilds/{gid}/channels")).json()
                members, after = [], 0
                while True:
                    page = (await c.get(f"{API}/guilds/{gid}/members", params={"limit": 1000, "after": after})).json()
                    if not isinstance(page, list) or not page:
                        break
                    members += page
                    if len(page) < 1000:
                        break
                    after = page[-1]["user"]["id"]
            if "id" not in g:
                raise RuntimeError(f"Discord guild fetch failed: {g}")
            self.owner = int(g["owner_id"])
            self.guild_name = g.get("name", "Сервер")
            self.guild_icon = (f"https://cdn.discordapp.com/icons/{gid}/{g['icon']}.png?size=64"
                               if g.get("icon") else "")
            self.roles = {int(r["id"]): int(r["permissions"]) for r in g.get("roles", [])}
            self.channels = {int(ch["id"]): ch["name"] for ch in chans if isinstance(ch, dict)}
            self.members = {}
            for m in members:
                u = m["user"]
                uid = int(u["id"])
                av = (f"https://cdn.discordapp.com/avatars/{uid}/{u['avatar']}.png?size=64" if u.get("avatar")
                      else f"https://cdn.discordapp.com/embed/avatars/{(uid >> 22) % 6}.png")
                self.members[uid] = {"name": m.get("nick") or u.get("global_name") or u["username"],
                                     "avatar": av, "roles": [int(r) for r in m.get("roles", [])],
                                     "bot": bool(u.get("bot"))}
            self.ts = time.time()

    def name(self, uid: int) -> str:
        m = self.members.get(uid)
        return m["name"] if m else f"#{str(uid)[-4:]}"

    def avatar(self, uid: int) -> str:
        m = self.members.get(uid)
        return m["avatar"] if m else f"https://cdn.discordapp.com/embed/avatars/{(uid >> 22) % 6}.png"

    def channel(self, cid: int | None) -> str:
        return self.channels.get(cid or 0, "канал")

    def can_see(self, gid: int, uid: int) -> bool:
        m = self.members.get(uid)
        if not m:
            return False
        if uid == self.owner:
            return True
        perms = self.roles.get(gid, 0)
        for r in m["roles"]:
            perms |= self.roles.get(r, 0)
        if perms & ADMIN_BITS:
            return True
        return bool(set(m["roles"]) & core.db.roles(gid))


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


# ─── HTML ───────────────────────────────────────────────────────────────────

esc = html.escape

CSS = """
:root{--bg:#1e1f22;--card:#2b2d31;--card2:#313338;--fg:#dbdee1;--mute:#949ba4;--acc:#5865f2;--hot:#ff4d6d;
--gold:#f1c40f;--green:#23a55a}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.45 "gg sans","Segoe UI",system-ui,-apple-system,Roboto,sans-serif}
a{color:#00a8fc;text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;z-index:5;background:#111214;border-bottom:1px solid #000;
display:flex;align-items:center;gap:18px;padding:10px 22px;flex-wrap:wrap}
header .brand{display:flex;align-items:center;gap:10px;font-weight:700;color:#fff;font-size:17px}
header .brand img{width:30px;height:30px;border-radius:50%}
nav{display:flex;gap:4px;flex-wrap:wrap}nav a{color:var(--mute);padding:6px 11px;border-radius:6px;font-weight:600}
nav a.on,nav a:hover{background:var(--card2);color:#fff;text-decoration:none}
header .me{margin-left:auto;display:flex;align-items:center;gap:8px;color:var(--mute);font-size:14px}
header .me img{width:26px;height:26px;border-radius:50%}
main{max-width:1180px;margin:0 auto;padding:22px}
h1{font-size:26px;margin:4px 0 14px;color:#fff}h2{font-size:18px;margin:0 0 12px;color:#fff}
.periods{display:flex;gap:6px;margin:0 0 18px;flex-wrap:wrap}
.periods a{background:var(--card);color:var(--fg);padding:6px 14px;border-radius:999px;font-weight:600;font-size:14px}
.periods a.on{background:var(--acc);color:#fff}.periods a:hover{text-decoration:none;background:var(--card2)}
.grid{display:grid;gap:16px}.g2{grid-template-columns:repeat(auto-fit,minmax(340px,1fr))}
.g4{grid-template-columns:repeat(auto-fit,minmax(170px,1fr))}
.card{background:var(--card);border-radius:12px;padding:18px;min-width:0}
.stat .v{font-size:26px;font-weight:800;color:#fff}.stat .l{color:var(--mute);font-size:13px;text-transform:uppercase;
letter-spacing:.04em}
.joke{background:var(--card2);border-left:4px solid var(--acc);padding:10px 14px;border-radius:8px;margin:14px 0;
color:#e3e5e8}
.joke.small{font-size:13px;margin:8px 0 0;padding:6px 10px;border-left-width:3px}
table{width:100%;border-collapse:collapse}td,th{padding:7px 6px;text-align:left;vertical-align:middle}
th{color:var(--mute);font-size:12px;text-transform:uppercase;font-weight:700}
tr+tr td{border-top:1px solid #3f4147}
.who{display:flex;align-items:center;gap:9px;min-width:0}.who img{width:28px;height:28px;border-radius:50%;flex:none}
.who span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bar{height:8px;background:#1e1f22;border-radius:4px;overflow:hidden;min-width:80px}
.bar i{display:block;height:100%;background:linear-gradient(90deg,var(--acc),#8b5cf6)}
.rank{width:34px;font-weight:800;color:var(--mute)}.num{text-align:right;white-space:nowrap;font-weight:700}
.muted{color:var(--mute)}.small{font-size:13px}.live{color:var(--green);font-weight:700}
.pill{display:inline-block;background:var(--card2);border-radius:999px;padding:2px 10px;margin:3px 4px 0 0;font-size:13px}
.ach{display:flex;gap:10px;align-items:flex-start;padding:8px 0}.ach.locked{opacity:.38}
.profile{display:flex;gap:18px;align-items:center;margin-bottom:16px}.profile img{width:84px;height:84px;border-radius:50%}
.lb h2{font-size:16px}canvas{max-height:280px}
.ev{font-size:14px}.ev td:first-child{white-space:nowrap;color:var(--mute);width:120px}
form.filters{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
select,input,button{background:var(--card2);color:var(--fg);border:1px solid #1e1f22;border-radius:6px;padding:7px 10px;font:inherit}
button{background:var(--acc);color:#fff;border:0;font-weight:700;cursor:pointer}
.login{max-width:420px;margin:12vh auto;text-align:center}
.btn{display:inline-block;background:var(--acc);color:#fff;padding:12px 22px;border-radius:8px;font-weight:700}
.btn:hover{text-decoration:none;filter:brightness(1.1)}
.pager{display:flex;gap:10px;justify-content:center;margin-top:14px}
footer{color:var(--mute);text-align:center;font-size:12px;padding:30px}
"""

NAV = [("/", "Огляд"), ("/leaderboard", "Лідерборд"), ("/history", "Історія"),
       ("/moderation", "Модерація"), ("/music", "Музика"), ("/records", "Рекорди")]


def page(title: str, body: str, user: dict | None = None, active: str = "", charts: bool = False) -> HTMLResponse:
    nav = "".join(f'<a href="{h}" class="{"on" if h == active else ""}">{t}</a>' for h, t in NAV) if user else ""
    me = (f'<div class="me"><img src="{esc(dirs.avatar(user["id"]))}" alt="">{esc(dirs.name(user["id"]))}'
          f' · <a href="/logout">вийти</a></div>') if user else ""
    icon = f'<img src="{esc(dirs.guild_icon)}" alt="">' if dirs.guild_icon else "📊"
    js = '<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>' if charts else ""
    doc = f"""<!DOCTYPE html><html lang="uk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)} · Голосові</title>
<meta name="robots" content="noindex"><style>{CSS}</style>{js}</head><body>
<header><a class="brand" href="/">{icon}{esc(dirs.guild_name)} · голосові</a><nav>{nav}</nav>{me}</header>
<main>{body}</main><footer>Дані — бот mon. Час — {core.TZ}.</footer></body></html>"""
    return HTMLResponse(doc, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                      "Referrer-Policy": "same-origin"})


def who(uid: int, link: bool = True) -> str:
    inner = f'<img src="{esc(dirs.avatar(uid))}" alt="" loading="lazy"><span>{esc(dirs.name(uid))}</span>'
    return f'<a class="who" href="/u/{uid}">{inner}</a>' if link else f'<div class="who">{inner}</div>'


def periods(cur: int, base: str, extra: str = "") -> str:
    return '<div class="periods">' + "".join(
        f'<a class="{"on" if p == cur else ""}" href="{base}?p={p}{extra}">{t}</a>'
        for p, t in PERIOD_LABEL.items()) + "</div>"


def stat(label: str, value: str, sub: str = "") -> str:
    s = f'<div class="muted small">{sub}</div>' if sub else ""
    return f'<div class="card stat"><div class="l">{esc(label)}</div><div class="v">{value}</div>{s}</div>'


def joke(text: str, small: bool = False) -> str:
    return f'<div class="joke{" small" if small else ""}">{esc(text)}</div>' if text else ""


def when(ts: int, fmt: str = "%d.%m %H:%M") -> str:
    return dt.datetime.fromtimestamp(ts, core.TZ).strftime(fmt)


_chart_n = 0


def chart(kind: str, labels: list, values: list, label: str, highlight_max: bool = True) -> str:
    global _chart_n
    _chart_n += 1
    cid = f"c{_chart_n}"
    peak = max(range(len(values)), key=values.__getitem__) if values and highlight_max else -1
    colors = ["#ff4d6d" if i == peak else "#5865f2" for i in range(len(values))]
    cfg = {"type": kind, "data": {"labels": labels, "datasets": [{
        "label": label, "data": values, "backgroundColor": colors if kind == "bar" else "rgba(88,101,242,.25)",
        "borderColor": "#5865f2", "borderRadius": 4, "fill": True, "tension": .3}]},
        "options": {"plugins": {"legend": {"display": False}}, "maintainAspectRatio": False,
                    "scales": {"x": {"ticks": {"color": "#949ba4"}, "grid": {"display": False}},
                               "y": {"ticks": {"color": "#949ba4"}, "grid": {"color": "#3f4147"}, "beginAtZero": True}}}}
    return (f'<div style="height:260px"><canvas id="{cid}"></canvas></div>'
            f'<script>new Chart(document.getElementById("{cid}"),{json.dumps(cfg)});</script>')


def hours_charts(rows, since: int, now: int) -> str:
    hours, wdays = core.spread(rows, since, now)
    return (f'<div class="grid g2"><div class="card"><h2>🕐 По годинах доби, год</h2>'
            f'{chart("bar", [f"{h:02d}" for h in range(24)], [round(x / 3600, 1) for x in hours], "год")}</div>'
            f'<div class="card"><h2>📅 По днях тижня, год</h2>'
            f'{chart("bar", core.WEEKDAYS, [round(x / 3600, 1) for x in wdays], "год")}</div></div>')


def daily_chart(rows, since: int, now: int, title: str = "📈 Час у войсі по днях, год") -> str:
    if not rows:
        return ""
    start = max(since, min(r["start"] for r in rows), now - 90 * 86400)
    days = core.per_day(rows, start, now)
    d0, d1 = core.local_date(start), core.local_date(now)
    dates = [d0 + dt.timedelta(days=i) for i in range((d1 - d0).days + 1)]
    return (f'<div class="card"><h2>{title}</h2>'
            f'{chart("bar", [d.strftime("%d.%m") for d in dates], [round(days.get(d, 0) / 3600, 1) for d in dates], "год")}</div>')


MENTION = re.compile(r"<([@#])(\d+)>")


def event_html(e) -> str:
    text = core.describe(e["kind"], e["user_id"], e["actor_id"], e["channel_id"], e["other_channel_id"], e["duration"])
    text = esc(text)

    def sub(m):
        i = int(m.group(2))
        if m.group(1) == "@":
            return f'<a href="/u/{i}">{esc(dirs.name(i))}</a>'
        return f"<b>#{esc(dirs.channel(i))}</b>"
    text = MENTION.sub(sub, text.replace("&lt;", "<").replace("&gt;", ">"))
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)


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
        return None, page("Немає доступу", f"""<div class="login card"><h1>🔒 Немає доступу</h1>
<p>Статистику бачать адміни й ролі, яким дали доступ командою <code>/setup role-add</code>.</p>
<p class="muted">Ти увійшов(-ла) як {esc(dirs.name(user["id"]))}. <a href="/logout">Вийти</a></p></div>""")
    return user, None


def period_arg(request: Request, default: int = 7) -> int:
    try:
        p = int(request.query_params.get("p", default))
    except ValueError:
        p = default
    return p if p in PERIOD_LABEL else default


# ─── Вхід через Discord ─────────────────────────────────────────────────────

@app.get("/login-page", response_class=HTMLResponse)
async def login_page(request: Request):
    try:
        await dirs.refresh(guild_id())
    except Exception:  # noqa: BLE001 — сторінка входу має відкриватись завжди
        pass
    return page("Вхід", """<div class="login card"><h1>📊 Статистика голосових</h1>
<p class="muted">Хто, коли і скільки сидів у войсі. Доступ — для адмінів і ролей з доступом.</p>
<p><a class="btn" href="/login">Увійти через Discord</a></p></div>""")


@app.get("/login")
async def login(request: Request):
    if not CLIENT_SECRET:
        return page("Налаштування", '<div class="login card"><h1>⚙️ Ще не налаштовано</h1>'
                    '<p>У <code>.env</code> бракує <code>DISCORD_CLIENT_SECRET</code>.</p></div>')
    state = secrets.token_urlsafe(24)
    request.session["state"] = state
    q = urlencode({"client_id": CLIENT_ID, "response_type": "code", "redirect_uri": REDIRECT_URI,
                   "scope": "identify", "state": state, "prompt": "none"})
    return RedirectResponse(f"https://discord.com/oauth2/authorize?{q}")


@app.get("/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    expected = request.session.pop("state", None)
    if not code or not expected or not secrets.compare_digest(state, expected):
        return RedirectResponse("/login-page")
    async with httpx.AsyncClient(timeout=15) as c:
        tok = await c.post(f"{API}/oauth2/token", data={
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "authorization_code",
            "code": code, "redirect_uri": REDIRECT_URI})
        if tok.status_code != 200:
            return page("Помилка входу", '<div class="login card"><h1>Не вдалося увійти</h1>'
                        '<p><a href="/login">Спробувати ще раз</a></p></div>')
        me = (await c.get(f"{API}/users/@me",
                          headers={"Authorization": f"Bearer {tok.json()['access_token']}"})).json()
    request.session.clear()
    request.session["uid"] = int(me["id"])
    _access.pop(int(me["id"]), None)
    return RedirectResponse("/")


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login-page")


@app.get("/healthz")
async def healthz():
    return Response("ok")


# ─── Сторінки ───────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Огляд", overview_html(guild_id(), period_arg(request)), user, "/", charts=True)


def overview_html(gid: int, p: int) -> str:
    now = core.now_ts()
    since = core.since_for(p, now)
    rows = core.session_rows(gid, since, now)
    times = core.per_user_time(gid, since, now)
    total = sum(times.values())
    hours, wdays = core.spread(rows, since, now)
    joins = core.count_events(gid, since, ("join",))
    used: set = set()
    out = [f"<h1>Огляд · {PERIOD_LABEL[p].lower()}</h1>", periods(p, "/")]
    peak_h = max(range(24), key=hours.__getitem__) if total else None
    out.append('<div class="grid g4">'
               + stat("Разом у войсі", core.fmt_dur(total))
               + stat("Людей", str(len(times)))
               + stat("Заходів", str(joins))
               + stat("Пікова година", f"{peak_h:02d}:00" if peak_h is not None else "—",
                      core.WEEKDAYS[max(range(7), key=wdays.__getitem__)] if total else "")
               + "</div>")
    out.append(joke(fun.time_joke(total, "server", used)))

    live = [r for r in rows if r["live"]]
    if live:
        by_ch: dict[int, list] = {}
        for r in live:
            by_ch.setdefault(r["channel_id"], []).append(r)
        items = "".join(
            f'<div style="margin-bottom:10px"><b>🔊 {esc(dirs.channel(ch))}</b><br>'
            + "".join(f'<span class="pill">{esc(dirs.name(r["user_id"]))} · з {when(r["start"], "%H:%M")}</span>'
                      for r in sorted(rs, key=lambda r: r["start"]))
            + "</div>" for ch, rs in by_ch.items())
        out.append(f'<div class="card" style="margin-bottom:16px"><h2><span class="live">●</span> Зараз у войсі</h2>{items}</div>')

    top = sorted(times.items(), key=lambda kv: kv[1], reverse=True)[:20]
    peak = top[0][1] if top else 1
    trs = "".join(
        f'<tr><td class="rank">{core.MEDALS[i] if i < 3 else i + 1}</td><td>{who(u)}</td>'
        f'<td style="width:40%"><div class="bar"><i style="width:{t * 100 / peak:.0f}%"></i></div></td>'
        f'<td class="num">{core.fmt_dur(t)}</td><td class="num small">'
        f'{"🔥" + str(s) if (s := core.user_streak(gid, u)[0]) >= 2 else ""}</td></tr>'
        for i, (u, t) in enumerate(top))
    lead = joke(fun.time_joke(top[0][1], "total", used), small=True) if top else ""
    out.append(f'<div class="grid g2"><div class="card"><h2>🏆 Хто найбільше сидить</h2>'
               f'<table>{trs or "<tr><td class=muted>Поки порожньо</td></tr>"}</table>{lead}</div>')
    pairs = core.overlaps(rows, since, now)
    pair_html = ""
    for (a, b), t in sorted(pairs.items(), key=lambda kv: kv[1], reverse=True)[:5]:
        pair_html += (f'<tr><td>{who(a)}</td><td class="muted">+</td><td>{who(b)}</td>'
                      f'<td class="num">{core.fmt_dur(t)}</td></tr>')
    pj = joke(fun.time_joke(max(pairs.values()), "together", used), small=True) if pairs else ""
    out.append(f'<div class="card"><h2>💞 Хто з ким сидить найбільше</h2>'
               f'<table>{pair_html or "<tr><td class=muted>Поки нікого</td></tr>"}</table>{pj}</div></div>')
    out.append('<div style="height:16px"></div>' + daily_chart(rows, since, now))
    out.append('<div style="height:16px"></div>' + hours_charts(rows, since, now))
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
    for title, kind, value, show, elig in core.LB_ITEMS:
        ranked = sorted(((value(w), -w.first, uid, w) for uid, w in data.items() if not elig or elig(w)),
                        key=lambda x: (x[0], x[1]), reverse=True)
        ranked = [x for x in ranked if x[0] > 0][:10]
        if not ranked:
            continue
        peak = ranked[0][0] or 1
        trs = "".join(
            f'<tr><td class="rank">{core.MEDALS[i] if i < 3 else i + 1}</td><td>{who(uid)}</td>'
            f'<td style="width:30%"><div class="bar"><i style="width:{v * 100 / peak:.0f}%"></i></div></td>'
            f'<td class="num">{esc(show(v, w))}</td></tr>' for i, (v, _, uid, w) in enumerate(ranked))
        cards.append(f'<div class="card lb"><h2>{esc(title)}</h2><table>{trs}</table>'
                     f'{joke(core.joke_for(kind, ranked[0][0], used), small=True)}</div>')
    body = "".join(cards) or '<div class="card muted">Поки нема кого рахувати 😴</div>'
    return (f"<h1>🏁 Лідерборд · {PERIOD_LABEL[p].lower()}</h1>{periods(p, '/leaderboard')}"
            f'<div class="grid g2">{body}</div>')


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
    head = (f'<div class="profile"><img src="{esc(dirs.avatar(uid))}" alt=""><div><h1 style="margin:0">'
            f'{esc(dirs.name(uid))}</h1><div class="muted">{PERIOD_LABEL[p]}</div></div></div>')
    if not rows:
        return head + periods(p, f"/u/{uid}") + '<div class="card muted">У войсі за цей час не з\'являвся(-лась).</div>'
    used: set = set()
    total = sum(core.clip(r, since, now) for r in rows)
    visits = core.count_events(gid, since, ("join",), uid=uid) or len(rows)
    longest = max(rows, key=lambda r: r["end"] - r["start"])
    muted = sum(r["muted"] for r in rows)
    stream = sum(r["streaming"] for r in rows)
    cur, best = core.user_streak(gid, uid)
    ranking = sorted(core.per_user_time(gid, since, now).items(), key=lambda kv: kv[1], reverse=True)
    place = next((i for i, (u, _) in enumerate(ranking, 1) if u == uid), len(ranking))
    live = next((r for r in rows if r["live"]), None)
    status = (f'<span class="live">● зараз у #{esc(dirs.channel(live["channel_id"]))}</span>' if live
              else f'<span class="muted">востаннє {when(max(r["end"] for r in rows))}</span>')
    out = [head, f"<p>{status}</p>", periods(p, f"/u/{uid}")]
    out.append('<div class="grid g4">'
               + stat("Загалом", core.fmt_dur(total), f"{core.MEDALS[place - 1] if place <= 3 else '🏅'} {place} місце з {len(ranking)}")
               + stat("Заходів", str(visits), f"⌀ {core.fmt_dur(total / max(visits, 1))} за раз")
               + stat("Найдовша сесія", core.fmt_dur(longest["end"] - longest["start"]), when(longest["start"], "%d.%m.%Y"))
               + stat("З вимкненим мікро", f"{muted * 100 // max(total, 1)}%", core.fmt_dur(muted))
               + stat("Стрімив(-ла)", core.fmt_dur(stream) if stream else "—")
               + stat("Стрік", core.plural(cur, "день", "дні", "днів"), f"рекорд: {best}")
               + "</div>")
    facts = [fun.time_joke(total, "total", used), fun.time_joke(longest["end"] - longest["start"], "session", used),
             fun.time_joke(muted, "mute", used) if muted >= 600 else "", fun.count_joke(visits, used)]
    out.append("".join(joke(f) for f in facts if f))
    out.append(daily_chart(rows, since, now))
    out.append('<div style="height:16px"></div>' + hours_charts(rows, since, now))

    by_ch: dict[int, int] = {}
    for r in rows:
        by_ch[r["channel_id"]] = by_ch.get(r["channel_id"], 0) + core.clip(r, since, now)
    chs = "".join(f'<tr><td>#{esc(dirs.channel(c))}</td><td class="num">{core.fmt_dur(t)}</td></tr>'
                  for c, t in sorted(by_ch.items(), key=lambda kv: kv[1], reverse=True)[:8])
    pairs = core.overlaps(core.session_rows(gid, since, now), since, now)
    mine = sorted(((b if a == uid else a, t) for (a, b), t in pairs.items() if uid in (a, b)),
                  key=lambda kv: kv[1], reverse=True)[:8]
    fr = "".join(f'<tr><td>{who(u)}</td><td class="num">{core.fmt_dur(t)}</td></tr>' for u, t in mine)
    out.append(f'<div style="height:16px"></div><div class="grid g2"><div class="card"><h2>📍 Улюблені канали</h2>'
               f'<table>{chs}</table></div><div class="card"><h2>🤝 З ким сидить</h2>'
               f'<table>{fr or "<tr><td class=muted>Сам(а) по собі</td></tr>"}</table></div></div>')

    got = core.earned(gid, uid)
    achs = "".join(
        f'<div class="ach{"" if a.key in got else " locked"}"><div style="font-size:22px">'
        f'{esc(a.name.split(" ")[0])}</div><div><b>{esc(" ".join(a.name.split(" ")[1:]))}</b><br>'
        f'<span class="muted small">{esc("???" if a.secret and a.key not in got else a.desc)}'
        f'{(" · " + when(got[a.key], "%d.%m.%Y")) if a.key in got else ""}</span></div></div>'
        for a in core.ACHIEVEMENTS)
    evs = core.db.q("SELECT * FROM events WHERE guild_id=? AND (user_id=? OR actor_id=?) ORDER BY ts DESC LIMIT 40",
                    (gid, uid, uid))
    evh = "".join(f"<tr><td>{when(e['ts'])}</td><td>{event_html(e)}</td></tr>" for e in evs)
    out.append(f'<div style="height:16px"></div><div class="grid g2"><div class="card"><h2>🏅 Досягнення · '
               f'{len(got)} з {len(core.ACHIEVEMENTS)}</h2>{achs}</div><div class="card"><h2>🕓 Останні події</h2>'
               f'<table class="ev">{evh}</table><p><a href="/history?user={uid}">Уся історія →</a></p></div></div>')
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
    rows = "".join(f"<tr><td>{when(e['ts'])}</td><td>{event_html(e)}</td></tr>" for e in evs[:per])
    base = f"/history?user={uid or ''}&kind={kind}"
    pager = ('<div class="pager">' + (f'<a href="{base}&page={pg - 1}">← новіші</a>' if pg > 1 else "")
             + (f'<a href="{base}&page={pg + 1}">старіші →</a>' if more else "") + "</div>")
    return (f'<h1>🕓 Історія подій</h1><form class="filters" method="get"><select name="user">{uopts}</select>'
            f'<select name="kind">{kopts}</select><button>Показати</button></form>'
            f'<div class="card"><table class="ev">{rows or "<tr><td></td><td class=muted>Подій немає</td></tr>"}'
            f'</table></div>{pager}')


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
    icons = {"kick": "👢", "move": "↪️", "server_mute": "🔇", "server_deaf": "🙉"}
    head = "".join(f"<th class='num'>{icons[k]}</th>" for k in kinds)
    arows = "".join(
        f"<tr><td>{who(a) if a else '<span class=muted>хтось</span>'}</td>"
        + "".join(f"<td class='num'>{d.get(k, 0) or ''}</td>" for k in kinds) + "</tr>"
        for a, d in sorted(by_actor.items(), key=lambda kv: -sum(kv[1].values())))
    vrows = "".join(f"<tr><td>{who(r['user_id'])}</td><td class='num'>{r['n']}</td></tr>" for r in victims)
    evs = core.db.q(f"SELECT * FROM events WHERE guild_id=? AND ts>=? AND kind IN ({ph}) ORDER BY ts DESC LIMIT 100",
                    (gid, since, *kinds))
    evh = "".join(f"<tr><td>{when(e['ts'])}</td><td>{event_html(e)}</td></tr>" for e in evs)
    return (f"<h1>🛡️ Модерація · {PERIOD_LABEL[p].lower()}</h1>{periods(p, '/moderation')}"
            f'<div class="grid g2"><div class="card"><h2>🩴 Хто модерував</h2><table><tr><th></th>{head}</tr>'
            f'{arows or "<tr><td class=muted>Тихо й мирно</td></tr>"}</table>'
            f'<p class="muted small">👢 викинув · ↪️ перекинув · 🔇 заглушив · 🙉 вимкнув звук</p></div>'
            f'<div class="card"><h2>🥊 Кому найбільше діставалось</h2><table>{vrows or "<tr><td class=muted>Нікому</td></tr>"}'
            f'</table></div></div><div style="height:16px"></div><div class="card"><h2>Останні дії</h2>'
            f'<table class="ev">{evh or "<tr><td></td><td class=muted>Немає</td></tr>"}</table></div>')


@app.get("/music", response_class=HTMLResponse)
async def music(request: Request):
    user, deny = await gate(request)
    if deny:
        return deny
    return page("Музика", music_html(guild_id(), period_arg(request, 30)), user, "/music")


def music_html(gid: int, p: int) -> str:
    since = core.since_for(p, core.now_ts())
    a = (gid, since)
    tracks = core.music_q("SELECT title, url, uploader, COUNT(*) n FROM plays WHERE guild_id=? AND started>=?"
                          " GROUP BY url ORDER BY n DESC, MAX(started) DESC LIMIT 25", a)
    djs = core.music_q("SELECT user_id, COUNT(*) n, COALESCE(SUM(played),0) t, COALESCE(SUM(skipped),0) s FROM plays"
                       " WHERE guild_id=? AND started>=? GROUP BY user_id ORDER BY n DESC LIMIT 15", a)
    artists = core.music_q("SELECT uploader, COUNT(*) n FROM plays WHERE guild_id=? AND started>=? AND uploader!=''"
                           " GROUP BY uploader ORDER BY n DESC LIMIT 15", a)
    recent = core.music_q("SELECT * FROM plays WHERE guild_id=? AND started>=? ORDER BY started DESC LIMIT 30", a)
    tot = core.music_q("SELECT COUNT(*), COALESCE(SUM(played),0), COALESCE(SUM(skipped),0) FROM plays"
                       " WHERE guild_id=? AND started>=?", a)
    n, played, skipped = tot[0] if tot else (0, 0, 0)
    out = [f"<h1>🎵 Музика · {PERIOD_LABEL[p].lower()}</h1>{periods(p, '/music')}"]
    if not n:
        return out[0] + '<div class="card muted">Музичний бот ще нічого не грав за цей час.</div>'
    out.append('<div class="grid g4">' + stat("Треків", str(n)) + stat("Музики", core.fmt_dur(played))
               + stat("Скіпнуто", str(skipped)) + stat("Діджеїв", str(len(djs))) + "</div>")
    out.append(joke(fun.time_joke(played, "music")))
    tr = "".join(f'<tr><td class="rank">{i}</td><td><a href="{esc(t["url"])}" target="_blank" rel="noopener">'
                 f'{esc(t["title"])}</a><div class="muted small">{esc(t["uploader"] or "")}</div></td>'
                 f'<td class="num">×{t["n"]}</td></tr>' for i, t in enumerate(tracks, 1))
    dj = "".join(f'<tr><td class="rank">{core.MEDALS[i] if i < 3 else i + 1}</td><td>{who(d["user_id"])}</td>'
                 f'<td class="num">{d["n"]}</td><td class="num muted small">{core.fmt_dur(d["t"])} · ⏭️{d["s"]}</td></tr>'
                 for i, d in enumerate(djs))
    ar = "".join(f'<tr><td>{esc(x["uploader"])}</td><td class="num">×{x["n"]}</td></tr>' for x in artists)
    rc = "".join(f'<tr><td>{when(r["started"])}</td><td><a href="{esc(r["url"])}" target="_blank" rel="noopener">'
                 f'{esc(r["title"])}</a> <span class="muted small">— {esc(dirs.name(r["user_id"]))}'
                 f'{" · ⏭️" if r["skipped"] else ""}</span></td></tr>' for r in recent)
    out.append(f'<div class="grid g2"><div class="card"><h2>🔥 Топ треків</h2><table>{tr}</table></div>'
               f'<div><div class="card"><h2>🎧 Діджеї</h2><table>{dj}</table></div><div style="height:16px"></div>'
               f'<div class="card"><h2>🎤 Виконавці / канали</h2><table>{ar}</table></div></div></div>'
               f'<div style="height:16px"></div><div class="card"><h2>🕓 Що грало останнім</h2>'
               f'<table class="ev">{rc}</table></div>')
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
        cards += stat(title, val, sub)
    ach = core.db.q("SELECT user_id, COUNT(*) n FROM achievements WHERE guild_id=? GROUP BY user_id ORDER BY n DESC", (gid,))
    total_a = len(core.ACHIEVEMENTS)
    ar = "".join(f'<tr><td class="rank">{core.MEDALS[i] if i < 3 else i + 1}</td><td>{who(r["user_id"])}</td>'
                 f'<td style="width:35%"><div class="bar"><i style="width:{r["n"] * 100 / total_a:.0f}%"></i></div></td>'
                 f'<td class="num">{r["n"]} з {total_a}</td></tr>' for i, r in enumerate(ach))
    rare = core.db.q("SELECT key, COUNT(*) n FROM achievements WHERE guild_id=? GROUP BY key", (gid,))
    cnt = {r["key"]: r["n"] for r in rare}
    rl = "".join(f'<tr><td>{esc(a.name)}</td><td class="muted small">{esc("???" if a.secret and not cnt.get(a.key) else a.desc)}'
                 f'</td><td class="num">{cnt.get(a.key, 0)}</td></tr>'
                 for a in sorted(core.ACHIEVEMENTS, key=lambda a: cnt.get(a.key, 0)))
    return (f'<h1>🏆 Рекорди сервера</h1><div class="grid g4">{cards}</div><div style="height:16px"></div>'
            f'<div class="grid g2"><div class="card"><h2>🏅 Мисливці за досягненнями</h2><table>'
            f'{ar or "<tr><td class=muted>Поки ні в кого</td></tr>"}</table></div>'
            f'<div class="card"><h2>💎 Від найрідкісніших</h2><table><tr><th>Досягнення</th><th></th>'
            f'<th class="num">у скількох</th></tr>{rl}</table></div></div>')
