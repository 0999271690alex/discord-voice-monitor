"""Кінозал на сайті: каталог, плеєр (hls.js), спільний перегляд (WebSocket) і вхід через ЛС від mon.

Підключається в кінці web.py (`import kinoweb`). Відео лежить у /srv/kino/library (тека з контейнера kino,
змонтована лише для читання). Медіа-файли віддаються за підписаним посиланням — так їх відкриває і VLC,
і телевізор без кукі.
"""
from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import hashlib
import hmac
import itertools
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx
from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

import kino
import kino_auto_state
import kino_engine
import kino_netlog
import web as W
import kino_imdb
from web import app, core, esc

LIB = os.getenv("KINO_LIBRARY", "/srv/kino/library")
APK = os.getenv("KINO_APK", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "kino-tv.apk"))
TOKEN_TTL = 12 * 3600          # с: скільки живе посилання на відео (VLC, телевізор)
LOGIN_TTL = 180                # с: скільки чекаємо підтвердження входу в ЛС
SECRET = hashlib.sha256(b"kino-media|" + W._secret_key().encode()).digest()
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
# Адреса сервера в домашній мережі: ТВ-програма бере відео звідти напряму (без шифрування Tailscale, що вантажить слабкий ТВ).
LAN_URL = os.getenv("KINO_LAN_URL", "").rstrip("/")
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
for _col in ("src TEXT", "voices TEXT", "auto_new INTEGER DEFAULT 0", "grp TEXT", "stage TEXT"):   # див. bot.py
    if _col.split()[0] not in {r[1] for r in core.db.c.execute("PRAGMA table_info(kino_items)")}:
        try:
            core.db.c.execute(f"ALTER TABLE kino_items ADD COLUMN {_col}")
        except Exception:  # noqa: BLE001 — бот міг додати одночасно
            pass
# seen — які 10-секундні шматки людина справді переглянула (біти в hex): перемотка їх не додає, повтор не зменшує
if "seen" not in {r[1] for r in core.db.c.execute("PRAGMA table_info(kino_watch)")}:
    core.db.c.execute("ALTER TABLE kino_watch ADD COLUMN seen TEXT")
SEEN_STEP = 10


def seen_secs(h: str | None) -> int:
    try:
        return bin(int(h or "0", 16)).count("1") * SEEN_STEP
    except ValueError:
        return 0


def watched_pct(w) -> int:
    """Скільки людина реально переглянула (а не де зупинилась). Старі записи без обліку — за позицією."""
    if not w["dur"]:
        return 0
    got = seen_secs(w["seen"]) if w["seen"] else w["pos"]
    return min(100, int(100 * got / w["dur"]))


# ─── Доступ ─────────────────────────────────────────────────────────────────

def kino_role_id() -> int | None:
    s = core.db.settings(W.guild_id())
    return s["kino_role"] if s and "kino_role" in s.keys() else None


def kino_full(uid: int) -> bool:
    """Повний доступ до кіно: адміни й роль кіноклубу (та сама, що в Discord)."""
    m = W.dirs.members.get(uid)
    if not m:
        return False
    if W.dirs.is_admin(W.guild_id(), uid):
        return True
    rid = kino_role_id()
    return bool(rid and rid in m["roles"])


def kino_ok(uid: int) -> bool:
    """Кіно бачать кіноклуб, адміни й 🍿 Кінолох (обмежено — див. kino_limited)."""
    return kino_full(uid) or W.dirs.has_role(uid, W.KINOLOH_ROLE)


def kino_limited(uid: int) -> bool:
    """🍿 Кінолох без кіноклубу: додає до KINOLOH_GB за раз, нічого не видаляє, без автоскачування."""
    return not kino_full(uid) and W.dirs.has_role(uid, W.KINOLOH_ROLE)


def limit_gb(uid: int) -> float:
    return min(kino_engine.MAX_GB, W.KINOLOH_GB) if kino_limited(uid) else kino_engine.MAX_GB


kino_engine.limit_for = lambda uid: W.KINOLOH_GB if kino_limited(uid) else None
VIEWER: "contextvars.ContextVar[int]" = contextvars.ContextVar("kino_viewer", default=0)
REQ: "contextvars.ContextVar[Request | None]" = contextvars.ContextVar("kino_req", default=None)   # для CSRF у kinonew


def can_delete(uid: int, it=None) -> bool:
    """Кінолох може лише скасувати своє, що ще не готове (помилково додане)."""
    if not kino_limited(uid):
        return True
    return bool(it) and it["added_by"] == uid and it["state"] not in ("ready", "removed")


NO_AUTO = "🍿 З роллю Кінолох автоскачування нових серій недоступне."
NO_DELETE = "🍿 З роллю Кінолох видаляти не можна — попроси когось із кіноклубу."


def kino_people() -> list[int]:
    """Кого показувати у списку «хто ти?» — учасники з роллю кіноклубу (і власник)."""
    rid = kino_role_id()
    out = [uid for uid, m in W.dirs.members.items()
           if (rid and rid in m["roles"]) or uid == W.dirs.owner or W.dirs.has_role(uid, W.KINOLOH_ROLE)]
    return sorted(out, key=lambda u: W.dirs.name(u).lower())


def login_people() -> list[int]:
    """Хто може увійти за ніком: кіноклуб і всі, кому відкрита статистика (кожен розділ далі перевіряє доступ сам)."""
    gid = W.guild_id()
    out = set(kino_people()) | {u for u in W.dirs.members if W.dirs.can_see(gid, u)}
    return sorted(out, key=lambda u: W.dirs.name(u).lower())


def login_back(nxt: str) -> str:
    return "/login-page" if nxt == "/" else "/kino/login"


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


def fast_path(request: Request | WebSocket) -> bool:
    """Швидкий шлях до відео: Tailscale напряму або домашня мережа (LAN). Лише публічний Funnel — повільний."""
    return bool(request.scope.get("lan_client")) or via_tailnet(request)


HOME_NETS: set[str] = set()          # публічна адреса дому (IPv4, для IPv6 — префікс /64); оновлює _home_net_loop


def _net_key(ip: str) -> str:
    a = ipaddress.ip_address(ip)
    return str(ipaddress.ip_network(f"{a}/64", strict=False)) if a.version == 6 else str(a)


def netcheck_keys(report: bytes | str) -> set[str]:
    """Адреси дому зі звіту `tailscale netcheck --format=json`: GlobalV4 «a.b.c.d:порт», GlobalV6 «[…]:порт»."""
    data, keys = json.loads(report), set()
    for name in ("GlobalV4", "GlobalV6"):
        try:
            keys.add(_net_key(str(data.get(name) or "").rsplit(":", 1)[0].strip("[]")))
        except ValueError:
            pass
    return keys


def lan_home(request: Request, uid: int) -> bool:
    """Чи варто програмі просити в Android 17 доступ до домашньої мережі: запит із дому (LAN або та сама зовнішня
    адреса), а через Tailscale — лише від власника й ролі «Локалки» (чи пристрій у домашній мережі, дивиться програма)."""
    if request.scope.get("lan_client"):
        return True
    if via_tailnet(request):
        return uid == W.dirs.owner or W.dirs.has_lan_role(uid)
    try:
        return _net_key(client_ip(request)) in HOME_NETS
    except ValueError:
        return False


def slow_path(request: Request) -> bool:
    """Чи піде відео вузьким публічним каналом. Програма вдома може відкривати сторінки й через Funnel, а відео брати
    з локальної мережі (Net.lanize у програмі), тому з домашньої адреси 4K їй не міняємо."""
    if fast_path(request):
        return False
    if "KinoTV/" not in request.headers.get("user-agent", ""):
        return True
    try:
        return _net_key(client_ip(request)) not in HOME_NETS
    except ValueError:
        return True


async def kgate(request: Request):
    """→ (user, None) або (None, відповідь). user["id"] — Discord id; user["denied"] — нема доступу до статистики."""
    uid = request.session.get("uid")
    if not uid:
        return None, RedirectResponse("/kino/login")
    await W.dirs.refresh(W.guild_id())
    user = await W.current_user(request)
    REQ.set(request)                                     # сторінці відмови теж треба знати, ТВ це чи ні
    if not kino_ok(uid):
        stats = '<a class="kn-btn kn-ghost" href="/">До статистики</a> ' if W.dirs.can_see(W.guild_id(), uid) else ""
        return None, kpage("Немає доступу", f"""<div class="card center-card"><span class="big" aria-hidden="true">🍿</span>
<h1>Кінозал — лише для кіноклубу</h1>
<p>Візьми роль <b>🍿 Кінолох</b> у каналі <b>#ролі</b> в Discord. Повний доступ (кіноклуб) — пиши <b>{esc(W.dirs.name(W.dirs.owner))}</b> у Discord.</p>
<p class="muted">Ти увійшов(-ла) як {esc(W.dirs.name(uid))}.</p>
<p>{stats}<a class="kn-btn kn-ghost" href="/logout">Вийти</a></p></div>""", None, status=403)
    VIEWER.set(int(uid))
    REQ.set(request)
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


# ─── Версії фільму: однакова тривалість → один перегляд (логіка групування — у kino_engine) ───────
VERSION_DUR_TOL = kino_engine.VERSION_DUR_TOL
movie_dur = kino_engine.movie_dur
movie_n = kino_engine.movie_n
version_cluster = kino_engine.version_cluster


def version_group(it) -> list:
    """Рядки kino_items — версії одного перегляду (мінімум сам it)."""
    return kino_engine.version_group(core.db, it)


def group_ids(iid: int) -> list[int]:
    """id усіх версій одного перегляду (для читання прогресу); для серіалів і одиночних — [iid]."""
    try:
        r = core.db.q("SELECT * FROM kino_items WHERE id=?", (iid,))
        return [x["id"] for x in version_group(r[0])] if r else [iid]
    except Exception:  # noqa: BLE001 — збій групування не має ламати перегляд: працюємо як з окремим записом
        core.log.exception("kino: group_ids %s", iid)
        return [iid]


def primary_id(iid: int, n: int) -> int:
    """Ключ кімнати й прогресу: найменший id групи версій. Для серій і файлів не єдиного файлу фільму — сам iid."""
    try:
        r = core.db.q("SELECT * FROM kino_items WHERE id=?", (iid,))
        if r and n == movie_n(r[0]):
            return min(x["id"] for x in version_group(r[0]))
    except Exception:  # noqa: BLE001 — збій групування не має ламати перегляд
        core.log.exception("kino: primary_id %s", iid)
    return iid


def watch_latest(uid: int, iid: int, n: int | None = None):
    """Найсвіжіший рядок kino_watch людини серед усіх версій групи (чужі старі записи лежать під не-primary id)."""
    ids = group_ids(iid)
    sql = "SELECT * FROM kino_watch WHERE uid=? AND item_id IN (%s)" % ",".join("?" * len(ids))
    args: list = [uid, *ids]
    if n is not None:
        sql += " AND n=?"
        args.append(n)
    r = core.db.q(sql + " ORDER BY ts DESC LIMIT 1", tuple(args))
    return r[0] if r else None


def watch_adopt(uid: int, pid: int, ids: list[int], n: int) -> None:
    """Перед записом позиції під primary: звести рядки людини по групі (див. kino_engine.watch_sync)."""
    kino_engine.watch_sync(core.db, pid, ids, uid, n)


INTRO_CHECKED: dict[int, float] = {}


async def sync_intro(it):
    """Заставку й титри воркер шукає у фоні (старі серіали) або заново (POST /redetect) — тут забираємо результат
    у базу: і нові, і прибрані значення. Повторний пошук видно з іншого intro_ts у meta воркера."""
    meta = meta_of(it)
    if len(meta.get("files") or []) < 2:
        return it
    done = meta.get("intro_done") and meta.get("outro_done")
    if time.monotonic() - INTRO_CHECKED.get(it["id"], -1e9) < (600 if done else 120):
        return it
    INTRO_CHECKED[it["id"]] = time.monotonic()
    try:
        async with httpx.AsyncClient() as c:
            fresh = await asyncio.wait_for(kino.worker("GET", f"/meta?id=k{it['id']}", c), 8)
    except (httpx.HTTPError, kino.KinoError, ValueError, asyncio.TimeoutError):
        return it
    if not fresh.get("intro_done") or (done and fresh.get("intro_ts") == meta.get("intro_ts")):
        return it
    meta = meta_of(item(it["id"]) or it)        # поки чекали воркер, meta в базі могли змінити (TMDB тощо)
    by_n = {f.get("n"): f for f in fresh.get("files") or []}
    for f in meta.get("files") or []:
        src = by_n.get(f.get("n"))
        if src is None:                         # серії вже нема на воркері — не чіпаємо
            continue
        for k in ("intro", "outro"):            # заставка й початок титрів
            if k == "outro" and not fresh.get("outro_done"):
                continue
            if src.get(k):
                f[k] = src[k]
            else:
                f.pop(k, None)
    meta["intro_done"] = 1
    meta["outro_done"] = fresh.get("outro_done") or 0
    meta["intro_ts"] = fresh.get("intro_ts")
    core.db.x("UPDATE kino_items SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), it["id"]))
    return item(it["id"]) or it


def ep_label(f: dict, i: int) -> str:
    s, e = kino.episode_of(f.get("src", ""))
    if e:
        return f"S{s or 1:02d}E{e:02d}" if s else f"Серія {e}"
    return f"Файл {i + 1}"


def quality(f: dict) -> str:
    h = f.get("height") or 0
    w = f.get("width") or 0
    return "2K" if h > 1200 or w > 2000 else "1080p" if h > 800 or w > 1600 else "720p" if h > 560 or w > 1100 else f"{h}p" if h else "?"


# ─── Детально про якість (сторінка фільму/серії і сторінка роздачі) ─────────

RE_SRC = [(r"remux", "Remux — диск без перестискання, найкраща якість"),
          (r"blu-?ray|bdrip|bd-?rip|\bbd\b|hdrip", "BDRip — перестиснуто з Blu-ray"),
          (r"web-?dl", "WEB-DL — зі стрімінгу без перестискання"),
          (r"web-?rip|\bweb\b", "WEBRip — записано зі стрімінгу"),
          (r"hdtv", "HDTV — запис з телебачення"),
          (r"dvd", "DVDRip — з DVD (стара якість)"),
          (r"\bcam\b|\bts\b|telesync|camrip", "CAM/TS — знято камерою в кінотеатрі, погано")]
ACODEC = {"aac": "AAC", "mp3": "MP3", "ac3": "Dolby Digital (AC3)", "eac3": "Dolby Digital Plus (E-AC3)",
          "dts": "DTS", "truehd": "Dolby TrueHD", "flac": "FLAC", "opus": "Opus", "vorbis": "Vorbis", "mp2": "MP2"}
VCODEC = {"h264": "H.264 (AVC)", "hevc": "H.265 (HEVC)", "av1": "AV1", "mpeg4": "MPEG-4 / XviD",
          "mpeg2video": "MPEG-2", "vc1": "VC-1", "vp9": "VP9"}


def _ch(n) -> str:
    return {1: "моно", 2: "стерео 2.0", 6: "5.1", 7: "6.1", 8: "7.1"}.get(n or 0, f"{n} кан." if n else "")


def _acodec(a: dict) -> str:
    c = ACODEC.get(a.get("codec") or "", (a.get("codec") or "?").upper())
    prof = a.get("profile") or ""
    if a.get("codec") == "dts" and "MA" in prof:
        c = "DTS-HD Master Audio"
    elif a.get("codec") == "dts" and "HRA" in prof:
        c = "DTS-HD HR"
    if re.search(r"atmos|joc", prof + " " + (a.get("title") or ""), re.I):
        c += " · Atmos"
    return c


def quality_card(info: dict, release: str = "", size: int = 0, dur: float = 0, note: str = "", approx: bool = False) -> str:
    """Блок «🎞 Якість»: що за картинка й звук, наскільки добре і де це піде."""
    w, h = info.get("width") or 0, info.get("height") or 0
    p = kino.parse_release(release or "")
    vc = info.get("vcodec") or ("hevc" if p["hevc"] else "h264" if release and p["avc"] else "")
    if not h and p["res"]:
        h = p["res"]
    res_name = ("4K" if h > 1600 or w > 3000 else quality({"width": w, "height": h})) if (w or h) else "?"
    size = info.get("size") or size
    dur = info.get("duration") or dur
    br = info.get("vbr") or info.get("br") or (size * 8 / dur if size and dur else 0)
    rows = []
    pic = [f"{w}×{h}" if w and h else "", res_name if res_name != "?" else ""]
    rows.append(("🖼 Картинка", " · ".join(x for x in pic if x) or "невідомо"))
    vbits = [VCODEC.get(vc, (vc or "").upper())] if vc else []
    if info.get("bits") == 10:
        vbits.append("10 біт")
    if info.get("fps"):
        vbits.append(f'{info["fps"]:.3f}'.rstrip("0").rstrip(".").replace(".", ",") + " кадр/с")
    if vbits:
        rows.append(("🎥 Кодек", " · ".join(vbits)))
    hdr = []
    if info.get("dv") or re.search(r"\bdv\b|dolby ?vision", release, re.I):
        hdr.append("Dolby Vision")
    if info.get("hlg"):
        hdr.append("HLG")
    elif info.get("hdr") or (not info and p["hdr"]):
        hdr.append("HDR10")
    rows.append(("🌈 Динамічний діапазон", " + ".join(hdr) if hdr else "SDR — звичайний"))
    grade = 0
    if br:
        k = {"hevc": 0.6, "av1": 0.5}.get(vc, 1.0) * (2.5 if res_name == "4K" else 1.6 if res_name == "2K" else
                                                    1 if res_name == "1080p" else 0.5 if res_name == "720p" else 0.3)
        mb = br / 1e6
        grade = 3 if mb >= 8 * k else 2 if mb >= 4 * k else 1
        rate = {3: "висока", 2: "нормальна", 1: "низька — можуть бути квадратики в темних сценах"}[grade]
        rows.append(("📶 Бітрейт", f'{"≈ " if approx or not info.get("vbr") else ""}{mb:.1f} Мбіт/с'.replace(".", ",")
                     + f" — {rate} для {res_name}"))
    src = next((d for r, d in RE_SRC if re.search(r, release or "", re.I)), "")
    if src:
        rows.append(("📀 Джерело", src))
    aud = info.get("audio") or []
    if aud:
        lis = []
        for i, a in enumerate(aud):
            name = ua_track(a.get("label") or a.get("title") or a.get("lang") or f"Доріжка {i + 1}")
            lang = {"ukr": "🇺🇦 ", "uk": "🇺🇦 ", "eng": "🇬🇧 ", "en": "🇬🇧 "}.get(a.get("lang") or "", "")
            tech = " · ".join(x for x in (_acodec(a) if a.get("codec") else "", _ch(a.get("channels"))) if x)
            ok = "" if not a.get("codec") else (" ✓ браузер грає" if a["codec"] in ("aac", "mp3")
                                                else " — у кінозал не піде (браузер не грає, є українська AAC)" if a.get("conv") == "skip"
                                                else " — для браузера перестискається" if a.get("conv") else "")
            lis.append(f'<li>{lang}{esc(name)}{f" <span class=muted>— {esc(tech)}{ok}</span>" if tech else ""}</li>')
        rows.append(("🔊 Звук", f'<ul class="k-ql">{"".join(lis)}</ul>'))
    subs = info.get("subs") or []
    if subs:
        rows.append(("💬 Субтитри", esc(", ".join(dict.fromkeys(
            (x.get("label") or x.get("title") or x.get("lang") or "?") for x in subs)))))
    tail = []
    if size:
        tail.append(("≈ " if approx else "") + kino.gb(size))
    if dur:
        tail.append(fmt_time(dur))
    if tail:
        rows.append(("📦 Файл", " · ".join(tail)))
    where = []
    if res_name == "4K":
        where.append("⚠️ 4K: у браузері й на слабкому ТВ гальмує — краще VLC або 4K-телевізор.")
    if vc == "hevc":
        where.append("H.265 грають програма кінозалу на ТВ, Safari, Chrome/Edge на ПК з відеокартою; "
                     "якщо чорний екран — кнопка VLC.")
    elif vc in ("h264", ""):
        where.append("H.264 грає скрізь: браузер, телефон, телевізор.")
    elif vc:
        where.append("Цей кодек браузер не грає — кінозал перестискає картинку в H.264 (довше готується).")
    if hdr and "Dolby Vision" in hdr and len(hdr) == 1:
        where.append("Лише Dolby Vision: правильні кольори тільки на ТВ з DV, на інших екранах можуть бути зелено-фіолетові.")
    elif hdr:
        where.append("HDR: на звичайному (не HDR) екрані кольори трохи бляклі.")
    stars = {3: "★★★ відмінна", 2: "★★☆ добра", 1: "★☆☆ так собі"}.get(
        max(1, grade - (1 if res_name in ("?", "480p", "576p") or h and h < 700 else 0)) if grade else 0, "")
    head = (f'<h2>🎞 Якість{f" <span class=k-qstar>{stars}</span>" if stars else ""}'
            '<a class="k-qhelp small" href="/kino/quality">що це означає?</a></h2>')
    body = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)
    return (f'<section class="card k-qual">{head}<dl>{body}</dl>'
            + "".join(f'<p class="muted small">{esc(x)}</p>' for x in where)
            + (f'<p class="muted small">{note}</p>' if note else "") + "</section>")


async def probe_cached(key: str, rel: str | None, keep_fail: bool) -> dict:
    """ffprobe оригіналу через воркер (раз; кеш у meta). Не встиг — порожньо, спробуємо наступного разу."""
    raw = core.db.meta(key)
    if raw is not None:
        try:
            return json.loads(raw)
        except ValueError:
            return {}
    if not rel:
        return {}
    try:
        async with httpx.AsyncClient() as c:
            d = await asyncio.wait_for(kino.worker("POST", "/probe", c, json={"file": rel}), 4)
    except kino.KinoError:
        if keep_fail:
            core.db.set_meta(key, "{}")
        return {}
    except (httpx.HTTPError, asyncio.TimeoutError, ValueError):
        return {}
    core.db.set_meta(key, json.dumps(d, ensure_ascii=False))
    return d


async def item_quality(it, f: dict, n: int) -> str:
    """Якість поточного фільму/серії: що відомо з підготовки + ffprobe оригіналу (якщо він ще лежить)."""
    pr = await probe_cached(f"probe:{it['id']}:{n}", f.get("src"), True) if f.get("src") else {}
    info = {**{k: f.get(k) for k in ("width", "height", "vcodec", "hdr", "duration")}, **{k: v for k, v in pr.items() if v}}
    if pr.get("audio"):
        aud = []
        for i, a in enumerate(pr["audio"][:6]):
            lab = next((x["label"] for x in f.get("audio") or [] if x.get("lang") == a.get("lang")), None)
            aud.append({**a, "label": (a.get("title") and lab and lab) or lab or a.get("title") or a.get("lang"),
                        "skip": any(x.get("label") and x.get("codec") == a.get("codec") and x.get("lang") == a.get("lang")
                                    for x in f.get("skipped_audio") or [])})
        info["audio"] = [{**a, "conv": a.get("codec") not in ("aac", "mp3")} for a in aud if not a["skip"]]
    else:
        info["audio"] = [{"label": a.get("label"), "lang": a.get("lang")} for a in f.get("audio") or []]
    info["subs"] = f.get("subs") or info.get("subs") or []
    files = meta_of(it).get("files") or [f]
    size = info.get("size") or ((it["size"] or 0) // max(1, len(files)))
    sk = ", ".join(f'{x["label"]} ({(x.get("codec") or "?").upper()})' for x in f.get("skipped_audio") or [])
    note = (f"🔇 Не додано: {esc(sk)} — щоб грало в браузері, цей звук довелось би перестискати." if sk else "")
    if not pr:
        note += (" " if note else "") + "Детальніше (бітрейт, біти, формат звуку) — коли оригінал ще роздається."
    return quality_card(info, it["release"] or "", size, f.get("duration") or 0, note, approx=not pr.get("size"))


def fmt_time(sec: float) -> str:
    sec = int(sec or 0)
    h, m = divmod(sec // 60, 60)
    return f"{h}:{m:02d}:{sec % 60:02d}" if h else f"{m}:{sec % 60:02d}"


def watchers(iid: int, n: int | None = None) -> list:
    """Хто дивився: для серії — лише цю серію (n), для фільму — усі його файли разом (CD1/CD2)."""
    if n is not None:
        return core.db.q("SELECT uid, ts, pos, dur, seen FROM kino_watch WHERE item_id=? AND n=? ORDER BY ts DESC",
                         (iid, n))
    by: dict[int, dict] = {}            # фільм на кількох файлах (CD1/CD2) — разом
    ids = group_ids(iid)                # версії одного перегляду (4K/1080p): за (людина, файл) береться найсвіжіший рядок
    got_rows = core.db.q("SELECT uid, n, ts, pos, dur, seen FROM kino_watch WHERE item_id IN (%s) ORDER BY ts DESC"
                         % ",".join("?" * len(ids)), tuple(ids))
    once: set = set()
    for r in got_rows:
        if (r["uid"], r["n"]) in once:
            continue
        once.add((r["uid"], r["n"]))
        got = seen_secs(r["seen"]) if r["seen"] else r["pos"]
        w = by.setdefault(r["uid"], {"uid": r["uid"], "ts": 0, "pos": 0, "dur": 0, "seen": None, "got": 0})
        w["ts"], w["dur"], w["got"] = max(w["ts"], r["ts"]), w["dur"] + (r["dur"] or 0), w["got"] + min(got, r["dur"] or 0)
    for w in by.values():
        w["pos"] = w["got"]
    return sorted(by.values(), key=lambda w: -w["ts"])


def poster_html(it, cls: str = "") -> str:
    grad = f"g{it['id'] % 8 + 1}"
    img = (f'<img src="{esc(it["poster"])}" alt="" loading="lazy" decoding="async">'
           if kino_engine.poster_src(it["poster"]) else "")
    return f'<div class="k-poster {grad} {cls}">{img}<span class="k-ttl">{esc(it["title"])}</span></div>'


# ─── Каталог ────────────────────────────────────────────────────────────────

@app.get("/kino", response_class=HTMLResponse)
async def kino_catalog(request: Request):
    user, deny = await kgate(request)
    if deny:
        return deny
    uid = user["id"]
    return await kinonew.catalog(request, user)


_seed_cache: dict = {"ts": 0.0, "list": []}


async def seed_shelf(request: Request) -> str:
    """Полиця «🌱 Роздаємо»: що бот зараз сам роздає для рейтингу — можна забрати в кінозал і глянути."""
    if not kino_engine.SEED_ON:
        return ""
    if time.monotonic() - _seed_cache["ts"] > 60:
        _seed_cache["ts"] = time.monotonic()   # до await: без паралельних запитів від кількох ТВ
        try:
            _seed_cache["list"] = await asyncio.wait_for(kino_engine.seed_list(core.db), 8)
        except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError, ValueError):
            pass
        _seed_cache["ts"] = time.monotonic()
    lst = _seed_cache["list"]
    cards = []
    for grp in seed_groups(lst):
        x = seed_main(grp)
        it, name = seed_item(x)
        pct = int(100 * x["progress"])
        tags = [f'<span class="k-q">{kino.gb(x["size"])}</span>']
        if len(grp) > 1:
            tags = [f'<span class="k-q" title="Скачано кілька релізів — вибір на сторінці">🎞 {len(grp)} варіанти</span>']
        if all(kino_engine.is_4k(v["name"]) for v in grp):
            tags.append('<span class="k-q k-q4k" title="4K: у браузері може гальмувати">⚠️ 4K</span>')
        tags.append(f'<span class="k-q" title="Роздача — у нас тимчасово">{"🌱 " + seed_until(x) if pct >= 100 else f"⬇ {pct}%"}</span>')
        if any(v.get("iid") for v in grp):
            tags.append('<span class="k-q hd">✅ у кінозалі</span>')
        cards.append(f'<div class="k-cell"><a class="k-film" href="/kino/seed/{esc(x["hash"])}">'
                     f'<span class="k-pwrap">{poster_html(it)}</span>'
                     f'<span class="k-name">{esc(name)}</span><span class="k-tags">{"".join(tags)}</span></a></div>')
    body = (f'<div class="k-grid">{"".join(cards)}</div>' if cards else
            '<p class="muted small">Зараз на полиці порожньо — роздавач візьме щось нове протягом кількох годин.</p>')
    return ('<section class="card"><h2>🌱 Роздаємо — можна глянути</h2>'
            '<p class="muted small">Це наш роздавач сам узяв з Толоки популярне. Тисни на постер — там опис, трейлер '
            'і актори; сподобалось — одна кнопка, і воно в кінозалі (уже скачане, заново качати не треба).</p>'
            + seed_why() + body + '</section>')


def seed_item(x: dict) -> tuple[dict, str]:
    """Автороздача → «запис» у тому ж вигляді, що й фільми кінозалу (для постера й смуги з TMDB)."""
    tm = (x.get("meta") or {}).get("tmdb") or {}
    tl = (x.get("meta") or {}).get("toloka") or {}
    if not (tm or tl):               # не автороздача, а додане в кінозал людьми — назву й постер беремо звідти
        own = core.db.q("SELECT title, year, poster, tmdb_id, kind FROM kino_items WHERE hash=?"
                        " ORDER BY state='removed', id DESC LIMIT 1", (x["hash"],))
        if own:
            o = own[0]
            tm = {"title": o["title"], "year": o["year"], "poster": o["poster"], "id": o["tmdb_id"], "kind": o["kind"]}
    p = kino.parse_release(x["name"])
    title = tm.get("title") or tl.get("title") or kino_engine.guess_title(x["name"])[0] or x["name"]
    year = tm.get("year") or p.get("year")
    it = {"id": int(x["hash"][:6], 16), "title": title, "year": year, "poster": kino_engine.poster_src(tm.get("poster")) or kino_engine.poster_src(tl.get("poster")) or None,
          "overview": tm.get("overview") or tl.get("overview") or "", "tmdb_id": tm.get("id"),
          "kind": tm.get("kind") or ("series" if p["series"] else "movie")}
    return it, title + (f" ({year})" if year else "")


def seed_who(h: str, vids: list[dict]) -> str:
    """«Хто дивився» — як у кінозалі: хто, скільки відсотків, коли (для серіалу — яку серію)."""
    ws = sorted(seed_watch(h).items(), key=lambda kv: -kv[1].get("ts", 0))
    eps = {v["i"]: seed_ep(v["name"]) for v in vids}
    rows = []
    for uid, w in ws[:30]:
        pct = min(100, int(100 * w.get("max", w.get("pos", 0)) / w["dur"])) if w.get("dur") else 0
        ep = eps.get(w.get("n"), "") if len(vids) > 1 else ""
        rows.append(f'<li>{W.who(uid, link=False)}<span class="muted small">{esc(ep) + " · " if ep else ""}{pct}% · '
                    f'{W.when(w.get("ts", 0))}</span></li>')
    body = f'<ul class="k-who">{"".join(rows)}</ul>' if rows else '<p class="muted small">Ще ніхто — будь першим.</p>'
    return f'<section class="card"><h2>Хто дивився</h2>{body}</section>'


def seed_until(x: dict) -> str:
    """До коли роздача в нас: «до 18.12» або, якщо добре роздається, — «поки роздається»."""
    if kino_engine.seed_good(core.db, x["hash"]):
        return "поки роздається"
    return f'до {dt.datetime.fromtimestamp(kino_engine.seed_deadline(core.db, x["hash"], x["added"])):%d.%m}'


def seed_key(x: dict) -> str:
    """Що це за фільм (а не реліз): TMDB, або назва+рік — щоб різні релізи одного фільму були разом."""
    it, _ = seed_item(x)
    if it["tmdb_id"]:
        return f'tmdb:{it["kind"]}:{it["tmdb_id"]}'
    return "t:" + re.sub(r"[^0-9a-zа-яіїєґ]+", "", str(it["title"]).lower()) + f':{it["year"] or ""}'


def seed_groups(lst: list[dict]) -> list[list[dict]]:
    """Роздачі, згруповані за фільмом; порядок — як на полиці (найновіше перше)."""
    groups: dict[str, list[dict]] = {}
    for x in lst:
        groups.setdefault(seed_key(x), []).append(x)
    return list(groups.values())


def seed_main(grp: list[dict]) -> dict:
    """Який реліз показувати першим: скачаний, не 4K (піде всюди), найбільший з таких."""
    return max(grp, key=lambda v: (v["progress"] >= 1, not kino_engine.is_4k(v["name"]), v["size"]))


def seed_label(x: dict) -> str:
    p = kino.parse_release(x["name"])
    low = x["name"].lower()
    src = next((d.split(" — ")[0] for r, d in RE_SRC if re.search(r, low)), "")
    bits = [f'{p["res"]}p' if p["res"] else "", "H.265" if p["hevc"] else "", "HDR" if p["hdr"] else "", src,
            kino.gb(x["size"])]
    return " · ".join(b for b in bits if b)


def seed_variants(x: dict, lst: list[dict]) -> str:
    """Перемикач «інші релізи цього ж фільму» на сторінці роздачі."""
    key = seed_key(x)
    grp = [v for v in lst if seed_key(v) == key]
    if len(grp) < 2:
        return ""
    rows = []
    for v in sorted(grp, key=lambda v: -v["size"]):
        pct = int(100 * v["progress"])
        st = "✅ у кінозалі" if v.get("iid") else ("🌱 скачано" if pct >= 100 else f"⬇ {pct}%")
        lab = f'<b>{esc(seed_label(v))}</b> <span class="muted small">{st}</span>'
        if v["hash"] == x["hash"]:
            rows.append(f'<li class="k-var on" aria-current="true">▶ {lab}</li>')
        else:
            rows.append(f'<li class="k-var"><a href="/kino/seed/{esc(v["hash"])}">{lab}</a></li>')
    return ('<section class="card k-vars"><h2>🎞 Скачано кілька варіантів</h2>'
            '<p class="muted small">Той самий фільм, різні релізи. «Разом» — окремо для кожного варіанту: '
            'домовтесь, який дивитесь.</p>'
            f'<ul class="k-varlist">{"".join(rows)}</ul></section>')


@app.get("/kino/seed/poster/{tid}")
async def kino_seed_poster(request: Request, tid: str):
    """Постер зі сторінки Толоки, збережений у нас (для роздач, яких немає на TMDB)."""
    user, deny = await kgate(request)
    if deny:
        return deny
    if not re.fullmatch(r"\d{1,9}", tid):
        return Response(status_code=404)
    path = os.path.join(kino_engine.SEED_POSTERS, f"{tid}.img")
    try:
        with open(os.path.join(kino_engine.SEED_POSTERS, f"{tid}.type")) as f:
            ctype = f.read().strip()
    except OSError:
        return Response(status_code=404)
    if not ctype.startswith("image/") or "svg" in ctype or not os.path.exists(path):
        return Response(status_code=404)
    return FileResponse(path, media_type=ctype, headers={"Cache-Control": "private, max-age=86400",
                                                         "X-Content-Type-Options": "nosniff"})


@app.get("/kino/seed/{h}", response_class=HTMLResponse)
async def kino_seed_page(request: Request, h: str):
    """Сторінка роздачі роздавача: що це (опис, трейлер, актори з TMDB), навіщо роздаємо і кнопка «в кінозал»."""
    user, deny = await kgate(request)
    if deny:
        return deny
    if not re.fullmatch(r"[0-9a-f]{40}", h):
        return RedirectResponse("/kino", status_code=303)
    try:
        lst = await asyncio.wait_for(kino_engine.seed_list(core.db), 15)
    except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError, ValueError):
        lst = []
    x = next((r for r in lst if r["hash"] == h), None)
    if not x:
        flash(request, "Цієї роздачі вже немає — роздавач її прибрав або її забрали в кінозал.")
        return RedirectResponse("/kino", status_code=303)
    it, name = seed_item(x)
    tm = await kinotmdb.info(it) if it["tmdb_id"] else None
    p = kino.parse_release(x["name"])
    q = [f'{p["res"]}p' if p["res"] else "", "H.265" if p["hevc"] else "", "HDR" if p["hdr"] else ""]
    sub = " · ".join([v for v in q if v] + [kino.gb(x["size"])])
    pct = int(100 * x["progress"])
    good = kino_engine.seed_good(core.db, h)
    gone = dt.datetime.fromtimestamp(kino_engine.seed_deadline(core.db, h, x["added"])).strftime("%d.%m")
    until = seed_until(x)
    # Сторінка — як у фільму з кінозалу; відмінність — підпис «роздача, у нас до …»
    sub = f"{sub} · 🌱 роздача, у нас {until}"
    color = await kinotmdb.tint(it["poster"] or (tm or {}).get("backdrop"))
    tl = (x.get("meta") or {}).get("toloka") or {}
    has_text = bool(tm or it["poster"] or it["overview"] or tl.get("genre"))     # є що показати в описі (TMDB або Толока)
    voices = list(dict.fromkeys(v.strip() for v in (x.get("meta") or {}).get("voices") or [] if (v or "").strip(" ?")))  # «???» — Толока не вказала
    tok = csrf_token(request)
    warn4k = ('<p class="k-note">⚠️ Це 4K: у браузері й на слабкому телевізорі може гальмувати або не піти зовсім. '
              'Найкраще дивитись у VLC на компі або на 4K-телевізорі.</p>') if p["too_big_res"] else ""
    up = f' · зараз віддаємо {speed(x["upspeed"])}' if x["upspeed"] else ""
    ver = app_version(request)
    vids = await seed_videos(h) if pct >= 100 else []

    # ── головна колонка: плеєр (як у кінозалі), «тимчасово», якість, трейлер/актори ──
    if pct < 100:
        player = (f'<section class="card k-sw"><h2>⬇ Ще качається — {pct}%</h2><span class="bar"><i class="w{pct}"></i></span>'
                  '<p class="muted small">Дивитись можна буде, щойно докачається.</p></section>')
    elif ver is not None and ver >= APP_SEED:          # програма: рідний програвач грає оригінал + «Разом»
        btns = "".join(f'<button type="button" class="k-tvplay k-seedplay" data-h="{esc(h)}" data-i="{v["i"]}">'
                       f'{kinonew.bico("play")}{esc(seed_ep(v["name"]) or "Дивитись — разом")}</button>' for v in vids[:60])
        one = " k-seed1" if len(vids) == 1 else ""      # один файл — у новому вигляді вистачає кнопки в банері
        player = (f'<section class="card k-sw{one}"><div class="k-seedplays">{btns}</div>'
                  '<p class="muted small">Грає оригінал одразу. Хто відкриє цю ж роздачу (ТВ, телефон, комп) — '
                  'дивиться разом: пауза й перемотка спільні.</p></section>')
    elif ver is not None:
        player = ('<section class="card k-sw"><p class="k-note">📺 Онови програму — нова версія грає роздачі одразу і разом. '
                  '<a href="/kino/app">Оновити</a></p></section>')
    elif vids:                                           # браузер: плеєр «Разом» прямо тут, як у кінозалі
        eps = [{"i": v["i"], "l": seed_ep(v["name"]) or os.path.basename(v["name"])[:60]} for v in vids[:200]]
        player = (f'<section class="card k-sw" id="ksw" data-h="{esc(h)}" data-eps="{esc(json.dumps(eps, ensure_ascii=False))}">'
                  '<div class="k-swbox"><video id="kswv" playsinline preload="none"></video>'
                  f'<button type="button" class="k-swgo" id="kswgo">{kinonew.bico("play")}Дивитись тут — разом</button>'
                  '<div class="k-swmsg" id="kswmsg" hidden></div><div class="k-toast" id="kswtoast" hidden></div>'
                  # кнопки — поверх низу відео (як у звичайних плеєрах): під час перегляду ховаються через 3 с
                  '<div class="k-ctl k-swctl" id="kswctl" hidden>'
                  '<button type="button" class="k-btn" id="kswplay" data-v="play" aria-label="Пауза або далі">'
                  f'{kinonew.bico("play", "i-play")}{kinonew.bico("pause", "i-pause")}</button>'
                  '<span class="k-swt" id="kswtime">0:00</span>'
                  '<input type="range" id="kswbar" min="0" max="1000" value="0" aria-label="Перемотка" class="k-swbar">'
                  '<span class="k-swt" id="kswdur">0:00</span>'
                  + (f'<label class="k-sel">{kinonew.bico("series")}<select id="kswep" aria-label="Серія"></select></label>' if len(eps) > 1 else "")
                  + f'<label class="k-sel">{kinonew.bico("mic")}<select id="kswaud" aria-label="Озвучка"></select></label>'
                  '<span class="k-swvol"><button type="button" class="k-btn" id="kswmute" data-v="hi" aria-label="Вимкнути звук" '
                  f'aria-pressed="false">{kinonew.bico("sound", "i-hi")}{kinonew.bico("sound_lo", "i-lo")}'
                  f'{kinonew.bico("sound_off", "i-off")}</button><input type="range" id="kswvol" min="0" max="100" value="100" '
                  'aria-label="Гучність" class="k-swvolr"></span>'
                  f'<button type="button" class="k-btn" id="kswfull" aria-label="На весь екран">{kinonew.bico("full", "")}</button></div></div>'
                  '<p class="small" id="kswpeers"></p><p class="muted small" id="kswq"></p>'
                  '<p class="muted small k-beta">Перегляд роздачі в браузері — бета: якщо щось не так, забери в кінозал '
                  'кнопкою «Забрати назавжди».</p>'
                  '<details class="k-beta-more small"><summary>Докладніше</summary><p class="muted">Перемотка тут довша, звук може '
                  'трохи відставати, а деякі файли не підуть зовсім. У кінозалі все перевірено й готово заздалегідь.</p></details></section>')
    else:
        player = ""
    yt = (tm or {}).get("trailer") or ((x.get("meta") or {}).get("toloka") or {}).get("trailer")
    extra = kinotmdb.trailer({"trailer": yt} if yt else None)
    if kinonew.on_tv():
        extra += kinotmdb.cast(tm)                       # «Схожі» картками додає kinonew: тут з них лишився б мертвий текст
    elif tm:                                             # сайт: ті самі «Актори» й «Схожі», що на сторінці фільму
        series = it["kind"] == "series"
        have = {(r["kind"], r["tmdb_id"]): r["id"] for r in core.db.q(
            "SELECT id, tmdb_id, COALESCE(kind,'movie') AS kind FROM kino_items WHERE state='ready' AND tmdb_id IS NOT NULL")}
        extra += (kinonew.cast_section(tm.get("cast") or [], series, tm.get("id") or it["tmdb_id"])
                  + kinonew.similar_section(tm.get("similar") or [], have, series))
    if not extra and has_text:
        extra = ('<section class="card"><p class="muted">Трейлера й акторів з фото тут нема: цього релізу немає на TMDB, '
                 'тож опис узято зі сторінки роздачі на Толоці.</p></section>')
    if not extra:
        extra = '<section class="card"><p class="muted">Про цей реліз TMDB нічого не знає — глянь опис на Толоці.</p></section>'
    qual = await seed_quality(x)
    collection, collection_pending = (await kinotmdb.collection(int(it["tmdb_id"]))
                                      if it["kind"] == "movie" and it["tmdb_id"] else ([], False))
    body = kinonew.seed_page(request, x, it, lst, name=name, tm=tm, sub=sub, until=until, good=good, gone=gone,
                             pct=pct, player=player, qual=qual, extra=extra, voices=voices, warn4k=warn4k, up=up,
                             vids=vids, color=color, tok=tok, vlc=seed_vlc_url(user["id"], h) if pct >= 100 else "",
                             can_drop=not kino_limited(user["id"]), collection=collection,
                             collection_pending=collection_pending)
    return kpage(name, body, user)


@app.get("/kino/api/seed-collection/{h}")
async def seed_collection_api(request: Request, h: str):
    user, deny = await kgate(request)
    if deny or not re.fullmatch(r"[0-9a-f]{40}", h):
        return JSONResponse({"pending": False}, status_code=403)
    try:
        lst = await asyncio.wait_for(kino_engine.seed_list(core.db), 15)
    except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError, ValueError):
        return JSONResponse({"pending": False}, status_code=503)
    x = next((row for row in lst if row["hash"] == h), None)
    if not x:
        return JSONResponse({"pending": False}, status_code=404)
    it, _ = seed_item(x)
    tid = it.get("tmdb_id")
    if it["kind"] != "movie" or not tid:
        return JSONResponse({"pending": False})
    parts, pending = await kinotmdb.collection(int(tid))
    return JSONResponse({"html": kinonew.seed_collection(parts, lst),
                         "pending": pending},
                        headers={"Cache-Control": "no-store"})


@app.get("/kino/api/franchise/{tid:int}")
async def franchise_api(request: Request, tid: int):
    """Довантаження блоку «Частини», коли TMDB відповів не одразу (сторінка фільму й сторінка з TMDB)."""
    user, deny = await kgate(request)
    if deny or tid <= 0:
        return JSONResponse({"pending": False}, status_code=403 if deny else 400)
    parts, pending = await kinotmdb.collection(tid, with_self=True)
    return JSONResponse({"html": kinonew.franchise_block(parts, tid, _seed_cache.get("list")), "pending": pending},
                        headers={"Cache-Control": "no-store"})


async def seed_quality(x: dict) -> str:
    """Якість роздачі: ffprobe найбільшого відео, коли воно вже скачане; до того — з назви релізу."""
    pr = {}
    key = f"seedprobe:{x['hash']}"
    if core.db.meta(key) is not None or x["progress"] >= 1:
        rel = None
        if core.db.meta(key) is None:
            try:
                files = await asyncio.wait_for(kino_engine.qbit().files(x["hash"]), 4)
                vids = [v for v in files if kino.is_video(v["name"]) and (v.get("progress") or 0) >= 1]
                if vids and x.get("save_path"):
                    big = max(vids, key=lambda v: v["size"])
                    rel = os.path.relpath(os.path.join(x["save_path"], big["name"]).replace("\\", "/"),
                                          "/srv/kino/downloads").replace("\\", "/")
            except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError):
                rel = None
        pr = await probe_cached(key, rel, False)
    ok_ukr = any(a.get("lang") in ("ukr", "uk") and a.get("codec") in ("aac", "mp3") for a in pr.get("audio") or [])
    for a in pr.get("audio") or []:
        a["conv"] = ("skip" if ok_ukr else True) if a.get("codec") not in ("aac", "mp3") else False
    note = "" if pr else "Поки качається — це лише з назви релізу; коли скачається, тут будуть точні дані з файлу."
    return quality_card(pr, x["name"], x["size"], 0, note, approx=not pr)


# ─── Роздача — одразу у VLC: оригінальний файл як є (MKV, 4K, HEVC, DTS), без підготовки кінозалу ──────

SEED_ROOT = os.path.realpath(os.getenv("KINO_DOWNLOADS", "/srv/kino/downloads"))
_seed_files: dict = {}


async def seed_videos(h: str) -> list[dict]:
    """Скачані повністю відео роздачі: [{i, name, path, size}] (кеш 5 хв — VLC робить багато запитів шматками)."""
    hit = _seed_files.get(h)
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    t = next((x for x in await kino_engine.qbit().all() if x.get("hash") == h
              and kino_engine.SEED_TAG in (x.get("tags") or "").split(", ")), None)
    out = []
    if t:
        files = await kino_engine.qbit().files(h)
        for i, f in enumerate(files):
            if not kino.is_video(f["name"]) or (f.get("progress") or 0) < 1:
                continue
            path = os.path.realpath(os.path.join(t.get("save_path") or "", f["name"]))
            if not os.path.isfile(path):
                # деякі роздачі лягли на диск з «.» замість кожної не-латинської літери ([РГ] → [..])
                alt = os.path.realpath(os.path.join(t.get("save_path") or "",
                                                    "".join("." if ord(c) > 127 else c for c in f["name"])))
                path = alt if os.path.isfile(alt) else path
            if path.startswith(SEED_ROOT + os.sep) and os.path.isfile(path):
                out.append({"i": f.get("index", i), "name": f["name"], "path": path, "size": f["size"]})
        out.sort(key=lambda v: (kino.episode_of(v["name"]), v["name"]))
    _seed_files[h] = (time.monotonic(), out)
    return out


def seed_vlc_url(uid: int, h: str) -> str:
    return f"{W.WEB_URL}/kino/sv/{media_token(uid, 's' + h)}/{h}/list.m3u"


@app.get("/kino/sv/{tok}/{h}/list.m3u")
async def kino_seed_m3u(tok: str, h: str):
    uid = media_uid(tok, "s" + h) if re.fullmatch(r"[0-9a-f]{40}", h) else None
    if uid is None:
        return Response("Forbidden", status_code=403)
    await W.dirs.refresh(W.guild_id())
    if not kino_ok(uid):
        return Response("Forbidden", status_code=403)
    vids = await seed_videos(h)
    if not vids:
        return Response("Not found", status_code=404)
    lines = ["#EXTM3U"]
    for v in vids:
        s_, e_ = kino.episode_of(v["name"])
        title = (f"S{s_ or 1:02d}E{e_:02d} · " if e_ else "") + os.path.basename(v["name"])
        lines += [f"#EXTINF:-1,{title}", f"{W.WEB_URL}/kino/sv/{tok}/{h}/{v['i']}/{quote(os.path.basename(v['name']))}"]
    return Response(chr(10).join(lines) + chr(10), media_type="audio/x-mpegurl",
                    headers={"Content-Disposition": 'attachment; filename="rozdacha.m3u"', "Cache-Control": "no-store"})


@app.api_route("/kino/sv/{tok}/{h}/{i:int}/{name}", methods=["GET", "HEAD"])
async def kino_seed_file(request: Request, tok: str, h: str, i: int, name: str):
    uid = media_uid(tok, "s" + h) if re.fullmatch(r"[0-9a-f]{40}", h) else None
    if uid is None:
        return Response("Forbidden", status_code=403)
    await W.dirs.refresh(W.guild_id())
    if not kino_ok(uid):
        return Response("Forbidden", status_code=403)
    v = next((x for x in await seed_videos(h) if x["i"] == i), None)
    if not v:
        return Response("Not found", status_code=404)
    watching_ping()                                   # дивляться — роздачі пригальмовуємо, як і в кінозалі
    ext = os.path.splitext(v["path"])[1].lower()
    mt = {".mkv": "video/x-matroska", ".mp4": "video/mp4", ".avi": "video/x-msvideo", ".ts": "video/mp2t"}.get(ext, "video/octet-stream")
    kino_netlog.mark(request.scope, uid, "s", h, i,
                     lambda: (W.dirs.name(uid), os.path.basename(v["name"]), h))
    return FileResponse(v["path"], media_type=mt, headers={"Cache-Control": "private, max-age=3600"})


_sw_last: dict = {}


async def seed_watch_note(h: str, i: int, uid: int, room) -> None:
    """Роздача: запам'ятати, хто дивився і де зупинився (сервер сам, з кімнати «Разом» — і браузер, і програма).
    meta seedwatch:{hash} = {uid: {n, pos, max, dur, ts}} — останнє, що людина дивилась у цій роздачі."""
    now = time.monotonic()
    if now - _sw_last.get((uid, h), 0) < 15 or not room.playing and room.now_pos() < 5:
        return
    _sw_last[(uid, h)] = now
    v = next((x for x in await seed_videos(h) if x["i"] == i), None)
    if not v:
        return
    import seedweb                                    # noqa: PLC0415 — модуль імпортує kinoweb
    dur = (await seedweb.probe(v["path"])).get("dur") or 0
    key = f"seedwatch:{h}"
    try:
        d = json.loads(core.db.meta(key) or "{}")
    except ValueError:
        d = {}
    pos = round(min(room.now_pos(), dur or room.now_pos()), 1)
    old = d.get(str(uid)) or {}
    top = max(pos, old.get("max", 0) if old.get("n") == i else 0)
    d[str(uid)] = {"n": i, "pos": pos, "max": round(top, 1), "dur": round(dur, 1), "ts": int(time.time())}
    if old.get("long") or top >= 300:        # «дивився» для рейтингу роздач — не губиться з переходом на іншу серію
        d[str(uid)]["long"] = 1
    core.db.set_meta(key, json.dumps(d))


def seed_seen(h: str, i: int) -> None:
    """Роздачу дивляться: програма тягне файл одним довгим запитом, тож без цього рядка release.sh (він шукає
    «/ws/» за 3 хв) перезапустив би сайт посеред фільму. Логер uvicorn — бо INFO від voicemon у журнал сайту не йде."""
    logging.getLogger("uvicorn.error").info("kino /ws/s/%s/%s: дивляться", h[:8], i)


def seed_watch(h: str) -> dict:
    try:
        return {int(k): v for k, v in json.loads(core.db.meta(f"seedwatch:{h}") or "{}").items()}
    except ValueError:
        return {}


def is_done(pos, dur) -> bool:
    """Серію додивлено: ≥ 93 % або лишилися лише титри (до 4 хв, але не більше 15 % тривалості)."""
    pos, dur = pos or 0, dur or 0
    return dur > 0 and (pos >= dur * 0.93 or dur - pos <= min(240, dur * 0.15))


def done_sql(a: str = "w") -> str:
    """Те саме правило для SQL (a — псевдонім таблиці kino_watch)."""
    return f"({a}.dur>0 AND ({a}.pos>={a}.dur*0.93 OR {a}.dur-{a}.pos<=MIN(240, {a}.dur*0.15)))"


def seed_resume(h: str, uid: int, i: int) -> float:
    """Звідки продовжити: де зупинився, якщо не додивився (до 93%)."""
    w = seed_watch(h).get(uid)
    if not w or w.get("n") != i or not w.get("dur") or is_done(w["pos"], w["dur"]) or w["pos"] < 30:
        return 0.0
    return float(w["pos"])


def seed_ep(name: str) -> str:
    s_, e_ = kino.episode_of(name)
    return f"S{s_ or 1:02d}E{e_:02d}" if e_ else ""


# Роздачі в програмі (1.7+): оригінал файлу напряму в рідний програвач + кімната «Разом» /kino/ws/s/{h}/{i}
APP_SEED = 8


@app.get("/kino/api/seedplay/{h}")
async def kino_api_seedplay(request: Request, h: str, i: int | None = None):
    uid = request.session.get("uid")
    if not uid:
        return JSONResponse({"error": "login"}, status_code=401)
    await W.dirs.refresh(W.guild_id())
    if not kino_ok(uid) or not re.fullmatch(r"[0-9a-f]{40}", h):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    vids = await seed_videos(h)
    if not vids:
        return JSONResponse({"error": "not ready"}, status_code=404)
    k = next((j for j, v in enumerate(vids) if v["i"] == i), 0)
    v = vids[k]
    try:
        x = next((r for r in await kino_engine.seed_list(core.db) if r["hash"] == h), None)
    except (kino.KinoError, httpx.HTTPError, ValueError):
        x = None
    title = seed_item(x)[1] if x else os.path.basename(v["name"])
    tok = media_token(uid, "s" + h)
    nx = vids[k + 1] if k + 1 < len(vids) else None
    return JSONResponse({
        "seed": h, "n": v["i"], "me": str(uid), "title": title, "episode": seed_ep(v["name"]),
        "src": f"{W.WEB_URL}/kino/sv/{tok}/{h}/{v['i']}/{quote(os.path.basename(v['name']))}",
        "raw": True, "lan": LAN_URL, "lan_home": lan_home(request, uid), "resume": round(seed_resume(h, uid, v["i"]), 1), "dur": 0, "next": nx["i"] if nx else None, "intro": None, "outro": None, "subs": [],
    }, headers={"Cache-Control": "no-store"})


@app.post("/kino/seed/{h}/drop")
async def kino_seed_drop(request: Request, h: str):
    """Прибрати з роздачі вручну. Якщо воно вже в кінозалі — там лишається."""
    user, deny = await kgate(request)
    if deny:
        return deny
    form = await post_form(request)
    if form is None or not re.fullmatch(r"[0-9a-f]{40}", h):
        return RedirectResponse("/kino", status_code=303)
    if kino_limited(user["id"]):
        flash(request, NO_DELETE)
        return RedirectResponse(f"/kino/seed/{h}", status_code=303)
    try:
        kept = await kino_engine.drop_seed(core.db, h)
    except (kino.KinoError, httpx.HTTPError) as e:
        flash(request, f"❌ {e}")
        return RedirectResponse("/kino", status_code=303)
    _seed_cache["ts"] = 0.0
    core.log.info("kino: %s dropped autoseed %s via site", user["id"], h)
    flash(request, "🌱 Прибрано з роздачі" + (" — у кінозалі фільм лишився." if kept else "."))
    return RedirectResponse("/kino", status_code=303)


SEED_STATE_TXT = {"on": "Роздачі працюють", "auto": "Роздачі тимчасово зупинені: диск не встигав під час перегляду",
                  "hold": "Роздачі зупинені вручну"}
SEED_STATE_WHY = {"on": "Якщо диск не встигає під час перегляду — сайт сам їх зупиняє, поки хтось дивиться.",
                  "auto": "Відновляться самі, коли всі підуть.",
                  "hold": "Не відновляться самі, поки не обереш «Роздають»."}


def rat_ua(r) -> str:
    """Рейтинг/співвідношення з комою: 1,22."""
    return f"{(r or 0):.2f}".replace(".", ",")


def hold_switch(request: Request, user: dict, back: str = "") -> str:
    """Перемикач «Роздають | Пауза» (POST /kino/seeds/hold) — лише для адмінів; решта його не бачить. Спільний для «Роздаємо» і «Роздач» (back="rating" — повернутись туди)."""
    if not W.dirs.is_admin(W.guild_id(), user["id"]):
        return ""
    on = seeds_state() == "on"
    return (f'<form class="kn-seg" method="post" action="/kino/seeds/hold" aria-label="Роздачі"><input type="hidden" name="csrf" '
            f'value="{esc(csrf_token(request))}">'
            + (f'<input type="hidden" name="back" value="{esc(back)}">' if back else "") +
            f'<button type="{"button" if on else "submit"}" name="act" value="resume"{" aria-pressed=true" if on else ""}>Роздають</button>'
            f'<button type="{"submit" if on else "button"}" name="act" value="pause"{"" if on else " aria-pressed=true"}>Пауза</button></form>')


SEED_HOW = '<a class="kn-how" href="/kino/quality#seeding">Як це працює ›</a>'


def seed_why(open_: bool = False) -> str:
    """Замість довгого пояснення на сторінках — коротке посилання на розділ довідки «Роздачі» (/kino/quality#seeding)."""
    return f'<p class="kn-howp">{SEED_HOW}</p>'


def seed_why_body() -> str:
    """Повний текст «навіщо нам роздавач» — для розділу довідки «Якість і стиснення»."""
    return ('<p>Фільми й серіали в кінозал ми качаємо з <b>Толоки</b> — українського торент-трекера. Толока пускає качати '
            'лише тих, хто й сам роздає: у кожного акаунта є <b>рейтинг</b> — скільки роздав, поділене на скільки скачав. '
            'Якщо він падає надто низько, акаунт обмежують, і нового в кінозал уже не накачаєш.</p>'
            '<p>Тому на сервері постійно працює <b>роздавач</b>:</p><ul>'
            '<li><b>усе, що є в кінозалі, роздається далі.</b> Оригінал з торента лежить поруч із копією для перегляду '
            '(її кінозал робить окремо — нарізає на шматки й переводить звук, щоб грало в браузері й на телевізорі);</li>'
            f'<li><b>раз на 3 години</b> він сам бере з Толоки популярні роздачі{f" (до {kino_engine.SEED_COUNT})" if kino_engine.SEED_COUNT < 50 else ""} '
            f'(до {kino_engine.SEED_MAX_GB:g} ГБ кожна, разом не більше {kino_engine.SEED_TOTAL_GB:g} ГБ) — там, де качають багато, а роздають мало, — і роздає їх. '
            f'Через {kino_engine.SEED_DAYS} днів або коли їх перестають качати — прибирає сам. Те, що й далі добре '
            f'віддається (від {kino_engine.SEED_GOOD_GB_DAY:g} ГБ на добу), тримає довше — '
            f'{f"до {kino_engine.SEED_MAX_DAYS} днів" if kino_engine.SEED_MAX_DAYS else "скільки завгодно, поки так віддає"}, бо це найкраще для рейтингу;</li>'
            f'<li><b>місце кінозалу не забирає:</b> завжди лишає щонайменше {kino_engine.SEED_KEEP_FREE_GB} ГБ вільними.</li></ul>'
            '<p>Вам нічого робити не треба. Те, що роздавач зараз роздає, видно на сторінці «Роздаємо» — звідти '
            'можна забрати щось у кінозал. Скільки скачали й роздали — на сторінці <a href="/kino/rating">📊 Статистика роздач</a>.</p>')


@app.post("/kino/seed/{h}")
async def kino_seed_adopt(request: Request, h: str):
    user, deny = await kgate(request)
    if deny:
        return deny
    form = await post_form(request)
    if form is None or not re.fullmatch(r"[0-9a-f]{40}", h):
        return RedirectResponse("/kino", status_code=303)
    try:
        iid = await kino_engine.adopt_seed(core.db, W.guild_id(), user["id"], h)
    except (kino.KinoError, httpx.HTTPError) as e:
        flash(request, f"❌ {e}")
        return RedirectResponse("/kino", status_code=303)
    _seed_cache["ts"] = 0.0
    spawn(kino_engine.finish(core.db, iid))
    return RedirectResponse(f"/kino/manage/{iid}", status_code=303)


def tailnet_note() -> str:
    return ('<div class="k-note">⚠️ Ти зайшов(-ла) не через Tailscale — відео йтиме через повільний публічний канал. '
            f'Увімкни Tailscale на цьому пристрої й онови сторінку. Нема доступу до Tailscale — пиши <b>{esc(W.dirs.name(W.dirs.owner))}</b> у Discord.</div>')


DOCK = [("/kino", "🎬", "Каталог"), ("/kino/recs", "💡", "Порадь"), ("/kino/later", "🕓", "Мій список"),
        ("/kino/wish", "🎰", "Рулетка"), ("/kino/history", "📜", "Історія"), ("/kino/manage", "➕", "Додати")]




def kpage(title: str, body: str, user: dict | None, status: int = 200, player: bool = False,
          refresh: int = 0) -> HTMLResponse:
    """Сторінка кінозалу в новому каркасі (меню; без входу — лише вміст) + стилі й скрипти кінозалу."""
    uid = VIEWER.get() if user else 0
    new = kinonew.is_new(uid)
    plain = not user                                 # без входу (сторінки входу): без меню, лише вміст (на ТВ — і клавіатура)
    if plain:
        body = kinonew.shell_plain(body)
    elif new:                                        # меню зліва (рейка) замість нижнього
        body = kinonew.shell(body, uid)
    resp = W.page(title, body, user, active="/kino", status=status)
    extra = f'<link rel="stylesheet" href="{W.asset("kino.css")}">'
    if refresh:
        extra += f'<meta http-equiv="refresh" content="{int(refresh)}">'
    if player:
        extra += f'<script src="{W.asset("hls.min.js")}" defer></script>'
    if not plain:                                    # банер «стара програма» (kino.js); без входу нема куди вести «Оновити»
        extra += f'<meta name="kn-app-latest" content="{APP_LATEST}">'
    if not plain:                                    # вимір швидкості: сторінка /kino/speed і «перевірити всім» у кімнаті
        extra += f'<script src="{W.asset("kinospeed.js")}" defer></script>'
    extra += f'<script src="{W.asset("kino.js")}" defer></script>'
    doc = resp.body.decode().replace("</head>", extra + "\n</head>", 1)
    if uid or plain:
        doc = kinonew.wrap(doc, True if plain else new, uid)
    return HTMLResponse(doc, status_code=status, headers={"Cache-Control": "no-store"})


# ─── Сторінка фільму з плеєром ──────────────────────────────────────────────

def fmt_hours(sec: float) -> str:
    m = int(sec // 60)
    h, m = divmod(m, 60)
    return f"{h} год {m:02d} хв" if h else f"{m} хв"


@app.get("/kino/history", response_class=HTMLResponse)
async def kino_history(request: Request):
    """Що й скільки переглянули: години на кожного і хронологія по днях."""
    user, deny = await kgate(request)
    if deny:
        return deny
    return await kinonew.history(request, user)


MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня",
          "листопада", "грудня"]


@app.get("/kino/{iid:int}", response_class=HTMLResponse)
async def kino_film(request: Request, iid: int, n: int | None = None):
    user, deny = await kgate(request)
    if deny:
        return deny
    uid = user["id"]
    it = item(iid)
    if kinonew.on_tv() and (not it or it["state"] == "removed" or it["state"] != "ready"):
        return kinonew.film_state_tv(it, user)
    if not it or it["state"] == "removed":
        return kpage("Не знайдено", '<div class="card center-card"><span class="big" aria-hidden="true">🕳️</span>'
                     '<h1>Такого фільму вже немає</h1><p><a class="btn" href="/kino">До кінозалу</a></p></div>',
                     user, status=404)
    name = it["title"] + (f" ({it['year']})" if it["year"] else "")
    if it["state"] != "ready":
        pct = int(100 * (it["pct"] or 0))
        if it["state"] == "choosing":              # серії ще не вибрані — качати нічого, тож «готується» тут бреше
            body = (f'<div class="card center-card"><span class="big" aria-hidden="true">📺</span><h1>{esc(name)}</h1>'
                    f'<p>Серії ще не вибрані — поки нічого не качається.</p>'
                    f'<p><a class="btn" href="/kino/manage/{iid}">Вибрати серії</a> <a href="/kino">До кінозалу</a></p></div>')
        elif it["state"] == "error":
            body = (f'<div class="card center-card"><span class="big" aria-hidden="true">❌</span><h1>{esc(name)}</h1>'
                    f'<p>Не вийшло: {esc(it["error"] or "невідома помилка")}</p><p><a class="btn" href="/kino">До кінозалу</a></p></div>')
        else:
            body = (f'<div class="card center-card"><span class="big" aria-hidden="true">⏳</span><h1>{esc(name)}</h1>'
                    f'<p>Ще готується — {pct}%. Бот напише в Discord, коли можна дивитись.</p>'
                    f'<span class="bar"><i class="w{pct}"></i></span><p><a class="btn" href="/kino">До кінозалу</a></p></div>')
        return kpage(name, body, user)

    # Повільний шлях і 4K, а є легша версія → ведемо на неї. Свідомий вибір (?exact=1 з перемикача «Версія фільму») і
    # повернення з цієї ж сторінки («Подивитись пізніше», «‹ Назад») лишаємо: тоді 4K з приміткою нижче.
    light = lighter_version(it) if slow_path(request) else None
    if light and "exact" not in request.query_params:
        came = urlsplit(request.headers.get("referer", "")).path
        if came != f"/kino/{iid}" and not came.startswith(f"/kino/{iid}/"):
            query = f"?{request.url.query}" if request.url.query else ""
            return RedirectResponse(f"/kino/{light['id']}{query}", status_code=302, headers={"Cache-Control": "no-store"})

    it = await sync_intro(it)
    files = meta_of(it).get("files", [])
    if not files:
        return kpage(name, W.empty("Файли фільму не знайдено. Спробуй додати його ще раз.", "🛠️"), user)
    _, f, resume = pick_episode(uid, iid, files, n)
    intro = f.get("intro") or []
    intro_attr = f' data-intro="{intro[0]:.1f},{intro[1]:.1f}"' if len(intro) == 2 else ""
    if f.get("outro"):
        intro_attr += f' data-outro="{float(f["outro"]):.1f}"'

    n = f["n"]
    base = media_base(uid, iid, n)
    absolute = W.WEB_URL + base + "master.m3u8"
    # «Forced»/«Написи» (переклад лише іншомовних реплік і написів) — першими: це корисний частковий переклад.
    subs_ordered = sorted(f.get("subs", []), key=lambda s: 0 if RE_SUB_FORCED.search(s.get("label") or "") else 1)
    tracks = "".join(f'<track kind="subtitles" src="{esc(base + s["file"])}" srclang="{esc(lang2(s["lang"]))}" '
                     f'label="{esc(s["label"])}">' for s in subs_ordered)
    audio_opts = "".join(f'<option value="{a["i"]}">{esc(a["label"])}</option>' for a in audio_tracks(it, f))
    sub_opts = '<option value="-1">Без субтитрів</option>' + "".join(
        f'<option value="{i}">{esc(s["label"])}</option>' for i, s in enumerate(subs_ordered))
    sk = ", ".join(f'{x["label"]} ({(x.get("codec") or "?").upper()})' for x in f.get("skipped_audio") or [])
    skipped_note = (f'<p class="muted small k-skip">🔇 Не додано: {esc(sk)} — щоб браузер це грав, звук треба '
                    'перестиснути, а українська доріжка й так у порядку.</p>') if sk else ""
    if kino_engine.allow_4k(core.db, iid) and not light:      # light: замість цієї — одна примітка вгорі сторінки
        skipped_note = ('<p class="k-note k-4k">⚠️ Це 4K: у браузері й на слабкому телевізорі може гальмувати або не '
                        'піти зовсім. Якщо відео гальмує — натисни «VLC» вище.</p>') + skipped_note
    nx = next_episode(it, n)
    next_n = f"{nx[1]}" if nx and nx[0] == iid else ""
    next_href = f"/kino/{nx[0]}?n={nx[1]}" if nx else ""

    ic = kinonew.bico
    follow = (f'<button type="button" class="k-room k-follow" id="kfollow" hidden aria-pressed="true" '
              f'title="Автоматично переходити за іншими учасниками на вибрану ними серію">{ic("swap")}'
              '<span>Переходити разом</span><i class="k-tgl" aria-hidden="true"></i></button>') if it["kind"] == "series" else ""

    player = f"""<div class="k-player" id="kp" data-src="{esc(base)}master.m3u8" data-iid="{iid}" data-n="{n}"
 data-title="{esc(it['title'])}" data-label="{esc(ep_label(f, n)) if it['kind'] == 'series' else ''}"
 data-resume="{int(resume)}" data-dur="{int(f.get('duration') or 0)}" data-hevc="{1 if f.get('vcodec') == 'hevc' else 0}"
 data-next="{next_n}" data-next-href="{esc(next_href)}" data-series="{1 if it['kind'] == 'series' else 0}" data-me="{uid}"{intro_attr}>
<video id="kv" controls playsinline preload="metadata">{tracks}</video>
<div class="k-over" id="kover" hidden><div><p id="kovertext"></p><button type="button" id="kgo">{ic("play")}Приєднатись</button></div></div>
<div class="k-toast" id="ktoast" hidden></div>
<button type="button" class="k-skipintro" id="kskip" hidden>{ic("skip")}Пропустити заставку</button>
{f'<a class="k-skipintro k-nextep" id="knext" href="{esc(next_href)}" hidden>Наступна серія ➜</a>' if next_href else ""}
<div class="k-flies" id="kflies" aria-hidden="true"></div>
</div>
<div class="k-ctl">
 {kinonew.mode_switch("kroom")}{follow}
 <span class="k-peers" id="kpeers"></span>
 <span class="k-sp"></span>
 <label class="k-sel" title="Швидкість перегляду. У кімнаті спільна: змінюєш для всіх.">{ic("speed")}<select id="kspeed" aria-label="Швидкість перегляду"><option value="0.5">×0,5</option><option value="0.75">×0,75</option><option value="1" selected>×1</option><option value="1.25">×1,25</option><option value="1.5">×1,5</option><option value="1.75">×1,75</option><option value="2">×2</option></select></label>
 <label class="k-sel">{ic("sound")}<select id="kaudio" aria-label="Озвучка">{audio_opts}</select></label>
 <label class="k-sel">{ic("subs")}<select id="ksubs" aria-label="Субтитри">{sub_opts}</select></label>
 <button type="button" class="k-btn" id="kpip" hidden title="Віконце поверх інших програм">{ic("pip")}Поверх</button>
 <a class="k-btn" href="/kino/vlc/{iid}/{n}.m3u" download="{esc(safe_name(name))}.m3u" title="Відкрити у VLC на комп'ютері">VLC</a>
</div>
<details class="k-hist" id="khist" hidden><summary></summary><ol></ol>
 <p class="muted small">Лише цей перегляд: коли всі вийдуть, історія зітреться.</p></details>
{skipped_note}<div class="k-hevc" id="khevc" hidden>
 <b>Цей браузер не відтворює H.265.</b> Відкрий у VLC: на комп'ютері — кнопка «VLC» вище;
 на телефоні — <a href="vlc://{esc(absolute)}">відкрити у VLC</a>
 або скопіюй посилання: <input class="k-url" readonly value="{esc(absolute)}" aria-label="Посилання для VLC">
 <span class="muted small">Посилання діє 12 годин. Синхронна пауза у VLC не працює.</span>
</div>"""

    eps = ""
    every = all_episodes(it)
    tm = await kinotmdb.info(it)
    tm_eps: dict[tuple, dict] = {}
    ep_html = ""
    if it["kind"] == "series" and tm:
        seasons = sorted({e["key"][0] or 1 for e in every} | {kino.episode_of(f.get("src", ""))[0] or 1})
        got = await asyncio.gather(*(kinotmdb.season(it, x) for x in seasons[:12]))
        for x, eps_s in zip(seasons, got):
            for k, v in eps_s.items():
                tm_eps[(x, int(k))] = v
    if tm_eps and it["tmdb_id"] in NO_STILLS_TMDB:       # серіали, де кадри серій — спойлери: без картинок (назви лишаються)
        tm_eps = {k: {**v, "still": None} for k, v in tm_eps.items()}
    seen_all = {(r["item_id"], r["n"]): r for r in core.db.q(
        "SELECT * FROM kino_watch WHERE uid=? AND item_id IN (%s)" % ",".join("?" * len({e["iid"] for e in every} or {iid})),
        (uid, *({e["iid"] for e in every} or {iid})))}

    def done(i, k):
        w = seen_all.get((i, k))
        return bool(w and is_done(w["pos"], w["dur"]))

    if tm_eps:                    # чого нема українською — автопереклад: назви з кешу (решта у фоні), поточна серія зараз
        names = [v.get("name") or "" for v in tm_eps.values()]
        kinotmdb.tr_later(names)
        uk = kinotmdb.tr_cached(names)
        tm_eps = {k: ({**v, "name": uk[v["name"]]} if v.get("name") in uk else v) for k, v in tm_eps.items()}
    if it["kind"] == "series":
        cs, ce = kino.episode_of(f.get("src", ""))
        cur = tm_eps.get((cs or 1, ce or 0))
        auto = False
        if cur and (kinotmdb.needs_tr(cur.get("overview")) or kinotmdb.needs_tr(cur.get("name"))):
            got = await kinotmdb.tr_now([cur.get("name") or "", cur.get("overview") or ""])
            auto = cur.get("overview") in got
            cur = {**cur, "name": got.get(cur.get("name"), cur.get("name")),
                   "overview": got.get(cur.get("overview"), cur.get("overview"))}
        elif cur and cur.get("overview"):
            auto = bool(kinotmdb.tr_cached([cur["overview"]]))
        ep_html = kinotmdb.episode_block(cur, ep_label(f, n), done(iid, n), auto)
    air = kinotmdb.upcoming(tm) if it["kind"] == "series" else None
    if air and any((e["key"][0] or 1, e["key"][1]) == (air["s"], air["e"]) for e in every):
        air = None                                    # вже є в кінозалі — «ще не вийшла» було б неправдою
    if len(every) > 1 or it["kind"] == "series":
        eps = seasons_html(every, tm_eps, iid, n, done, csrf_token(request), air)

    who_rows = []
    for w in watchers(iid, n if it["kind"] == "series" else None):
        pct = watched_pct(w)
        when = W.when(w["ts"])
        who_rows.append(f'<li>{W.who(w["uid"], link=False)}<span class="muted small">{pct}% · {when}</span></li>')
    who = (f'<ul class="k-who">{"".join(who_rows)}</ul>' if who_rows else '<p class="muted small">Ще ніхто — будь першим.</p>')
    sub = []
    if it["kind"] == "series":
        sub.append(esc(ep_label(f, n)))
    sub.append(quality(f) + (" · H.265" if f.get("vcodec") == "hevc" else "") + (" · HDR" if f.get("hdr") else ""))
    if f.get("duration"):
        sub.append(fmt_time(f["duration"]))
    color = await kinotmdb.tint(it["poster"] or (tm or {}).get("backdrop"))
    rtm = None
    if tm:
        if it["kind"] == "series":
            cs_, ce_ = kino.episode_of(f.get("src", ""))
            rtm = (tm_eps.get((cs_ or 1, ce_ or 0)) or {}).get("rating") or None
        else:
            rtm = tm.get("rating") or None
    rate = kinofun.rate_section(it, n, uid, rtm)
    card0 = ""
    # наступна серія — першою праворуч від плеєра: на телевізорі з відео ▶ на пульті одразу сюди
    if nx:
        ne = next((e for e in every if e["iid"] == nx[0] and e["n"] == nx[1]), None)
        nlabel = ep_label(ne["f"], ne["n"]) if ne else ""
        nname = (tm_eps.get(((ne["key"][0] or 1), ne["key"][1])) or {}).get("name") if ne else None
        card = (f'<a class="card k-nextcard" href="{esc(next_href)}" data-iid="{nx[0]}" data-n="{nx[1]}"@ID@>'
                f'<span class="k-nc-t">{kinonew.bico("skip")}Наступна серія</span>'
                f'<span class="k-nc-s">{esc(nlabel)}{" · " + esc(nname) if nname else ""}</span></a>')
        card0 = card.replace("@ID@", ' id="knextcard"')
        ndur = fmt_time(ne["f"]["duration"]) if ne and ne["f"].get("duration") else ""
        player = player.replace(' id="knext" ', f' id="knext" data-label="{esc(nlabel)}" data-name="{esc(nname or "")}"'
                                f' data-dur="{esc(ndur)}" ', 1)
        # на телефоні бокова колонка опиняється в самому низу — копія одразу під плеєром
        player += '<div class="k-nextm">' + card.replace("@ID@", "") + '</div>'
    note = "" if fast_path(request) else tailnet_note()
    if light:
        note += (f'<div class="k-note">⚠️ А це ще й 4K — найпевніше, гальмуватиме. '
                 f'<a href="/kino/{light["id"]}">Дивитись&nbsp;у&nbsp;{version_quality(light)}</a></div>')
    extra = kinotmdb.trailer(tm) + kinotmdb.cast(tm)
    qual = await item_quality(it, f, n)
    hold = (it["hash"] and core.db.meta(f"seedhold:{it['hash']}") == "1")
    fran = ""
    if it["kind"] == "movie" and it["tmdb_id"]:           # «Частини»: колекція TMDB (кеш 12 год); повільний TMDB — довантажимо з JS
        parts, fran_pending = await kinotmdb.collection(int(it["tmdb_id"]), with_self=True)
        fran = kinonew.franchise_block(parts, int(it["tmdb_id"]), _seed_cache.get("list"))
        if fran_pending:
            fran = f'<div data-franchise="{int(it["tmdb_id"])}">{fran}</div>'
    body = kinonew.film_page(request, it, name=name, tm=tm, f=f, n=n, sub=sub, player=player, ep_html=ep_html, air=air,
                             eps=eps, qual=qual, who=who, rate=rate, next_card=card0, resume=resume,
                             color=color, extra=extra, hold=bool(hold), note=note, next_href=next_href, every=every,
                             franchise=fran)
    return kpage(name, body, user, player=True)


# TMDB-id серіалів, у яких кадри серій розкривають сюжет: показуємо серії без картинок (Менталіст)
NO_STILLS_TMDB = {5920}


def seasons_html(every: list, tm_eps: dict, iid: int, n: int, done, tok: str, soon: dict | None = None) -> str:
    """Серії групами по сезонах (розгорнутий — той, що зараз дивишся), у кожної — номер і назва; сезон можна видалити."""
    by_s: dict[int, list] = {}
    for e in every:
        by_s.setdefault(e["key"][0] or 1, []).append(e)
    cur_s = next((e["key"][0] or 1 for e in every if e["iid"] == iid and e["n"] == n), None)
    groups, tvl = [], []
    for s, eps_s in sorted(by_s.items()):
        rows, seen = [], 0                            # (номер серії, картка сайту, рядок ТВ)
        for e in eps_s:
            ok = done(e["iid"], e["n"])
            seen += ok
            mark = " ✓" if ok else ""
            cur = ' aria-current="page"' if e["iid"] == iid and e["n"] == n else ""
            num = f"Серія {e['key'][1]}" if e["key"][1] else ep_label(e["f"], e["n"])
            te = tm_eps.get((s, e["key"][1])) or {}
            img = (f'<img src="{esc(te["still"])}" alt="" loading="lazy" decoding="async">' if te.get("still")
                   else '<span class="k-nostill" aria-hidden="true"></span>')
            title = f'<span>{esc(te["name"])}</span>' if te.get("name") else ""
            aired = kinotmdb.date_ua(te.get("date"))       # офіційна дата виходу з TMDB, порожньо — якщо невідома
            card = (f'<a class="k-ep2" href="/kino/{e["iid"]}?n={e["n"]}" data-iid="{e["iid"]}" data-n="{e["n"]}" data-sea="{s}"{cur}>'
                         f'{img}<b>{esc(num)}{mark}</b>{title}{f"<small>{aired}</small>" if aired else ""}</a>')
            rows.append((e["key"][1], card, f'<a class="kn-eprow{" kn-cur" if cur else ""}" href="/kino/{e["iid"]}?n={e["n"]}" data-iid="{e["iid"]}" '
                           f'data-n="{e["n"]}"><span class="kn-epn">{esc(num)}{mark}</span><span class="kn-ept">{title.replace("<span>", "").replace("</span>", "")}</span>'
                           f'{f"<span class=kn-epd>{aired}</span>" if aired else ""}</a>'))
        ghosts = _missing_eps(s, eps_s, tm_eps, soon)
        if ghosts:                                    # решта серій сезону — пунктиром, на своїх місцях за номером
            rows = sorted(rows + ghosts, key=lambda r: r[0])
        links = [r[1] for r in rows]
        tvl += [(s, r[2]) for r in rows]
        cnt = len(eps_s)
        stat = f' · ✓ {seen}' if seen else ""
        delete = "" if kino_limited(VIEWER.get()) else (f'<form method="post" action="/kino/{iid}/season/{s}/delete" class="k-del k-sdel" '
                  f'data-confirm="Видалити сезон {s} ({core.plural(cnt, "серія", "серії", "серій")}) з кінозалу? Файли зітруться.">'
                  f'<input type="hidden" name="csrf" value="{esc(tok)}">'
                  f'<button type="submit" class="k-x">{kinonew.bico("trash")}Видалити сезон {s}</button></form>')
        opened = " open" if s == cur_s or len(by_s) == 1 else ""
        groups.append(f'<details class="k-season"{opened}><summary><b>Сезон {s}</b>'
                      f'<span class="muted small">{core.plural(cnt, "серія", "серії", "серій")}{stat}</span></summary>'
                      f'<nav class="k-eps k-eps2" aria-label="Сезон {s}">{"".join(links)}</nav>{delete}</details>')
    if kinonew.on_tv():                                 # ТВ (макет 05): пілюлі сезонів (перемикаються на фокус) + список серій сезону
        shown_s = cur_s if cur_s in by_s else min(by_s)
        pills = "".join(f'<button type="button" class="kn-spill{" on" if s_ == shown_s else ""}" data-sea="{s_}">Сезон {s_}</button>'
                        for s_ in sorted(by_s)) if len(by_s) > 1 else ""
        lists = "".join(f'<div class="kn-sealist" data-sea="{s_}"{"" if s_ == shown_s else " hidden"}>'
                        + "".join(h for k_, h in tvl if k_ == s_) + '</div>' for s_ in sorted(by_s))
        if soon and soon["s"] not in by_s:            # нового сезону в кінозалі ще нема — окремим рядком під списком
            lists += _ghost(soon["e"], f"Сезон {soon['s']} · Серія {soon['e']}", "", "ще не вийшла", soon["when"])[2]
        return (f'<section class="kn-epsec"><h2>Серії · {len(every)}</h2>'
                + (f'<div class="kn-spills" role="tablist" aria-label="Сезони">{pills}</div>' if pills else "") + lists + '</section>')
    if soon and soon["s"] not in by_s:
        groups.append(f'<nav class="k-eps k-eps2" aria-label="Сезон {soon["s"]}">{_ghost(soon["e"], "Сезон " + str(soon["s"]) + " · Серія " + str(soon["e"]), "", "ще не вийшла", soon["when"])[1]}</nav>')
    return (f'<section class="card k-epcard"><h2>Серії · {len(every)}'
            f'{" · " + core.plural(len(by_s), "сезон", "сезони", "сезонів") if len(by_s) > 1 else ""}</h2>'
            f'{"".join(groups)}</section>')


_RE_MULTI_EP = re.compile(r"s\d{1,2}[ ._]?e(\d{1,3})((?:[ ._]?-?e\d{1,3}|-\d{1,3}(?![\dpi]))+)", re.I)


def _missing_eps(s: int, have: list, tm_eps: dict, soon: dict | None) -> list:
    """Серії сезону s, яких нема в кінозалі: і вже випущені, і майбутні. Лише коли наша нумерація збігається з TMDB
    (інакше, як в аніме зі скрізною нумерацією, «відсутні» були б вигадкою)."""
    ours = {e["key"][1] for e in have}
    for e in have:                                # «S01E01E02», «S01E01-E02»: в одному файлі кілька серій
        m = _RE_MULTI_EP.search(os.path.basename(e["f"].get("src") or ""))
        if m:
            first, last = int(m.group(1)), int(re.findall(r"\d+", m.group(2))[-1])
            if first < last <= first + 5:
                ours |= set(range(first, last + 1))
    theirs = {k: v for (x, k), v in tm_eps.items() if x == s and k > 0}
    out = []
    if theirs and 0 not in ours and ours <= set(theirs):
        today = dt.date.today().isoformat()
        gone = sorted(k for k, v in theirs.items() if k not in ours and "" < (v.get("date") or "") < today)
        if len(gone) > 40:                        # аніме на сотні серій: одним рядком, інакше пультом не догортати
            out.append(_ghost(gone[0], f"Серії {gone[0]}–{gone[-1]}", "", f"ще {len(gone)} нема в кінозалі", ""))
        for k, v in theirs.items():
            if k in ours or (len(gone) > 40 and k in gone):
                continue
            day = v.get("date") or ""
            name = v.get("name") or ""
            out.append(_ghost(k, f"Серія {k}", "" if kinotmdb._generic(name, k) else name,
                              "нема в кінозалі" if day and day < today else "ще не вийшла", kinotmdb.date_ua(day)))
    if soon and soon["s"] == s and soon["e"] not in ours and all(r[0] != soon["e"] for r in out):
        out.append(_ghost(soon["e"], f"Серія {soon['e']}", "", "ще не вийшла", soon["when"]))
    return out


def _ghost(num: int, label: str, name: str, status: str, when: str) -> tuple:
    """Серія без файлу: не посилання. На ТВ рядок усе ж приймає фокус, інакше пультом до нього не догортати."""
    card = (f'<div class="k-soon"><span class="k-nostill" aria-hidden="true"></span><b>{label}</b>'
            + (f'<span>{esc(name)}</span>' if name else "")
            + f'<span>{status}</span>' + (f'<small>{when}</small>' if when else "") + '</div>')
    row = (f'<div class="kn-soonrow" tabindex="0"><span class="kn-epn">{label}</span>'
           f'<span class="kn-ept">{esc(name) + " · " if name else ""}{status}</span>'
           + (f'<span class="kn-epd">{when}</span>' if when else "") + '</div>')
    return (num, card, row)


@app.post("/kino/{iid:int}/season/{s:int}/delete")
async def kino_season_delete(request: Request, iid: int, s: int):
    """Видалити всі серії сезону s (з усіх записів цієї роздачі). Порожній запис прибирається цілком."""
    user, deny = await kgate(request)
    if deny:
        return deny
    form = await post_form(request)
    it = item(iid)
    if form is None or not it or it["guild_id"] != W.guild_id() or it["kind"] != "series":
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    if kino_limited(user["id"]):
        flash(request, NO_DELETE)
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    every = all_episodes(it)
    victims: dict[int, set] = {}
    for e in every:
        if (e["key"][0] or 1) == s:
            victims.setdefault(e["iid"], set()).add(e["n"])
    gone = 0
    for x_id, ns in victims.items():
        x = item(x_id)
        meta = meta_of(x)
        left = [f for f in meta.get("files") or [] if f.get("n") not in ns]
        if not left:
            await kino_engine.remove(core.db, x_id)
            core.db.x("UPDATE kino_items SET channel_id=NULL WHERE id=? AND channel_id=-1", (x_id,))
        else:
            try:
                async with httpx.AsyncClient() as c:
                    await kino.worker("POST", "/delete_files", c, json={"id": f"k{x_id}", "ns": sorted(ns)})
            except (httpx.HTTPError, kino.KinoError) as e:
                core.log.warning("kino: season delete %s/%s failed: %s", x_id, s, e)
                flash(request, "⚠️ Не вдалося видалити — кіно-сервер не відповів. Спробуй ще раз.")
                return RedirectResponse(f"/kino/{iid}", status_code=303)
            meta["files"] = left
            core.db.x("UPDATE kino_items SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), x_id))
            # роздачу не чіпаємо: роздаємо завжди (зупинити можна на /kino/space, коли треба місце)
        gone += len(ns)
    core.log.info("kino: %s deleted season %s of item %s (%s eps) via site", user["id"], s, iid, gone)
    flash(request, f"🗑️ Видалено сезон {s}: {core.plural(gone, 'серія', 'серії', 'серій')}")
    now_it = item(iid)
    if now_it["state"] == "ready":
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    other = next((e for e in all_episodes(now_it) if e["iid"] != iid), None)
    return RedirectResponse(f"/kino/{other['iid']}?n={other['n']}" if other else "/kino", status_code=303)


RE_RU_AUDIO = re.compile(r"\bАудио\b", re.I)


def ua_track(name: str) -> str:
    """Підпис доріжки з тегів файлу буває російським («Аудио 1») — на сайті скрізь «Звук»."""
    return RE_RU_AUDIO.sub(lambda m: "Звук" if m.group(0)[0].isupper() else "звук", name or "")


def audio_tracks(it, f: dict) -> list[dict]:
    """Доріжки серії з назвами студій: якщо у файлі доріжка без назви («Українська»), беремо студію з опису роздачі
    на Толоці (voices — по порядку доріжок). Лише коли кількість доріжок збігається і жодну не викинули."""
    audio = [dict(a, label=ua_track(a.get("label"))) for a in f.get("audio") or []]
    try:
        voices = json.loads(it["voices"] or "[]") if "voices" in it.keys() else []
    except ValueError:
        voices = []
    if voices and len(voices) == len(audio) and not f.get("skipped_audio"):
        for a, v in zip(audio, voices):
            if v and " · " not in a["label"]:
                a["label"] = f'{a["label"]} · {v}'
    return audio


RE_HLS_NAME = re.compile(r'NAME="audio_(\d+)"')


def master_named(it, f: dict, text: str, folder: str = "") -> str:
    """master.m3u8 з назвами доріжок замість «audio_1» — їх показує програма на телевізорі й VLC."""
    names = {a["i"]: a["label"] for a in audio_tracks(it, f)}
    def sub(m):
        name = names.get(int(m.group(1)) - 1)
        return f'NAME="{name.replace(chr(34), chr(39))}"' if name else m.group(0)
    # CODECS прибираємо: ffmpeg інколи пише для 10-бітного H.265 рядок, якого браузер не впізнає («hvc1.2.4.L120.B01»),
    # і hls.js відмовляється навіть пробувати — відео не запускається. Без CODECS плеєр перевіряє саме відео (як «Єдина»).
    text = RE_HLS_CODECS.sub("", text)
    # ffmpeg при -c:v copy з MKV без тегу бітрейту пише BANDWIDTH лише звуку (176000 на 4K). hls.js тоді рахує буфер
    # 8*60 МБ/176 кбіт ≈ 600 с і в швидкій мережі впирається в ліміт буфера браузера (bufferFullError) — підвисання.
    real = real_bandwidth(folder, f.get("duration")) if folder else 0
    if real:
        text = RE_HLS_BW.sub(lambda m: m.group(1) + str(real) if int(m.group(2)) < real // 2 else m.group(0), text)
    return RE_HLS_NAME.sub(sub, text)


RE_SUB_FORCED = re.compile(r"forced|написи|signs|примусов", re.I)
RE_HLS_CODECS = re.compile(r',CODECS="[^"]*"')
RE_HLS_BW = re.compile(r'(#EXT-X-STREAM-INF:(?:[^\n]*?,)?BANDWIDTH=)(\d+)')
_real_bw: dict[str, tuple[float, int]] = {}


def real_bandwidth(folder: str, duration) -> int:
    """Справжній бітрейт відео з розміру шматків s0_* (+20 %, як fix_master у воркері). Кеш за mtime p0.m3u8."""
    try:
        dur = float(duration or 0)
        mt = os.path.getmtime(os.path.join(folder, "p0.m3u8"))
    except (OSError, TypeError, ValueError):
        return 0
    if dur <= 0:
        return 0
    hit = _real_bw.get(folder)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        size = sum(e.stat().st_size for e in os.scandir(folder) if e.name.startswith("s0_"))
    except OSError:
        return 0
    bw = int(size * 8 / dur * 1.2) if size else 0
    _real_bw[folder] = (mt, bw)
    return bw


def all_episodes(it) -> list[dict]:
    """Усі готові серії цього серіалу — з цього запису й докачаних з тієї ж роздачі. [{iid, n, f}] по порядку."""
    items = kino_engine.group_items(core.db, it)
    out = []
    for x in items:
        for f in meta_of(x).get("files", []):
            s_, e_ = kino.episode_of(f.get("src", ""))
            out.append({"iid": x["id"], "n": f["n"], "f": f, "key": (s_ or 0, e_ or 0, x["id"], f["n"])})
    out.sort(key=lambda r: r["key"])
    return out


def next_episode(it, n: int) -> tuple[int, int] | None:
    eps = all_episodes(it)
    i = next((k for k, r in enumerate(eps) if r["iid"] == it["id"] and r["n"] == n), None)
    if i is None or i + 1 >= len(eps):
        return None
    return eps[i + 1]["iid"], eps[i + 1]["n"]


def pick_episode(uid: int, iid: int, files: list, n: int | None) -> tuple[dict, dict, float]:
    """Яку серію грати і з якої секунди. Без n — продовжити те, що дивився останнім (або наступну)."""
    ids = group_ids(iid)                 # фільм у кількох версіях: прогрес спільний, береться найсвіжіший рядок
    mine: dict = {}
    for r in core.db.q("SELECT * FROM kino_watch WHERE uid=? AND item_id IN (%s) ORDER BY ts" % ",".join("?" * len(ids)),
                       (uid, *ids)):
        mine[r["n"]] = r                 # ORDER BY ts: останній (найсвіжіший) перекриває
    if n is None:
        last = max(mine.values(), key=lambda r: r["ts"], default=None)
        n = last["n"] if last else files[0]["n"]
        if last and is_done(last["pos"], last["dur"]):   # досмотрів — наступна серія
            nxt = [f["n"] for f in files if f["n"] > n]
            n = nxt[0] if nxt else n
    f = next((x for x in files if x["n"] == n), files[0])
    n = f["n"]
    resume = mine[n]["pos"] if n in mine and not is_done(mine[n]["pos"], mine[n]["dur"]) and mine[n]["pos"] < (f.get("duration") or 1e9) * 0.93 else 0
    return mine, f, resume


def lang2(code: str) -> str:
    return {"ukr": "uk", "eng": "en", "rus": "ru", "pol": "pl", "jpn": "ja", "fre": "fr", "fra": "fr", "ger": "de",
            "deu": "de", "spa": "es", "ita": "it", "kor": "ko"}.get(code, code[:2] if code and code != "und" else "und")


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', " ", s).strip()[:80] or "kino"


# ─── Медіа, VLC, позиція ────────────────────────────────────────────────────

# Поки хтось дивиться — роздачі в qBittorrent віддають не більше KINO_WATCH_UP_KB КБ/с (альтернативний ліміт).
# Інакше роздавання (50+ Мбіт/с) забиває домашній вихідний канал, і в друзів поза домом відео підвисає.
WATCH_UP_KB = int(os.getenv("KINO_WATCH_UP_KB", "2560"))
_thr: dict = {"task": None, "last": 0.0}
_dw: dict = {"run": 0}                              # скільки замірів підряд диск «не встигає»
HOLD_KEY = "seed_hold"                              # "1" — роздачі зупинено вручну (адміном), саме не відновлюються
AUTO_KEY = "seed_paused"                            # JSON-список хешів, які зупинили ми (щоб потім відновити саме їх)
UP_STATES = ("uploading", "stalledUP", "forcedUP", "queuedUP")
DL_STATES = ("downloading", "stalledDL", "forcedDL", "queuedDL")


def seeds_state() -> str:
    """on — працюють; auto — зупинені самі (диск не встигав); hold — зупинені вручну."""
    if core.db.meta(HOLD_KEY) == "1":
        return "hold"
    return "auto" if json.loads(core.db.meta(AUTO_KEY) or "[]") else "on"


async def pause_seeding(downloads: bool = False) -> int:
    """Зупинити віддачу (і, якщо downloads, докачування) в qBittorrent; запамʼятати, що саме, щоб відновити лише це."""
    q = kino_engine.qbit()
    states = UP_STATES + (DL_STATES if downloads else ())
    hs = [t["hash"] for t in await q.all() if (t.get("state") or "") in states]
    had = json.loads(core.db.meta(AUTO_KEY) or "[]")
    core.db.set_meta(AUTO_KEY, json.dumps(sorted(set(had) | set(hs))))   # спершу запамʼятати: якщо відповідь qBittorrent загубиться, resume усе одно знає, що відновлювати
    await q.pause_many(hs)
    return len(hs)


async def resume_seeding() -> int:
    q = kino_engine.qbit()
    hs = json.loads(core.db.meta(AUTO_KEY) or "[]")
    await q.resume_many(hs)
    core.db.set_meta(AUTO_KEY, "[]")
    try:                                                # прибрати позначку «на паузі» одразу, не чекаючи тіку бота
        core.db.x("UPDATE kino_items SET speed=0 WHERE speed<0")
    except Exception as e:                              # noqa: BLE001 — косметика, не ламаємо відновлення
        core.log.warning("kino resume: скидання позначки паузи: %s", e)
    return len(hs)
DISK = os.getenv("KINO_DISK", "sdb")                 # диск кінозалу (той самий, що роздає)


def _diskstat() -> tuple | None:
    try:
        with open("/proc/diskstats") as f:
            for line in f:
                x = line.split()
                if len(x) > 13 and x[2] == DISK:
                    # читань, мс на читання, записів, мс на запис, мс зайнятості
                    return (time.monotonic(), int(x[3]), int(x[6]), int(x[7]), int(x[10]), int(x[12]))
    except OSError:
        pass
    return None


def disk_watch(prev: tuple | None) -> tuple | None:
    """Під час перегляду: наскільки зайнятий диск і як довго чекає читання. Підсумок за день — у meta diskwatch:ДАТА
    (щоденний звіт), «важкі» хвилини підряд — тривога в канал сервера."""
    cur = _diskstat()
    if not (prev and cur) or cur[0] - prev[0] < 5:
        return cur
    dt_ms = (cur[0] - prev[0]) * 1000
    util = min(100.0, 100 * (cur[5] - prev[5]) / dt_ms)
    reads = cur[1] - prev[1]
    wait = (cur[2] - prev[2]) / reads if reads else 0.0
    writes = cur[3] - prev[3]
    bad = util > 85 or wait > 150
    key = f"diskwatch:{dt.datetime.now(core.TZ):%Y-%m-%d}"
    try:
        agg = json.loads(core.db.meta(key) or "{}")
    except ValueError:
        agg = {}
    agg["n"] = agg.get("n", 0) + 1
    agg["util"] = agg.get("util", 0) + util
    agg["umax"] = max(agg.get("umax", 0), round(util))
    agg["wmax"] = max(agg.get("wmax", 0), round(wait))
    agg["bad"] = agg.get("bad", 0) + bad
    agg["run"] = agg.get("run", 0) + 1 if bad else 0
    agg["runmax"] = max(agg.get("runmax", 0), agg["run"])
    _dw["run"] = agg["run"]
    agg["wr"] = agg.get("wr", 0) + (writes > 0)
    core.db.set_meta(key, json.dumps(agg))
    return cur


def resume_pending() -> bool:
    """Є торенти, зупинені автопаузою, а вручну (hold) нічого не тримає — їх треба відновити, щойно ніхто не дивиться."""
    try:
        return core.db.meta(HOLD_KEY) != "1" and bool(json.loads(core.db.meta(AUTO_KEY) or "[]"))
    except ValueError:
        return False


def _ensure_loop() -> None:
    if _thr["task"] is None or _thr["task"].done():
        _thr["task"] = asyncio.get_running_loop().create_task(_throttle_loop())


def watching_ping() -> None:
    _thr["last"] = time.monotonic()
    if WATCH_UP_KB > 0:
        _ensure_loop()


async def _resume_after_restart() -> None:
    """Сайт перезапустили, поки торенти стояли на автопаузі: цикл, що мав їх відновити, помер разом із процесом,
    а список у БД лишився. Запускаємо цикл — він побачить, що ніхто не дивиться, і відновить."""
    if resume_pending():
        _ensure_loop()


PAUSE_RETRY = (20, 60, 180)                          # с до наступної спроби, якщо qBittorrent не відповів на паузу


async def _auto_pause_step(deep: dict, busy: bool) -> None:
    """Автопауза роздач при перевантаженому диску. Прапорці deep["up"]/deep["dl"] — лише після ВДАЛОЇ паузи;
    збій (qBittorrent на мить мовчить) → повтор через PAUSE_RETRY зі зростанням, лічильник скидається при успіху."""
    now = time.monotonic()
    try:
        if busy and core.db.meta(HOLD_KEY) != "1" and now >= deep.get("retry_at", 0):
            try:
                if _dw["run"] >= 2 and not deep.get("up"):
                    n = await pause_seeding()
                    deep["up"] = True
                    deep["fails"] = 0
                    core.log.warning("kino: диск не встигає (%s замірів) — зупинено %s торентів віддачі", _dw["run"], n)
                    day = f"seedpause:{dt.datetime.now(core.TZ):%Y-%m-%d}"
                    core.db.set_meta(day, str(int(core.db.meta(day) or 0) + 1))
                elif _dw["run"] >= 8 and deep.get("up") and not deep.get("dl"):
                    n = await pause_seeding(downloads=True)
                    deep["dl"] = True
                    deep["fails"] = 0
                    core.log.warning("kino: диск досі не встигає — зупинено ще %s торентів", n)
            except (kino.KinoError, httpx.HTTPError, ValueError) as e:
                deep["fails"] = deep.get("fails", 0) + 1
                wait = PAUSE_RETRY[min(deep["fails"], len(PAUSE_RETRY)) - 1]
                deep["retry_at"] = now + wait
                core.log.warning("kino auto-pause: %s (спроба %s, повтор через %s с)", e, deep["fails"], wait)
        if not busy and core.db.meta(HOLD_KEY) != "1" and core.db.meta(AUTO_KEY) not in ("", "[]", None):
            n = await resume_seeding()
            deep.clear()
            core.log.warning("kino: ніхто не дивиться — відновлено %s торентів", n)
        elif not busy:
            deep.clear()                                   # сеанс перегляду скінчився: наступний збій знову почне з 20 с
    except (kino.KinoError, httpx.HTTPError, ValueError) as e:
        core.log.warning("kino auto-pause: %s", e)


async def _throttle_loop() -> None:
    q = kino_engine.qbit()
    ds = None
    deep: dict = {}
    while True:
        busy = time.monotonic() - _thr["last"] < 90 or any(r.peers for r in rooms.values())
        if busy:
            ds = disk_watch(ds)
        await _auto_pause_step(deep, busy)               # диск не встигає — зупиняємо віддачу, а за ще 2 хв і докачування
        ours = core.db.meta("qbit_throttle") == "1"      # ліміт увімкнули саме ми (не людина вручну)
        try:
            on = (await q.call("GET", "/transfer/speedLimitsMode")).text.strip() == "1"
            if busy and not on:
                await q.call("POST", "/app/setPreferences",
                             data={"json": json.dumps({"alt_up_limit": WATCH_UP_KB * 1024, "alt_dl_limit": 0})})  # у байтах/с
                await q.call("POST", "/transfer/toggleSpeedLimitsMode")
                core.db.set_meta("qbit_throttle", "1")
                core.log.warning("kino: дивляться — роздачі обмежено до %s КБ/с", WATCH_UP_KB)
            elif not busy and on and ours:
                await q.call("POST", "/transfer/toggleSpeedLimitsMode")
                core.db.set_meta("qbit_throttle", "0")
                core.log.warning("kino: ніхто не дивиться — роздачі без обмежень")
                if not resume_pending():
                    return
            elif not busy and not resume_pending():
                return                                     # не виходимо, поки не відновили зупинене (qBittorrent міг мовчати)
        except (kino.KinoError, httpx.HTTPError, ValueError) as e:
            core.log.warning("kino throttle: %s", e)
        await asyncio.sleep(20)


_home_task: dict = {}


async def _home_net_loop():
    """Раз на 10 хв дізнаємось публічну адресу дому (для slow_path). Не вийшло — лишається попередня."""
    while True:
        try:
            p = await asyncio.create_subprocess_exec("tailscale", "netcheck", "--format=json",
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(p.communicate(), 30)
            finally:
                if p.returncode is None:
                    p.kill()
                    await p.wait()
            keys = netcheck_keys(out)
            if keys:
                HOME_NETS.clear()
                HOME_NETS.update(keys)
        except FileNotFoundError:
            return                                    # без Tailscale (тести, інший сервер) — як раніше
        except Exception as e:  # noqa: BLE001
            core.log.warning("kino: адреса дому невідома: %s", type(e).__name__)
        await asyncio.sleep(600)


async def _start_home_net():
    _home_task["t"] = asyncio.get_running_loop().create_task(_home_net_loop())


try:                                                  # сумісно зі старим і новим FastAPI/Starlette
    app.router.on_startup.append(_resume_after_restart)
    app.router.on_startup.append(_start_home_net)
except AttributeError:
    app.add_event_handler("startup", _resume_after_restart)
    app.add_event_handler("startup", _start_home_net)

kino_imdb.install(app)                                # набір оцінок IMDb і коди з TMDB — фоном

# Журнал з'єднань (швидкість віддачі, підвисання) — окрема база поруч із основною; див. kino_netlog.py
kino_netlog.install(app, os.getenv("KINO_NETLOG_DB",
                                   os.path.join(os.path.dirname(os.path.abspath(core.DB_PATH)), "kino-net.db")))


@app.get("/kino/m/{tok}/{iid:int}/{n:int}/{name}")
async def kino_media(request: Request, tok: str, iid: int, n: int, name: str):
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
    watching_ping()
    if not os.path.isfile(path):
        return Response("Not found", status_code=404)
    if name == "master.m3u8":
        f = next((x for x in meta_of(it).get("files", []) if x.get("n") == n), None)
        if f:
            with open(path, encoding="utf-8") as fh:
                text = master_named(it, f, fh.read(), os.path.dirname(path))
            return Response(text, media_type=MEDIA_TYPES[ext], headers={"Cache-Control": "private, no-cache"})
    cache = "private, max-age=86400" if ext in (".m4s", ".mp4") else "private, no-cache"
    if ext in (".m4s", ".mp4"):
        kino_netlog.mark(request.scope, uid, "k", iid, n,
                         lambda: (W.dirs.name(uid), it["title"], primary_id(iid, n), film_kbit(it, iid, n)))
    return FileResponse(path, media_type=MEDIA_TYPES[ext], headers={"Cache-Control": cache})


def film_kbit(it, iid: int, n: int) -> int:
    """Середній бітрейт відео серії, кбіт/с (0 — невідомо)."""
    f = next((x for x in meta_of(it).get("files", []) if x.get("n") == n), None)
    return round(real_bandwidth(os.path.join(LIB, f"k{iid}", str(n)), f.get("duration")) / 1.2 / 1000) if f else 0


@app.get("/kino/lanping")
async def kino_lanping():
    return Response("ok", media_type="text/plain", headers={"Cache-Control": "no-store"})


@app.get("/kino/lan-go")
async def kino_lan_go(request: Request):
    """«Локалка»: на основному сайті (залогінений, з роллю W.LAN_ROLE) → одноразовий токен і перехід на LAN_URL."""
    user, deny = await kgate(request)
    if deny:
        return deny
    if not LAN_URL or request.scope.get("lan_client") or not W.dirs.has_lan_role(user["id"]):
        return Response("Forbidden", status_code=403)
    return RedirectResponse(f"{LAN_URL}/kino/lan-in?t={W.lan_token(user['id'])}", status_code=303)


@app.get("/kino/lan-in")
async def kino_lan_in(request: Request):
    """LAN-бік: токен → окрема LAN-сесія (кукі vm_lan без Secure). Лише з домашньої мережі, лише з роллю; токен одноразовий."""
    if not request.scope.get("lan_client"):
        return Response("Forbidden", status_code=403)
    uid = W.lan_token_uid(request.query_params.get("t", ""))
    await W.dirs.refresh(W.guild_id())
    if not uid or not W.dirs.has_lan_role(uid):
        return Response("Forbidden", status_code=403)
    request.session.clear()
    request.session["uid"] = uid
    return RedirectResponse("/kino", status_code=303, headers={"Cache-Control": "no-store"})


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
    dg = d.get("dg")                     # соло: подія зависання їде разом із позицією (окремого ендпоінта нема)
    if isinstance(dg, dict) and time.monotonic() - _diag_last_http.get(uid, -1e9) > 4:
        if len(_diag_last_http) > 500:
            _diag_last_http.clear()
        if diag_log(uid, iid, n, request.headers.get("user-agent", ""), dg):
            _diag_last_http[uid] = time.monotonic()
    # замір плеєра сайту (швидкість, запас) — для «Хто дивиться»; програма шле лише позицію: «вона ще дивиться»
    kino_netlog.beat(uid, iid, n, request.headers.get("user-agent", ""), d.get("pl"), primary_id)
    ids = group_ids(iid) if n == movie_n(it) else [iid]
    pid = min(ids)                       # прогрес фільму в кількох версіях — під найменшим id групи
    watch_adopt(uid, pid, ids, n)
    # Уже додивився (≥93%) і переглядає знову — прогрес не опускаємо: серія лишається переглянутою.
    kept = (done_sql("kino_watch") + " AND excluded.pos < kino_watch.pos")
    core.db.x("INSERT INTO kino_watch(uid, item_id, n, pos, dur, ts) VALUES(?,?,?,?,?,?) "
              "ON CONFLICT(uid, item_id, n) DO UPDATE SET "
              f"pos=CASE WHEN {kept} THEN kino_watch.pos ELSE excluded.pos END, "
              f"dur=CASE WHEN {kept} THEN kino_watch.dur ELSE excluded.dur END, ts=excluded.ts",
              (uid, pid, n, round(pos, 1), round(dur, 1), now))
    marks = d.get("seen")
    if isinstance(marks, list) and marks:
        top = int(dur // SEEN_STEP) + 1
        add = 0
        for b in marks[:2200]:
            if isinstance(b, int) and 0 <= b <= top:
                add |= 1 << b
        if add:
            row = core.db.q("SELECT seen FROM kino_watch WHERE uid=? AND item_id=? AND n=?", (uid, pid, n))
            try:
                old = int((row[0]["seen"] if row else None) or "0", 16)
            except ValueError:
                old = 0
            if old | add != old:
                core.db.x("UPDATE kino_watch SET seen=? WHERE uid=? AND item_id=? AND n=?",
                          (format(old | add, "x"), uid, pid, n))
    core.db.x("UPDATE kino_items SET last_watch=? WHERE id=?", (now, iid))
    return JSONResponse({"ok": True})


# ─── Збої програми KinoTV ───────────────────────────────────────────────────

CRASH_BODY_MAX = 16 * 1024
CRASH_PER_USER, CRASH_TOTAL, CRASH_WINDOW = 10, 50, 3600     # звітів за годину (разом із дублями)
CRASH_KEEP = 300                                             # стільки різних збоїв лишаємо в базі
_crash_seen: list[tuple[float, int]] = []                    # (коли, uid) — ліміт; перезапуск сайту його скидає
_crash_sending: set[str] = set()


def crash_clean(v, limit: int, lines: bool = False) -> str:
    """Чужий рядок → без керівних символів і самотніх сурогатів, обрізаний."""
    s = (v if isinstance(v, str) else "").encode("utf-8", "replace").decode("utf-8")
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]" if lines else r"[\x00-\x1f\x7f]", "", s)
    return s.strip()[:limit]


def crash_key(v: int, trace: str) -> str:
    """Однаковий збій = та сама версія й стек без адрес об'єктів і чисел у повідомленнях винятків."""
    norm = []
    for line in trace.splitlines():
        line = re.sub(r"@[0-9a-fA-F]+|0x[0-9a-fA-F]+", "@", line.strip())
        if not line.startswith("at "):
            line = re.sub(r"\d+", "#", line)
        norm.append(line)
    return hashlib.sha256((f"{v}\n" + "\n".join(norm)).encode()).hexdigest()[:32]


def crash_message(name: str, r: dict) -> str:
    """ЛС власнику. Усе чуже — всередині блоку коду, без власних ``` (згадки вимкнено при надсиланні)."""
    head = (f"{r['device'] or 'невідомий пристрій'} · Android {r['android'] or '?'} · "
            f"{'телевізор' if r['tv'] else 'телефон'} · версія {r['ver'] or '?'} ({r['v']})\nУ кого: {name}")
    body = f"{head}\n\n{r['trace']}".replace("`", "'")
    if len(body) > 1700:
        body = body[:1700] + "\n…"
    if "killed by system (low memory)" in r["trace"]:
        title = ("📱 **KinoTV: пристрою забракло пам'яті**, сторінка перезавантажилась сама. "
                 "Якщо сторінка часто перезавантажується сама, напиши Claude. Про повтори не напишу.")
    else:
        title = "📱 **Програма KinoTV впала**. Перешли це Claude, щоб полагодив. Про повтори цього збою більше не напишу."
    return f"{title}\n```\n{body}\n```"


async def crash_notify(key: str, uid: int, rec: dict) -> None:
    """Пише власнику; не вийшло — notified лишається 0, і спробуємо з наступним таким самим звітом."""
    try:
        owner = os.getenv("WATCHDOG_USER") or W.dirs.owner
        if not owner:
            return
        async with httpx.AsyncClient(timeout=10, headers={"Authorization": f"Bot {core.TOKEN}"}) as c:
            ch = (await c.post(f"{W.API}/users/@me/channels", json={"recipient_id": str(owner)})).json()
            r = await c.post(f"{W.API}/channels/{ch['id']}/messages",
                             json={"content": crash_message(W.dirs.name(uid), rec), "allowed_mentions": {"parse": []}})
        if r.status_code == 200:
            core.db.x("UPDATE app_crashes SET notified=1 WHERE hash=?", (key,))
        else:
            core.log.warning("app crash notify: HTTP %s", r.status_code)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        core.log.warning("app crash notify: %s", type(e).__name__)
    finally:
        _crash_sending.discard(key)


@app.post("/kino/app/crash")
async def kino_app_crash(request: Request):
    """Звіт про падіння від програми. Від чужих сайтів захищає власний заголовок (без CORS браузер його не пошле)."""
    def no(code: int):
        return JSONResponse({"ok": False}, status_code=code)

    uid = request.session.get("uid")
    if not uid or request.headers.get("x-kinotv") != "1" or not same_origin(request):
        return no(403)
    await W.dirs.refresh(W.guild_id())
    if not kino_ok(uid):
        return no(403)
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return no(415)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > CRASH_BODY_MAX:
            return no(413)
    try:
        d = json.loads(bytes(body))
        v, ts = d["v"], d["ts"]
        if not all(type(x) is int and 0 <= x < 2**40 for x in (v, ts)) or type(d["tv"]) is not bool:
            raise ValueError
        rec = {"v": v, "ts": ts, "tv": d["tv"], "ver": crash_clean(d["ver"], 32), "device": crash_clean(d["device"], 80),
               "android": crash_clean(d["android"], 20), "trace": crash_clean(d["trace"], 8000, lines=True)}
        if not rec["trace"]:
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        return no(400)
    now = time.time()
    _crash_seen[:] = [x for x in _crash_seen if now - x[0] < CRASH_WINDOW]
    if len(_crash_seen) >= CRASH_TOTAL or sum(1 for x in _crash_seen if x[1] == uid) >= CRASH_PER_USER:
        return no(429)
    _crash_seen.append((now, uid))
    core.db.x("CREATE TABLE IF NOT EXISTS app_crashes (hash TEXT PRIMARY KEY, uid INTEGER, v INTEGER, ver TEXT, "
              "device TEXT, android TEXT, tv INTEGER, trace TEXT, app_ts INTEGER, first_ts INTEGER, last_ts INTEGER, "
              "n INTEGER DEFAULT 1, notified INTEGER DEFAULT 0)")
    key = crash_key(v, rec["trace"])
    core.db.x("INSERT INTO app_crashes(hash, uid, v, ver, device, android, tv, trace, app_ts, first_ts, last_ts) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(hash) DO UPDATE SET n=n+1, last_ts=excluded.last_ts",
              (key, uid, v, rec["ver"], rec["device"], rec["android"], int(rec["tv"]), rec["trace"], ts,
               int(now), int(now)))
    core.db.x("DELETE FROM app_crashes WHERE hash NOT IN (SELECT hash FROM app_crashes ORDER BY last_ts DESC LIMIT ?)",
              (CRASH_KEEP,))
    r = core.db.q("SELECT notified FROM app_crashes WHERE hash=?", (key,))
    if r and not r[0]["notified"] and key not in _crash_sending:
        _crash_sending.add(key)
        spawn(crash_notify(key, uid, rec))
    return JSONResponse({"ok": True})


@app.get("/kino/api/play/{iid:int}")
async def kino_api_play(request: Request, iid: int, n: int | None = None):
    """Дані для програвача в програмі для телевізора: посилання на потік, субтитри, звідки продовжити."""
    uid = request.session.get("uid")
    if not uid:
        return JSONResponse({"error": "login"}, status_code=401)
    await W.dirs.refresh(W.guild_id())
    it = item(iid)
    if not kino_ok(uid):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not it or it["state"] != "ready":
        return JSONResponse({"error": "not ready"}, status_code=404)
    it = await sync_intro(it)
    files = meta_of(it).get("files", [])
    if not files:
        return JSONResponse({"error": "no files"}, status_code=404)
    _, f, resume = pick_episode(uid, iid, files, n)
    n = f["n"]
    intro = f.get("intro") or []
    base = W.WEB_URL + media_base(uid, iid, n)
    nx = next_episode(it, n)
    title = it["title"] + (f" ({it['year']})" if it["year"] else "")
    return JSONResponse({
        "iid": iid, "n": n, "me": str(uid), "title": title,
        "episode": ep_label(f, n) if it["kind"] == "series" else "",
        "src": base + "master.m3u8", "lan": LAN_URL, "lan_home": lan_home(request, uid), "resume": round(resume, 1), "dur": f.get("duration") or 0,
        # середній бітрейт відео, Мбіт/с (0 — невідомо): програма порівнює зі швидкістю інтернету
        "mbit": round(real_bandwidth(os.path.join(LIB, f"k{iid}", str(n)), f.get("duration")) / 1.2e6, 1),
        "next": nx[1] if nx else None, "next_iid": nx[0] if nx else None,
        "intro": [round(float(x), 1) for x in intro] if len(intro) == 2 else None,
        "outro": round(float(f["outro"]), 1) if f.get("outro") else None,
        "subs": [{"url": base + s["file"], "lang": lang2(s["lang"]), "label": s["label"]} for s in f.get("subs", [])],
    }, headers={"Cache-Control": "no-store"})


def version_quality(row) -> str:
    """Якість версії для підпису: за файлом, а коли метаданих нема — за назвою релізу (як film_versions у kinonew)."""
    files = meta_of(row).get("files") or []
    video = files[0] if files and isinstance(files[0], dict) else {}
    w, h = video.get("width") or 0, video.get("height") or 0
    if w and h:
        return "4K" if w > 3000 or h > 1600 else quality(video)
    parsed = kino.parse_release(row["release"] or "")
    return "4K" if parsed["too_big_res"] else (f'{parsed["res"]}p' if parsed["res"] else "Якість невідома")


def lighter_version(it):
    """Чим замінити 4K на повільному шляху (публічний Funnel): не-4K версія тієї ж групи — спершу 1080p, з кількох
    найменша. Кімната «Разом» і прогрес у групі спільні. None — це не 4K або легшої версії нема."""
    try:
        if not it or version_quality(it) != "4K":
            return None
        rest = [r for r in version_group(it) if version_quality(r) not in ("4K", "Якість невідома")
                and not (it["size"] and r["size"] and r["size"] > it["size"])]   # 1080p-remux, важчий за 4K, не поможе
        return min(rest, key=lambda r: (version_quality(r) != "1080p", r["size"] or float("inf")), default=None)
    except Exception:  # noqa: BLE001 — збій групування не має ламати перегляд (як у group_ids)
        core.log.exception("kino: lighter_version %s", it["id"])
        return None


def for_viewer(it):
    """Запис, на який вести саме цього глядача. Для карток із data-iid: програма грає їх одразу, без сторінки фільму."""
    req = REQ.get()
    return it if req is None or not slow_path(req) else lighter_version(it) or it


@app.get("/kino/api/versions/{iid:int}/{n:int}")
async def kino_api_versions(request: Request, iid: int, n: int):
    """Версії одного перегляду (однакова тривалість ±2 с): перемикач якості посеред фільму.
    Кімната «Разом» і прогрес у них спільні (ключ — primary). Менше двох версій → versions: []."""
    user, deny = await kgate(request)
    if deny:
        return JSONResponse({"error": "forbidden"}, status_code=403)
    it = item(iid)                                   # лише своя гільдія
    if not it or it["state"] != "ready":
        return JSONResponse({"error": "not found"}, status_code=404)
    group = version_group(it) if n == movie_n(it) else [it]
    out = []
    if len(group) >= 2:
        for r in group:
            q, size = version_quality(r), (kino.gb(r["size"]) if r["size"] else "")
            base = media_base(user["id"], r["id"], n)
            out.append({"iid": r["id"], "label": " · ".join(x for x in (q, size) if x), "quality": q, "size": size,
                        "bytes": r["size"] or 0, "dur": movie_dur(r), "base": base, "src": base + "master.m3u8",
                        "current": r["id"] == iid})
    return JSONResponse({"primary": group[0]["id"], "current": iid, "n": n, "versions": out,
                         "slow": slow_path(request)}, headers={"Cache-Control": "no-store"})


# Версії програми, найновіша перша. Перший рядок має збігатися з versionCode у tvapp/app/build.gradle.kts
# і з APK, що лежить на сервері.
APP_VERSIONS = [
    (28, "2.17", ["Кнопки плеєра (назад, пуск, вперед) тепер посередині екрана.",
                  "Без Tailscale програма качає відео з кількох адрес. Після збою вона тепер пробує їх знову вже через 15 секунд (далі через 30 і 60), а не через хвилину."]),
    (27, "2.16", ["На Android 17 удома програма один раз попросить доступ до пристроїв у мережі: без цього відео навіть удома йде через інтернет. Якщо не дозволити, все працює, як раніше.",
                  "Якщо телефон чи телевізор закрив згорнуту програму, щоб звільнити памʼять, наступного разу вона відкриється на тій самій сторінці, а не на головній.",
                  "Поки дивишся, програма повідомляє серверу запас відео, якість, помилки, а в кінозалі ще й швидкість інтернету: так адміни бачать, у кого підвисає."]),
    (25, "2.14", ["Якщо шматок відео раптом майже перестає вантажитися, а запас закінчується, програма відкриває нове з'єднання й пробує ще раз. Повільний інтернет це не пришвидшить."]),
    (24, "2.13", ["Фільм підвантажується далі наперед (до 3 хвилин замість 50 секунд; що «важчий» файл, то менше), тож короткі просадки інтернету менше заважають. Для великих 4K-файлів запас майже не змінився.",
                  "У меню ⚙ видно швидкість інтернету, а коли він не встигає за фільмом, програма підкаже."]),
    (23, "2.12", ["Панель і меню в плеєрі стали прозорішими: кадр видно крізь них."]),
    (22, "2.11", ["Новий плеєр: унизу одна панель із субтитрами, озвучкою й перемикачем «Разом / Сам(-а)».",
                  "Швидкість, «Переходити разом», масштаб і «Нема звуку?» тепер у шестерні ⚙."]),
    (21, "2.10", ["Перемотка пультом і кнопками: назад — на 5 секунд, уперед — на 15 (раніше було по 20)."]),
    (20, "2.9", ["Можна дивитись наодинці: кнопка «👥 Разом» у плеєрі зліва вгорі перемикає на «👤 Сам(-а)» і назад. У режимі «Сам(-а)» твої пауза й перемотка нікого не чіпають, а чужі — тебе. Вибір запамʼятовується."]),
    (19, "2.8", ["Кнопка ⏮ більше не кидає фільм на початок, а перемотує на 20 секунд назад — на пульті, у віконці, на екрані блокування й на навушниках.",
                 "Дивитись разом: пауза чи перемотка одразу після попередньої більше не губиться.",
                 "Дивитись разом: два пристрої з одним акаунтом тепер рахуються як двоє — один не знімає паузу й не збиває місце іншому.",
                 "Дивитись разом: коли в кімнаті перевіряють швидкість інтернету, на екрані видно, в кого скільки і чи вистачає на фільм.",
                 "Якщо вийти з дому посеред фільму, відео продовжиться через інтернет, а не зависне.",
                 "Якщо перемотати назад під час відліку до наступної серії, вона сама не ввімкнеться."]),
    (18, "2.7", ["Якщо сторінка всередині програми впаде, програма тепер не закриється, а відкриє кінозал заново.",
                 "Якщо програма вилетить, при наступному запуску вона надішле звіт про помилку адміну: твоє імʼя, модель пристрою, версію Android і технічні деталі збою."]),
    (17, "2.6", ["Дивитись разом: спільна швидкість перегляду від ×0,5 до ×2. Кнопка «⚡» у плеєрі, обрана швидкість стає однаковою в усіх у кімнаті.",
                 "Якщо в кімнаті хтось зі старою версією, швидкість не міняється, а програма про це скаже."]),
    (16, "2.5", ["Виправлено: при переході на наступну серію остання хвилина попередньої більше не записується в нову.",
                 "Слабка мережа під час переходу на іншу серію більше не збиває відтворення."]),
    (15, "2.4", ["Дивитись разом: нова кнопка «Переходити разом» у плеєрі. Увімкнена — ти переходиш на наступну серію разом з усіма в кімнаті.",
                 "Якщо перейти разом не вийшло, через 5 секунд відкриється наступна серія сама.",
                 "Остання хвилина серії тепер зберігається при переході на іншу."]),
    (14, "2.3", ["Перемотка пультом і кнопками тепер на 20 секунд.",
                 "Дивитись разом: перемотка з комп'ютера не губиться на телевізорі того самого акаунта.",
                 "Перехід на наступну серію більше не записує позицію попередньої в нову."]),
    (13, "2.2", ["Удома відео йде напряму з сервера по домашній мережі, без Tailscale: менше навантаження на телевізор "
                 "і менше підгальмовувань на старті. Поза домом усе працює як раніше."]),
    (12, "2.1", ["Кнопка «Пропустити заставку» з'являється вчасно — натисни OK на пульті, і заставка пропуститься для всієї кімнати.",
                 "Панель керування сама ховається, коли ти не користуєшся пультом.",
                 "Дивитись разом стало рівніше: менше стрибків і зависань після перемотування.",
                 "Зрозумілі повідомлення про помилки — без незрозумілих кодів."]),
    (11, "2.0", ["Якщо пристрій не може показати відео (4K, HDR, Dolby Vision), програма скаже про це й запропонує "
                 "«📺 Відкрити у VLC» — без чорного екрана й нескінченних повторів.",
                 "Зник інтернет — пробує ще кілька разів сама, потім кнопка «🔄 Спробувати ще».",
                 "Блокуєш телефон — плеєр стає на паузу лише в тебе, інші дивляться далі; розблокуєш — "
                 "наздожене кімнату.",
                 "Закінчився вхід — програма відкриє сторінку входу замість помилок.",
                 "Подвійне натискання «Дивитись» більше не закриває програму."]),
    (10, "1.9", ["Звук AC3, E-AC3, DTS тепер грає на будь-якому телефоні й телевізорі — програма вміє сама його розкодувати, "
                 "якщо пристрій не вміє.",
                 "Кнопка «🔇 Нема звуку?» угорі плеєра (видно разом з кнопками): якщо картинка є, а звуку нема — "
                 "натисни, і звук розкодовуватиме сама програма."]),
    (9, "1.8", ["«Відкрити у VLC» відкриває VLC одразу, а якщо його нема — Play Маркет, щоб поставити.",
                "Посилання на Толоку й інші сайти відкриваються у звичайному браузері телефона."]),
    (8, "1.7", ["Роздачі можна дивитись одразу, без «в кінозал»: кнопка «📺 Дивитись тут — разом» на сторінці роздачі. "
                "Грає оригінал файлу, а пауза й перемотка — спільні для всіх, хто відкрив цю ж роздачу."]),
    (7, "1.6", ["Менше підвисань: коли розійшлись з іншими на кілька секунд, програма плавно доганяє (трохи швидше чи "
                "повільніше), а не стрибає — раніше кожен такий стрибок заморожував картинку на секунду.",
                "На телефоні: «Додому», коли відео йде, — і воно стає віконцем поверх інших програм. "
                "У віконці й на екрані блокування — кнопки ▶/⏸ (пауза йде всім у «Разом»).",
                "Програма тихо повідомляє сайту, коли довелось чекати завантаження, — щоб знаходити, звідки гальма."]),
    (6, "1.5", ["Кнопка «Назад» на пульті: з каталогу одразу виходить до телевізора, зі сторінки фільму — у каталог, "
                "без ходіння по колу через сторінку входу",
                "Чорні смуги над і під широким фільмом (на деяких телевізорах були світлі)"]),
    (5, "1.4", ["Жест «назад» на нових телефонах (Android 16) знову повертає на попередню сторінку, а не закриває програму"]),
    (4, "1.3", ["Сторінка «Оновлення»: видно, чи версія актуальна, і що змінилось у нових",
                "Кнопка «Скачати оновлення» — на телефоні відкриває браузер, і він скачує нову версію",
                "Нова іконка й банер на телевізорі"]),
    (2, "1.1", ["Кнопка «⏭ Пропустити заставку» поверх відео (OK на пульті)",
                "Кнопка «Наступна серія ➜» на титрах",
                "Кнопка ⏭ на пульті вмикає наступну серію"]),
    (1, "1.0", ["Перша версія: каталог, перегляд разом, рідний програвач, продовження з того ж місця"]),
]
APP_LATEST = APP_VERSIONS[0][0]


def app_version(request: Request) -> int | None:
    """Версія програми з User-Agent: «KinoTV/1 v3». Старі збірки (1.0 і 1.1) номера не передають — вважаємо 1."""
    ua = request.headers.get("user-agent", "")
    if "KinoTV/" not in ua:
        return None
    m = re.search(r"KinoTV/\d+ v(\d+)", ua)
    return int(m.group(1)) if m else 1


def app_name(code: int) -> str:
    return next((name for c, name, _ in APP_VERSIONS if c == code), str(code))


def upd_link(request: Request) -> str:
    """Кнопка «Оновлення» в шапці кінозалу — лише в програмі; червона крапка, якщо є новіша."""
    v = app_version(request)
    if v is None:
        return ""
    if v < APP_LATEST:
        return '<a class="btn k-updl" href="/kino/app">🔴 Є оновлення програми</a>'
    return '<a class="k-btn k-updl" href="/kino/app">📲 Версія програми</a>'


def changes_html(rows) -> str:
    return "".join(f'<div class="k-ver"><h3>Версія {esc(name)}</h3><ul>{"".join(f"<li>{esc(x)}</li>" for x in items)}</ul></div>'
                   for _, name, items in rows)


@app.get("/kino/app", response_class=HTMLResponse)
async def kino_app_page(request: Request):
    user, deny = await kgate(request)
    if deny:
        return deny
    url = W.WEB_URL + "/tv.apk"
    have = os.path.isfile(APK)
    size = f" · {os.path.getsize(APK) / 2**20:.1f} МБ".replace(".", ",") if have else ""
    latest = app_name(APP_LATEST)
    v = app_version(request)
    if v is not None:                                   # відкрито в самій програмі — сторінка оновлення
        body = (W.head(                                  # «← Назад» угорі додає kino.js у програмі
"📲 Оновлення програми", f"Остання версія — {latest}."))
        if v >= APP_LATEST:
            body += (f'<section class="card k-upd ok"><h2>✅ У тебе актуальна версія {esc(app_name(v))}</h2>'
                     '<p class="muted">Нічого робити не треба. Коли вийде нова — тут і в кінозалі з\'явиться кнопка.</p></section>')
        else:
            behind = [r for r in APP_VERSIONS if r[0] > v]
            n = len(behind)
            word = "версію" if n == 1 else ("версії" if n < 5 else "версій")
            mine = app_name(v) if v > 1 else "1.0 або 1.1"
            body += (f'<section class="card k-upd old"><h2>⬆️ Є новіша версія: {esc(latest)}</h2>'
                     f'<p>У тебе {esc(mine)} — відстала на {n} {word}. Що з\'явиться після оновлення:</p>'
                     f'{changes_html(behind)}')
            if v >= 4:                                  # з 1.3 кнопка віддає /tv.apk браузеру
                body += ('<p><button class="btn kn-main-act" id="kupd" type="button" autofocus>' + kinonew.bico("dl") + 'Скачати ' + esc(latest) + size + '</button></p>'
                         '<p class="muted small" id="kupds" role="status">Відкриється браузер і скачає файл — відкрий його й натисни '
                         f'«Оновити». На телевізорі без браузера — у Downloader адреса {esc(url)}. Прогрес і вхід збережуться.</p>')
            else:
                body += (f'<p>Цю версію треба поставити вручну (далі оновлення буде однією кнопкою):</p>'
                         f'<p><a class="btn" href="{esc(url)}" target="_blank" rel="noopener">{kinonew.bico("dl")}Скачати {esc(latest)}{size}</a></p>'
                         f'<p class="muted small">Якщо кнопка не качає — відкрий це посилання в браузері телефона або в Downloader (на ТВ).</p>'
                         f'<ol class="k-steps"><li>Відкрий <b>Downloader</b> (на телефоні — браузер).</li>'
                         f'<li>Введи адресу: <code class="k-url">{esc(url)}</code></li>'
                         f'<li>«Встановити» → «Оновити». Прогрес і вхід збережуться.</li></ol>')
            body += '</section>'
        body += (f'<section class="card"><details><summary>{kinonew.bico("hist")}Історія всіх версій</summary>'
                 f'{changes_html(APP_VERSIONS)}</details></section>'
                 '<p><a class="btn" href="/kino">← До кінозалу</a></p>')
        return kpage("Оновлення програми", body, user)

    body = W.head("Програма для ТВ і телефону", "Для Android TV і телефона на Android. Лише кінозал: каталог, перегляд разом, "
                  f"продовження з того ж місця. Відео грає рідний програвач — краще за браузер на телевізорі. Остання версія — {latest}.")
    body += f"""<section class="card"><h2>Телефон</h2>
<p><a class="btn kn-main-act" href="/tv.apk">{kinonew.bico("dl")}Завантажити APK{size}</a></p>
<p class="muted small">Відкрий файл, дозволь «встановлення з цього джерела», встанови. Tailscale на телефоні має бути увімкнений.</p></section>
<section class="card"><h2>Телевізор (Xiaomi / Android TV)</h2>
<ol class="k-steps">
<li>Постав і запусти <b>Tailscale</b> з Google Play на телевізорі, увійди у свій акаунт (той самий, куди тобі розшарили кінозал).</li>
<li>Постав з Google Play програму <b>Downloader</b> (від AFTVnews).</li>
<li>У Downloader введи адресу: <code class="k-url">{esc(url)}</code></li>
<li>Дозволь Downloader встановлювати програми (телевізор сам спитає) → «Встановити».</li>
<li>Відкрий «Кінозал» → вибери себе → підтверди вхід у ЛС від mon на телефоні.</li>
</ol>
<p class="muted small">Пульт: ◀ — назад на 5 с, ▶ — уперед на 15 с, центр — пауза й далі, ▼ — панель з озвучкою й субтитрами. «Назад» — до каталогу.</p></section>"""
    body += (f'<section class="card"><details><summary>{kinonew.bico("hist")}Що нового у версіях</summary>'
             f'{changes_html(APP_VERSIONS)}</details></section>')
    if not have:
        body += '<div class="k-note">⚠️ Файл програми ще не викладено на сервер.</div>'
    return kpage("Програма для ТВ і телефону", body, user)


@app.api_route("/tv.apk", methods=["GET", "HEAD"])      # HEAD: завантажувачі на ТВ спершу питають розмір
async def kino_apk(request: Request):
    """APK — без входу й без Tailscale: оновлення з програми відкриває звичайний браузер (у нього нема ні сесії,
    ні часто Tailscale), Downloader на телевізорі — теж. Секретів у файлі нема, сам кінозал однаково вимагає входу."""
    if not os.path.isfile(APK):
        return Response("Файл програми ще не викладено", status_code=404, media_type="text/plain; charset=utf-8")
    return FileResponse(APK, media_type="application/vnd.android.package-archive", filename="kinozal.apk",
                        headers={"Cache-Control": "no-cache"})


@app.get("/kino/api/whoami")
async def kino_whoami(request: Request):
    """Для перевірки: чи пристрій бачить сайт через Tailscale."""
    return JSONResponse({"tailnet": via_tailnet(request), "ip": client_ip(request)},
                        headers={"Cache-Control": "no-store"})


# ─── Спільний перегляд ──────────────────────────────────────────────────────
# Кімната = фільм (усі версії однакової тривалості — primary_id) + серія. Сервер тримає «правду»: грає чи пауза, позиція і коли її задали.
# Будь-хто тисне паузу/старт/перемотку → усі отримують той самий стан і підганяються.

STALE_ACT = 2.0     # с: пауза/старт, що розходяться з кімнатою більше, — позицію відправника не беремо
SEEK_HOLD = 3.0     # с: роздача — після перемотки/старту позиція стоїть, поки всі довантажують

# Обрив з'єднання — ще не вихід. Людину, що зникла, тримаємо в списку стільки секунд і лише тоді кажемо «вийшов»;
# повернулась раніше — ні «вийшов», ні «зайшов». Попрощався сам (закрив сторінку, «Сам(-а)», вийшов із плеєра) —
# чекаємо лише перезавантаження сторінки. Обрив: клієнт помічає його до 30–40 с, прихована вкладка пробує раз на хвилину.
LEAVE_QUIT = 10.0
LEAVE_LOST = 75.0
QUIT_CODES = (1000, 1001)                # 1005 сюди не входить: uvicorn дає його і на звичайний обрив


class Room:
    def __init__(self, away: dict | None = None) -> None:
        self.playing = False
        self.pos = 0.0
        self.at = time.monotonic()
        self.by = 0
        self.rate = 1.0                      # спільна швидкість перегляду (1–2×): позиція їде rate с за секунду
        self.by_cid = 0                      # id З'ЄДНАННЯ автора останньої дії (один uid може бути на ПК, ТВ і в другій вкладці)
        self.seek_at = -1e9                  # monotonic останньої перемотки (для SEEK_HOLD)
        self.peers: dict[WebSocket, int] = {}
        self.away: dict[int, float] = {} if away is None else away   # uid без з'єднання → до коли (monotonic) чекаємо
        self.auto_next_peers: set[WebSocket] = set()
        self.follow_episode_peers: set[WebSocket] = set()
        self.rate_peers: set[WebSocket] = set()      # клієнти, що розуміють спільну швидкість
        self.speed_peers: set[WebSocket] = set()     # клієнти, що вміють «перевірити швидкість всім»
        self.speed_cids: dict[WebSocket, int] = {}
        self.speed = None                            # roomspeed.Session, коли хтось почав перевірку
        self.last_episode_change: tuple | None = None
        self.auto_next_at = -1e9
        self.pending = 0                       # з'єднання, що ще очікують hello
        self.hist: list[dict] = []        # хто ставив паузу/старт/перемотку — лише цей сеанс, зникає з кімнатою

    def now_pos(self) -> float:
        # at може бути в майбутньому (SEEK_HOLD): до того часу позиція стоїть
        return self.pos + (max(0.0, time.monotonic() - self.at) * self.rate if self.playing else 0.0)

    @staticmethod
    def snap_rate(x) -> float | None:
        """Швидкість від клієнта → число 0,5…2 із кроком 0,05; None — не число."""
        if type(x) not in (int, float) or x != x:
            return None
        return round(min(2.0, max(0.5, float(x))) * 20) / 20

    def set_rate(self, rate: float, uid: int, cid: int = 0) -> bool:
        """Нова швидкість для всіх. Позицію фіксуємо ТУТ (за старою швидкістю), далі їдемо за новою.
        Якщо позиція ще стоїть (SEEK_HOLD) — лишаємо її як є. True — щось змінилось."""
        if rate == self.rate:
            return False
        now = time.monotonic()
        if now >= self.at:
            self.pos, self.at = self.now_pos(), now
        self.rate, self.by, self.by_cid = rate, uid, cid
        return True

    def hold(self) -> float:
        """Скільки секунд позиція ще стоїть на місці (усі довантажують нове місце), 0 — їде."""
        return round(max(0.0, self.at - time.monotonic()), 3) if self.playing else 0.0

    def act(self, t: str, pos: float, uid: int, seed: bool, cid: int = 0) -> float:
        """Дія глядача play/pause/seek → нова позиція кімнати (її й повертаємо).
        play/pause несуть позицію відправника, а вона буває застаріла (його плеєр ще вантажився або не встиг
        сказати про свою перемотку) — коли в кімнаті є інші, така пауза/старт тягнула б усіх назад. Тож для
        play/pause, що розходяться з кімнатою більш як на 2 с, лишаємо позицію кімнати. Перемотку — завжди."""
        now = time.monotonic()
        cur = self.now_pos()
        if t in ("play", "pause") and len(self.peers) > 1 and abs(pos - cur) > STALE_ACT:
            core.log.info("kino room: %s від %s на %.1fс, кімната на %.1fс — лишаю позицію кімнати",
                          t, W.dirs.name(uid), pos, cur)
            pos = cur
        if t == "play":
            self.playing = True
        elif t == "pause":
            self.playing = False
        self.pos, self.at, self.by, self.by_cid = pos, now, uid, cid
        # роздача: після перемотки всі вантажать нове місце (2–18 с) — позиція стоїть SEEK_HOLD с від перемотки,
        # щоб кімната не «поїхала» без них. Старт після паузи — лише залишок цього вікна (звичайне «далі» не чекає:
        # усі й так стоять на тому самому кадрі). Сам у кімнаті — не чекаємо (нема на кого).
        if t == "seek":
            self.seek_at = now
        if seed and self.playing and t in ("seek", "play") and len(self.peers) > 1:
            self.at = now + max(0.0, SEEK_HOLD - (now - self.seek_at))
        return pos

    def state(self, why: str = "") -> dict:
        here = set(self.peers.values())
        uids = list(dict.fromkeys([*self.peers.values(), *self.away]))
        return {"t": "state", "playing": self.playing, "pos": round(self.now_pos(), 3), "hold": self.hold(), "rate": self.rate,
                "viewers": len(self.peers),
                "by": str(self.by), "cid": self.by_cid,
                "byName": W.dirs.name(self.by) if self.by else "", "why": why,
                "who": [{"id": str(u), "name": W.dirs.name(u), "ava": W.dirs.avatar(u, 32),
                         **({} if u in here else {"away": True})} for u in uids],
                "hist": self.hist[-40:]}

    async def broadcast(self, why: str = "") -> None:
        msg = self.state(why)
        dead = []
        for ws in list(self.peers):
            try:
                await ws.send_json(msg)
            except Exception:  # noqa: BLE001 — з'єднання вже закрите
                dead.append(ws)
        for ws in dead:
            uid = self.peers.pop(ws, None)
            if uid is not None and uid not in self.peers.values():
                self.away[uid] = time.monotonic() + LEAVE_LOST     # відлік до «вийшов» почне його room_session
            self.auto_next_peers.discard(ws)
            self.follow_episode_peers.discard(ws)
            self.rate_peers.discard(ws)
            self.speed_peers.discard(ws)
            self.speed_cids.pop(ws, None)


rooms: dict[tuple, Room] = {}
_away: dict[tuple, dict[int, float]] = {}      # Room.away кімнат: переживає й мить, коли обірвались усі одразу
_away_tasks: set = set()
# Тимчасова вказівка почати нову кімнату з нуля після спільного переходу.
_auto_next_starts: dict[tuple, tuple[float, float, bool]] = {}

# Стан кімнат переживає перезапуск сайту: інакше після кожного оновлення кімната народжувалась
# заново на паузі — у всіх ставала пауза, а телевізор їхав далі сам.
ROOMS_FILE = os.path.join(os.path.dirname(os.path.abspath(core.DB_PATH)), "kino-rooms.json")
ROOMS_TTL = 120          # с: стільки чекаємо, поки всі перепідключаться
_rooms_saved = 0.0


def _rooms_load() -> dict:
    try:
        with open(ROOMS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def rooms_save(force: bool = False, drop: tuple | None = None) -> None:
    """Знімок «грає/пауза + позиція» всіх живих кімнат (не частіше раз на 5 с)."""
    global _rooms_saved
    now = time.monotonic()
    if not force and now - _rooms_saved < 5:
        return
    _rooms_saved = now
    wall = time.time()
    snap = {k: v for k, v in _rooms_load().items() if wall - v.get("wall", 0) < ROOMS_TTL}
    if drop:
        snap.pop(f"{drop[0]}/{drop[1]}", None)
    for (iid, n), r in rooms.items():
        if r.peers:
            snap[f"{iid}/{n}"] = {"playing": r.playing, "pos": round(r.now_pos(), 3), "by": r.by, "wall": wall,
                                  "rate": r.rate, "who": list(dict.fromkeys([*r.peers.values(), *r.away])),
                                  "hist": r.hist[-40:]}
    try:
        tmp = ROOMS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f)
        os.replace(tmp, ROOMS_FILE)
    except OSError:
        pass


def rooms_restore(key: tuple) -> dict | None:
    v = _rooms_load().get(f"{key[0]}/{key[1]}")
    if not v:
        return None
    age = time.time() - v.get("wall", 0)
    if not 0 <= age < ROOMS_TTL:
        return None
    rate = Room.snap_rate(v.get("rate"))
    pos = float(v.get("pos", 0)) + (age * (rate or 1.0) if v.get("playing") else 0.0)
    return {"playing": bool(v.get("playing")), "pos": pos, "by": int(v.get("by") or 0), "rate": rate or 1.0,
            "who": [u for u in v.get("who") or [] if type(u) is int],
            "hist": [h for h in v.get("hist") or [] if isinstance(h, dict)][-40:]}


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
    kino_netlog.hint(uid, client_ip(ws), ws.headers.get("user-agent", ""))     # програма тут називає свою версію
    # Версії фільму з однаковою тривалістю (4K/1080p) — одна кімната: ключ = найменший id групи.
    await room_session(ws, uid, (primary_id(iid, n), n), live=True, solo=ws.query_params.get("solo") == "1")


@app.websocket("/kino/ws/s/{h}/{i:int}")
async def kino_seed_ws(ws: WebSocket, h: str, i: int):
    """Кімната «Разом» для роздачі: програма грає оригінал файлу напряму, пауза й перемотка — спільні."""
    uid = ws.session.get("uid") if "session" in ws.scope else None
    if not uid or not same_origin(ws) or not re.fullmatch(r"[0-9a-f]{40}", h):
        await ws.close(code=4403)
        return
    await W.dirs.refresh(W.guild_id())
    if not kino_ok(uid) or not any(v["i"] == i for v in await seed_videos(h)):
        await ws.close(code=4403)
        return
    await ws.accept()
    kino_netlog.hint(uid, client_ip(ws), ws.headers.get("user-agent", ""))
    await room_session(ws, uid, ("s" + h, i), live=False, solo=ws.query_params.get("solo") == "1")


core.db.c.executescript("""
CREATE TABLE IF NOT EXISTS kino_roomlog(id INTEGER PRIMARY KEY, iid INTEGER, n INTEGER, ts INTEGER, uid INTEGER, t TEXT, pos INTEGER);
CREATE INDEX IF NOT EXISTS kino_roomlog_ep ON kino_roomlog(iid, n, ts);
""")
_roomlog_prune = {"at": 0.0}


def roomlog(iid: int, n: int, uid: int, t: str, pos: float, ts: int = 0) -> None:
    """Журнал кімнати (вкладка «Журнал» на сторінці серії): зайшов/вийшов, старт, пауза, перемотка, «далі».
    Однакові дії тієї ж людини підряд за 15 с (клацає перемотку) — один рядок."""
    now = ts or int(time.time())
    last = core.db.q("SELECT id, uid, t, ts FROM kino_roomlog WHERE iid=? AND n=? ORDER BY id DESC LIMIT 1", (iid, n))
    if last and last[0]["uid"] == uid and last[0]["t"] == t and now - last[0]["ts"] < 15:
        core.db.x("UPDATE kino_roomlog SET ts=?, pos=? WHERE id=?", (now, int(pos), last[0]["id"]))
    else:
        core.db.x("INSERT INTO kino_roomlog(iid, n, ts, uid, t, pos) VALUES(?,?,?,?,?,?)", (iid, n, now, uid, t, int(pos)))
    if time.monotonic() - _roomlog_prune["at"] > 3600:
        _roomlog_prune["at"] = time.monotonic()
        core.db.x("DELETE FROM kino_roomlog WHERE ts < ?", (now - 90 * 86400,))


_cids = itertools.count(1)


_DIAG_KINDS = ("stall", "jump", "nosound", "seek", "hole", "cant", "reconnect")
_DIAG_NUM = r"[0-9]{1,6}(?:\.[0-9])?"
_DIAG_BUF = re.compile(rf"{_DIAG_NUM}-{_DIAG_NUM}(?:\|{_DIAG_NUM}-{_DIAG_NUM}){{0,5}}")
_DIAG_FRAMES = re.compile(r"[0-9]{1,9}/[0-9]{1,9}")
_DIAG_HLS = re.compile(r"[A-Za-z0-9/:.\-]{1,24}")
_DIAG_WHY = re.compile(r"[A-Za-z0-9_\- /]{0,48}")   # пробіл і / — «buf x1/7s»; 48 — довгі назви помилок
_diag_last_http: dict[int, float] = {}


def diag_num(x, lo: float = -99999.0, hi: float = 99999.0) -> float:
    """Число з клієнта: bool, NaN і не-числа дають 0."""
    if isinstance(x, bool) or not isinstance(x, (int, float)) or x != x:
        return 0.0
    try:
        return max(lo, min(float(x), hi))
    except OverflowError:                              # величезне ціле (10**400) не вміщується в float
        return 0.0


def why_text(d) -> str:
    w = d.get("w")
    return w if isinstance(w, str) and _DIAG_WHY.fullmatch(w) else ""


def diag_text(d) -> str | None:
    """Хвіст рядка журналу «kino diag» з даних плеєра. Усе, що не число чи не з білого списку символів, відкидається
    (ні \\n, ні керівних символів у журнал не потрапить); довжина ≤ 200. None — тип невідомий."""
    if not isinstance(d, dict) or d.get("k") not in _DIAG_KINDS:
        return None
    k = d["k"]
    why = why_text(d)
    secs, pos = diag_num(d.get("v")), int(diag_num(d.get("pos"), 0, 86400))
    if k in ("stall", "seek") and "b" in d:           # подія зависання: з буфером і кадрами
        buf = d.get("b")
        buf = buf if isinstance(buf, str) and _DIAG_BUF.fullmatch(buf) else "?"
        out = f"{k} {max(0.0, secs):.1f}с на {pos}с буфер {buf} край={'так' if d.get('e') in (1, True) else 'ні'}"
        fr = d.get("f")
        if isinstance(fr, str) and _DIAG_FRAMES.fullmatch(fr):
            out += f" кадри {fr}"
        hl = d.get("h")
        if isinstance(hl, str) and _DIAG_HLS.fullmatch(hl):
            out += f" hls {hl}"
        rs, ns = d.get("rs"), d.get("ns")
        if type(rs) is int and 0 <= rs <= 4 and type(ns) is int and 0 <= ns <= 3:
            out += f" rs={rs} ns={ns}"
        if why:
            out += f" ({why})"
        return out[:200]
    if k == "reconnect":                              # сторож програми кинув повільне з'єднання: v — запас, w — швидкість
        return f"reconnect буфер {max(0.0, secs):.1f}с ({why}) на {pos}с"[:200]
    if k == "cant":                                   # пристрій не показує відео: v — код помилки Media3
        return f"cant {int(secs)} ({why}) на {pos}с"[:200]
    return f"{k} {secs:+.1f}с ({why}) на {pos}с"[:200]


def diag_log(uid: int, iid, n, ua: str, d) -> bool:
    """Одна діагностика плеєра → журнал і лічильники для щоденного звіту. True — записано."""
    tail = diag_text(d)
    if tail is None:
        return False
    day = f"{dt.datetime.now(core.TZ):%Y-%m-%d}"
    kinds = [d["k"]] + (["seedweb"] if str(d.get("w") or "").startswith("seedweb") else [])
    for kind in kinds:                                 # лічильники для щоденного звіту
        dkey = f"diag:{day}:{kind}"
        core.db.set_meta(dkey, int(core.db.meta(dkey) or 0) + 1)
    dev = "ТВ" if "kinotv" in ua.lower() or "okhttp" in ua.lower() else ("телефон" if "Mobile" in ua else "ПК")
    nick = re.sub(r"[\x00-\x1f\x7f\u2028\u2029]", " ", str(W.dirs.name(uid)))[:32]     # нік — теж у журнал: без переносів рядка
    ver = re.search(r"KinoTV/[0-9]{1,3} v([0-9]{1,4})(?![0-9])", ua)      # версію програми шле з 2.14
    if ver:
        dev += f" v{ver.group(1)}"
    core.log.warning("kino diag k%s/%s %s %s %s", iid, n, nick, dev, tail)
    kino_netlog.diag(uid, iid, n, d["k"], diag_num(d.get("v")), why_text(d), primary_id, ua)
    return True


def room_away(key: tuple, room: Room, uid: int, wait: float, shared: bool) -> None:
    """Людина без жодного з'єднання: лишається у списку ще wait с, далі — «вийшов» усім і в журнал (часом обриву)."""
    until = room.away[uid] = time.monotonic() + wait
    pos, ts = room.now_pos(), int(time.time())

    async def later() -> None:
        await asyncio.sleep(wait)
        if room.away.get(uid) != until:                  # повернулась (або зникла ще раз — тоді діє новий відлік)
            return
        del room.away[uid]
        if shared:
            try:
                roomlog(key[0], key[1], uid, "leave", pos, ts)
            except Exception:  # noqa: BLE001 — журнал не важливіший за оголошення
                core.log.exception("kino room: журнал виходу")
        now_room = rooms.get(key)
        if now_room:
            await now_room.broadcast("leave")
        elif not room.away:
            _away.pop(key, None)
    task = asyncio.create_task(later())
    _away_tasks.add(task)
    task.add_done_callback(_away_tasks.discard)


async def room_session(ws: WebSocket, uid: int, key: tuple, live: bool, solo: bool = False) -> None:
    """Один глядач у кімнаті: стан грає/пауза/позиція — спільний. live — кінозал (бот, реакції), не роздача.
    solo — «Сам(-а)» у програмі: власна кімната поза реєстром rooms, як сайт без кімнати — ні спільних дій,
    ні «Зараз дивляться», ні «Журналу», ні карток бота."""
    iid, n = key
    room = Room() if solo else rooms.get(key)
    if room is None:
        room = rooms[key] = Room(_away.setdefault(key, {}))
    shared = live and not solo
    room.pending += 1
    waiting_hello = True
    cid = next(_cids)                                    # id цього з'єднання: клієнт упізнає по ньому СВОЄ відлуння
    stamps: list[float] = []
    last_diag = 0.0
    seen_log = 0.0
    restarting = joined = False
    code = 1006
    try:
        hello = await asyncio.wait_for(ws.receive_json(), timeout=15)
        room.pending -= 1
        waiting_hello = False
        first = not room.peers
        if first and hello.get("t") == "hello":
            old = None if solo else rooms_restore(key)   # сайт щойно перезапустився — продовжуємо як було
            if old:
                room.playing, room.pos, room.at, room.by = old["playing"], clamp(old["pos"]), time.monotonic(), old["by"]
                room.rate = old.get("rate") or 1.0
                room.hist = old["hist"]
                for u in old.get("who") or []:           # ще перепідключаються — для решти вони не виходили
                    if u not in room.away:
                        room_away(key, room, u, LEAVE_LOST, shared)
                _auto_next_starts.pop(key, None)
            else:
                reserved = None if solo else _auto_next_starts.pop(key, None)
                valid = reserved and reserved[0] > time.monotonic()
                start = reserved[1] if valid else clamp(hello.get("pos"))
                playing = reserved[2] if valid else hello.get("playing") is True
                room.playing, room.pos, room.at, room.by = (playing, start, time.monotonic(), 0)
        came = uid not in room.peers.values() and uid not in room.away   # справді новий, а не після обриву чи другий пристрій
        room.away.pop(uid, None)
        room.peers[ws] = uid
        joined = True
        if hello.get("speed_v1") is True:
            room.speed_peers.add(ws)
            room.speed_cids[ws] = cid
        if hello.get("rate_v1") is True:
            room.rate_peers.add(ws)
        elif live and room.rate != 1.0:                  # старий клієнт не вміє швидкість — повертаємо кімнату на ×1
            room.set_rate(1.0, 0)
        if hello.get("auto_next_v1") is True:
            room.auto_next_peers.add(ws)
            if hello.get("follow_episodes") is True:
                room.follow_episode_peers.add(ws)
        await ws.send_json({"t": "welcome", "cid": cid})
        await room.broadcast("join")
        if room.speed:
            await room.speed.greet(ws, uid)
        rooms_save(force=True)
        if shared:
            kinofun.live_update(iid, n, room, force=True)
            if came:
                roomlog(iid, n, uid, "join", room.now_pos())
        while True:
            d = await ws.receive_json()
            t = d.get("t")
            if t == "ping":
                await ws.send_json({"t": "pong", "c": d.get("c")})
                if shared:
                    kinofun.live_update(iid, n, room)             # «ще дивимось» для бота
                elif not live:
                    await seed_watch_note(iid[1:], n, uid, room)  # роздача: хто дивився і звідки продовжити
                if solo:
                    watching_ping()                               # кімната поза rooms: інакше гальмо торентів її не бачить
                if not live and time.monotonic() - seen_log > 60:
                    seen_log = time.monotonic()
                    seed_seen(iid[1:], n)
                rooms_save()
                continue
            now = time.monotonic()
            if t == "stat":                            # плеєр роздачі: запас наперед і помилки (для «Хто дивиться»)
                kino_netlog.beat(uid, iid, n, ws.headers.get("user-agent", ""), d.get("pl"), primary_id)
                continue
            if t == "diag":                            # плеєр каже: чекав завантаження / стрибав — у журнал
                if now - last_diag > 1.5 and diag_log(uid, iid, n, ws.headers.get("user-agent", ""), d):
                    last_diag = now
                continue
            stamps = [s for s in stamps if now - s < 5] + [now]
            if len(stamps) > 20:                       # хтось клацає як скажений — ігноруємо
                if t == "rate":
                    await ws.send_json(room.state("sync"))
                if t in ("play", "pause", "seek"):     # але кажемо плеєру, що дію відкинуто: він чекає її відлуння
                    await ws.send_json({"t": "drop", "a": t, "cid": cid})
                continue
            if isinstance(t, str) and t.startswith("speed_"):
                await room_speed(room, ws, uid, cid, key, d)
                continue
            if t == "follow_episodes":
                if ws in room.auto_next_peers and d.get("enabled") is True:
                    was = ws in room.follow_episode_peers
                    room.follow_episode_peers.add(ws)
                    lc = room.last_episode_change          # кімната вже пішла далі, поки людина була «сама» — наздоганяємо
                    if not was and lc and lc[:2] != (iid, n) and now - lc[2] < 1800:
                        try:
                            await ws.send_json({"t": "episode_change", "iid": lc[0], "n": lc[1]})
                        except Exception:  # noqa: BLE001
                            pass
                else:
                    room.follow_episode_peers.discard(ws)
            elif t == "episode_change" and live:
                # Ручний перехід дозволений тільки між готовими серіями цього серіалу.
                to_iid, to_n = d.get("iid"), d.get("n")
                if (ws not in room.auto_next_peers or type(to_iid) is not int or type(to_n) is not int
                        or (to_iid, to_n) == (iid, n)):
                    continue
                it = item(iid)
                if not it or it["state"] != "ready" or it["kind"] != "series":
                    continue
                if not any(ep["iid"] == to_iid and ep["n"] == to_n for ep in all_episodes(it)):
                    continue
                target = item(to_iid)
                if not target or target["state"] != "ready" or target["kind"] != "series":
                    continue
                change = (to_iid, to_n)
                if room.last_episode_change and room.last_episode_change[:2] == change and now - room.last_episode_change[2] < 5:
                    continue
                target_key = (primary_id(to_iid, to_n), to_n)
                existing = rooms.get(target_key)
                if not solo and (not existing or not existing.peers) and not rooms_restore(target_key):
                    reserved = _auto_next_starts.get(target_key)
                    if not reserved or reserved[0] <= now:
                        files = meta_of(target).get("files") or []
                        if not any(f.get("n") == to_n for f in files):
                            continue
                        _, _, start = pick_episode(uid, to_iid, files, to_n)
                        _auto_next_starts[target_key] = (now + 60, clamp(start), room.playing)
                room.last_episode_change = (to_iid, to_n, now)
                msg = {"t": "episode_change", "iid": to_iid, "n": to_n}
                for peer in list(room.peers):
                    if peer is ws or peer not in room.follow_episode_peers:
                        continue
                    try:
                        await peer.send_json(msg)
                    except Exception:  # noqa: BLE001
                        pass
            elif t in ("play", "pause", "seek"):
                pos = room.act(t, clamp(d.get("pos")), uid, seed=not live, cid=cid)
                room.hist = (room.hist + [{"t": t, "name": W.dirs.name(uid), "pos": round(pos), "at": int(time.time())}])[-40:]
                if shared:
                    roomlog(iid, n, uid, t, pos)
                await room.broadcast(t)
                rooms_save(force=True)
                if t != "seek":
                    if shared:
                        kinofun.live_update(iid, n, room, force=True)
            elif t == "rate" and live:
                r = room.snap_rate(d.get("rate"))
                if r is not None and not all(p in room.rate_peers for p in room.peers):
                    await ws.send_json({"t": "rate_unsupported"})
                    await ws.send_json(room.state("sync"))
                elif r is None or not room.set_rate(r, uid, cid):
                    await ws.send_json(room.state("sync"))
                else:
                    room.hist = (room.hist + [{"t": "rate", "name": W.dirs.name(uid), "pos": round(room.now_pos()),
                                               "at": int(time.time()), "rate": r}])[-40:]
                    await room.broadcast("rate")
                    rooms_save(force=True)
            elif t == "auto_next" and live:
                if ws not in room.follow_episode_peers:
                    continue
                # Автоматично переносимо кімнату тільки після справжнього завершення серії.
                # Тривалість і наступну серію визначає сервер, а не клієнт.
                it = item(iid)
                if not it or it["state"] != "ready" or it["kind"] != "series":
                    continue
                f = next((f for f in meta_of(it).get("files", []) if f.get("n") == n), None)
                try:
                    dur = float((f or {}).get("duration") or 0)
                except (ValueError, TypeError):
                    continue
                if not (0 < dur < 86400) or not room.playing or room.now_pos() < dur - 3:
                    continue
                # Після перемотки в кінець не приймаємо автоперехід щонайменше 10 секунд.
                if now - room.seek_at < 10 or now - getattr(room, "auto_next_at", -1e9) < 10:
                    continue
                nx = next_episode(it, n)
                if not nx:
                    continue
                target = item(nx[0])
                if not target or target["state"] != "ready" or target["kind"] != "series":
                    continue
                target_key = (primary_id(nx[0], nx[1]), nx[1])
                existing = rooms.get(target_key)
                if not solo and (not existing or not existing.peers) and not rooms_restore(target_key):
                    cutoff = time.monotonic()
                    for k, reserved in list(_auto_next_starts.items()):
                        if reserved[0] <= cutoff:
                            _auto_next_starts.pop(k, None)
                    if target_key not in _auto_next_starts:
                        _auto_next_starts[target_key] = (cutoff + 60, 0.0, True)
                # Позначаємо до першого await: одночасні повідомлення усіх глядачів дадуть один перехід.
                room.auto_next_at = now          # лише повтор <10 с відкидаємо; хтось на старій серії не блокує кімнату назавжди
                room.last_episode_change = (nx[0], nx[1], now)
                msg = {"t": "auto_next", "iid": nx[0], "n": nx[1]}
                if shared:
                    roomlog(iid, n, uid, "next", room.now_pos())
                for peer in list(room.peers):
                    if peer not in room.follow_episode_peers:
                        continue
                    try:
                        await peer.send_json(msg)
                    except Exception:  # noqa: BLE001
                        pass
            elif t == "end" and d.get("a") == "next":
                # Старий клієнт переходить сам, але не має персонального вибору
                # інших глядачів. Не надсилаємо їм застарілу команду.
                if live:
                    if shared:
                        roomlog(iid, n, uid, "next", room.now_pos())
                else:
                    # Плеєр роздач використовує окремий протокол; зберігаємо його поведінку.
                    msg = {"t": "end", "a": "next", "by": str(uid), "name": W.dirs.name(uid)}
                    for peer in list(room.peers):
                        try:
                            await peer.send_json(msg)
                        except Exception:  # noqa: BLE001
                            pass
            elif live and t == "react" and d.get("e") in kinofun.REACTS:
                pos = room.now_pos()
                kinofun.save_react(iid, n, uid, pos, d["e"])
                msg = {"t": "react", "e": d["e"], "by": str(uid), "name": W.dirs.name(uid), "pos": round(pos, 1)}
                for peer in list(room.peers):
                    try:
                        await peer.send_json(msg)
                    except Exception:  # noqa: BLE001
                        pass
    except WebSocketDisconnect as e:
        # 1012 — сайт перезапускається (uvicorn так закриває всі сокети): кімнату пам'ятаємо, «вийшов» не пишемо.
        # Решта — вихід, але оголошуємо його не одразу: див. LEAVE_QUIT / LEAVE_LOST.
        code = e.code
        restarting = code == 1012
    except (asyncio.TimeoutError, ValueError, KeyError, TypeError, RuntimeError):
        pass
    finally:
        if waiting_hello:
            room.pending -= 1
        room.peers.pop(ws, None)
        room.auto_next_peers.discard(ws)
        room.follow_episode_peers.discard(ws)
        room.rate_peers.discard(ws)
        if ws in room.speed_peers:
            room.speed_peers.discard(ws)
            room.speed_cids.pop(ws, None)
        if room.speed:
            await room.speed.left(ws, uid, cid)
        if joined and not solo and not restarting and uid not in room.peers.values():   # інший пристрій ще тут — не вихід
            room_away(key, room, uid, LEAVE_QUIT if code in QUIT_CODES else LEAVE_LOST, shared)
        if room.peers:
            await room.broadcast("leave")              # мертвих отримувачів broadcast теж виписує з кімнати
        # Перевіряємо ПІСЛЯ broadcast: він міг виписати останніх (мертвих) — інакше порожня кімната лишалась би в реєстрі.
        # pending: хтось уже чекає hello на цьому ж об'єкті — кімнату не прибираємо з-під нього.
        if not room.peers and room.pending == 0 and rooms.get(key) is room:
            rooms.pop(key, None)
            if not room.away:
                _away.pop(key, None)
            if not restarting:
                rooms_save(force=True, drop=key)       # усі розійшлись самі — забуваємо
        if shared:
            kinofun.live_update(iid, n, room, force=True)


async def room_speed(room: Room, ws: WebSocket, uid: int, cid: int, key: tuple, d: dict) -> None:
    """«Перевірити швидкість всім»: черга — roomspeed.py, вимір і ліміти — kinospeed.py."""
    if room.speed is None:
        if d.get("t") != "speed_start":
            return

        async def need(iid=None):
            return await room_bitrate(key, iid)
        room.speed = roomspeed.Session(room, kinospeed, W.dirs.name, need)
    await roomspeed.handle(room.speed, ws, uid, cid, d)


async def room_bitrate(key: tuple, iid=None) -> float | None:
    """Скільки Мбіт/с треба на фільм кімнати (із запасом 20 %); None — невідомо, не вгадуємо.
    iid — версія (4K/1080p), яку дивиться саме ця людина; беремо лише з тієї ж групи."""
    first, n = key
    try:
        if isinstance(first, str):                      # роздача: оригінал файлу — розмір і тривалість
            v = next((v for v in await seed_videos(first[1:]) if v["i"] == n), None)
            dur = float((await seedweb.probe(v["path"]))["dur"] or 0) if v else 0
            bps = v["size"] * 8 / dur * 1.2 if v and dur > 0 else 0
        else:
            iid = iid if type(iid) is int and 0 < iid < 2**31 and primary_id(iid, n) == first else first
            it = item(iid)
            f = next((x for x in meta_of(it).get("files", []) if x.get("n") == n), None) if it else None
            bps = real_bandwidth(os.path.join(LIB, f"k{iid}", str(n)), f.get("duration")) if f else 0
    except Exception:  # noqa: BLE001 — без бітрейту перевірка все одно корисна
        core.log.exception("kino room speed: бітрейт %s", key)
        return None
    return round(bps / 1e6, 1) if bps else None


def clamp(v) -> float:
    try:
        return max(0.0, min(float(v), 6 * 3600.0))
    except (TypeError, ValueError):
        return 0.0


# ─── Вхід через ЛС від mon (телефон, телевізор) ─────────────────────────────

_login_rate: list[tuple[float, str]] = []      # (коли, клієнт) — прийняті запити за останні 10 хв
LOGIN_PER_CLIENT, LOGIN_PER_ALL = 8, 60        # за 10 хв: з однієї адреси й загалом (запас від DoS і спаму в ЛС)
LOGIN_NO_BLOCK = 600                           # після «Ні» в ЛС нові запити на цю людину не приймаються
LOGIN_HINT = ("Нічого не прийшло? Перевір нік і дозволь особисті повідомлення від учасників серверу "
              "(Налаштування серверу → Приватність). Після «Ні» нових запитів не буде 10 хвилин.")


def login_client(request: Request) -> str:
    """Ключ ліміту на клієнта; порожньо — не рахуємо окремо. Адресу визначає uvicorn (--proxy-headers):
    X-Forwarded-For він бере лише від 127.0.0.1, тобто від tailscaled, а не від самого клієнта."""
    try:
        a = ipaddress.ip_address(client_ip(request))
    except ValueError:
        return ""
    a = getattr(a, "ipv4_mapped", None) or a
    if a.is_loopback:
        return ""
    if a.version == 6 and not any(a in n for n in TAILNET):
        return str(ipaddress.ip_network(f"{a}/64", strict=False))     # в однієї людини тут мільярди адрес
    return str(a)


def login_stop(head: str, text: str, back: str) -> HTMLResponse:
    return kpage("Зачекай", '<div class="card center-card"><span class="big" aria-hidden="true">⏳</span>'
                 f'<h1>{head}</h1><p>{text}</p><p><a class="btn" href="{back}">Назад</a></p></div>', None, status=429)


async def login_dm_later(uid: int, token: str, code: str, where: str) -> None:
    try:
        if not await send_login_dm(uid, token, code, where):
            core.log.warning("вхід за ніком: mon не зміг надіслати ЛС")
    except Exception:  # noqa: BLE001 — фонова задача: інакше помилка тихо зникне
        core.log.exception("вхід за ніком: ЛС не надіслано")


@app.get("/kino/login", response_class=HTMLResponse)
async def kino_login(request: Request):
    REQ.set(request)                                 # UA ТВ → сторінки входу для пульта
    if request.session.get("uid"):
        return RedirectResponse("/kino")
    try:
        await W.dirs.refresh(W.guild_id())
    except Exception:  # noqa: BLE001 — сторінка входу має відкриватись завжди
        pass
    csrf = request.session.get("kcsrf") or secrets.token_urlsafe(16)
    request.session["kcsrf"] = csrf
    tail = via_tailnet(request)
    err = '<p class="k-err">Такого ніка серед кіноклубу не знайшлось — перевір написання.</p>' \
        if request.query_params.get("e") == "nick" else ""
    # Список ніків підказуємо лише в tailnet: через публічний Funnel імена учасників не світимо.
    opts = "".join(f'<option value="{esc(W.dirs.name(u))}">' for u in kino_people()) if tail else ""
    nick = f"""<form method="post" action="/kino/login" class="k-nick"><input type="hidden" name="csrf" value="{esc(csrf)}">
<input name="nick" required autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="Твій нік у Discord"
 aria-label="Твій нік у Discord"{' list="kpeople"' if tail else ""}><button type="submit">Увійти</button>
{f'<datalist id="kpeople">{opts}</datalist>' if tail else ""}</form>"""
    people = ""
    if tail:
        people = "".join(
            f'<button type="submit" name="uid" value="{u}" class="k-person">{W.avatar_img(u, 48)}<span>{esc(W.dirs.name(u))}</span></button>'
            for u in kino_people())
        people = (f'<p class="muted small">або натисни на себе:</p><form method="post" action="/kino/login" class="k-people">'
                  f'<input type="hidden" name="csrf" value="{esc(csrf)}">{people}</form>')
    note = "" if tail else ('<p class="muted small">⚠️ Tailscale на цьому пристрої вимкнений — увійти можна, '
                            'але відео йтиме повільно.</p>')
    if kinonew.on_tv():
        errt = '<p class="kn-lerr" role="alert">Такого ніка серед кіноклубу не знайшлось — перевір написання.</p>' if err else ""
        return kpage("Вхід у кінозал", kinonew.login_tv(csrf, errt, kino_people() if tail else [], tail), None)
    return kpage("Вхід у кінозал", f"""<div class="card k-login"><h1>Хто дивиться?</h1>
<p class="muted">Введи свій нік — mon надішле тобі в Discord кнопку підтвердження.</p>
{err}{nick}{people}{note}</div>""", None)


LOGIN_BODY_MAX = 4096


@app.post("/kino/login")
async def kino_login_start(request: Request):
    REQ.set(request)                                 # UA ТВ → сторінки входу для пульта
    if not same_origin(request):
        return RedirectResponse("/kino/login", status_code=303)
    body = bytearray()          # ще ніхто не увійшов, а форма крихітна: чужі мегабайти в пам'ять не читаємо
    async for chunk in request.stream():
        body += chunk
        if len(body) > LOGIN_BODY_MAX:
            return RedirectResponse("/kino/login", status_code=303)
    form = {k: v[0] for k, v in parse_qs(body.decode(errors="replace")).items()}
    nxt = "/" if form.get("next") == "/" else "/kino"          # куди після входу: статистика або кінозал
    back = login_back(nxt)
    if not secrets.compare_digest(str(form.get("csrf", "")), request.session.get("kcsrf", "") or "-"):
        return RedirectResponse(back, status_code=303)
    await W.dirs.refresh(W.guild_id())
    tail, ghost = via_tailnet(request), False
    if form.get("nick"):                             # нік (працює і без Tailscale)
        uid = find_member(form["nick"])
        if uid is None:
            want = form["nick"].strip().lstrip("@").casefold()
            if tail or not want:                     # у tailnet список ніків і так видно
                return RedirectResponse(back + "?e=nick", status_code=303)
            # чужим не кажемо, чи є такий нік: далі все як зі справжнім (вигаданий відʼємний id), лише без ЛС
            uid, ghost = -1 - int.from_bytes(hashlib.sha256(want.encode()).digest()[:7], "big"), True
    else:                                            # кнопка з аватаркою — лише в tailnet
        try:
            uid = int(str(form.get("uid", "")))
        except ValueError:
            return RedirectResponse(back, status_code=303)
        if not via_tailnet(request):
            return RedirectResponse(back, status_code=303)
    if uid not in login_people() and not ghost:     # список рахуємо й для вигаданого: однакова робота — однаковий час
        return RedirectResponse(back + "?e=nick", status_code=303)
    now = time.time()
    _login_rate[:] = [(t, c) for t, c in _login_rate if now - t < 600]
    recent = core.db.q("SELECT 1 FROM kino_login WHERE uid=? AND ts>?", (uid, int(now) - 60))
    mine = request.session.get("klogin")                 # вже чекаємо цей запит (повернувся «Назад» і натиснув ще раз) —
    if recent and mine:                                   # не лякати «зачекай», а повернути на сторінку очікування:
        r0 = core.db.q("SELECT state, uid FROM kino_login WHERE token=?", (mine,))   # якщо вже підтвердив у ЛС — увійде
        if r0 and r0[0]["uid"] == uid and r0[0]["state"] in (("pending", "ok") if tail else ("pending", "ok", "no")):
            return RedirectResponse("/kino/login/wait", status_code=303)
    client = login_client(request)
    if client and sum(c == client for _, c in _login_rate) >= LOGIN_PER_CLIENT:
        return login_stop("Забагато спроб", "Із цієї мережі надто часто намагаються увійти. Спробуй за кілька хвилин.", back)
    if len(_login_rate) >= LOGIN_PER_ALL:
        return login_stop("Зачекай трохи", "Зараз надто багато спроб входу. Спробуй за кілька хвилин.", back)
    blocked = int(core.db.meta(f"kino_login_no:{uid}") or 0) > now - LOGIN_NO_BLOCK     # ставить кнопка «Ні» (bot.py)
    if blocked and tail:
        return login_stop("Вхід відхилено", "У Discord нещодавно натиснули «Ні». Після цього нових запитів не буде 10 хвилин.", back)
    if recent:
        return login_stop("Запит уже надіслано", "Глянь ЛС від mon або спробуй за хвилину.", back)
    _login_rate.append((now, client))
    token = secrets.token_urlsafe(18)
    code = f"{secrets.choice(list(LOGIN_EMOJI.replace(chr(0xFE0F), '')))} {secrets.randbelow(90) + 10}"
    core.db.x("DELETE FROM kino_login WHERE ts<?", (int(now) - 3600,))
    core.db.x("INSERT INTO kino_login(token, uid, code, ts, state, ip) VALUES(?,?,?,?,?,?)",
              (token, uid, code, int(now), "pending", client_ip(request)))
    where = "сайт статистики" if nxt == "/" else "кінозал"
    if not tail:     # чужим — та сама відповідь для будь-якого ніка: ЛС у фоні, щоб ні затримка, ні помилка нічого не видали
        if not ghost and not blocked:
            spawn(login_dm_later(uid, token, code, where))
    elif not await send_login_dm(uid, token, code, where):
        core.db.x("DELETE FROM kino_login WHERE token=?", (token,))
        return kpage("Не вийшло", '<div class="card center-card"><span class="big" aria-hidden="true">📭</span>'
                     '<h1>mon не зміг написати тобі в ЛС</h1><p>Дозволь особисті повідомлення від учасників серверу '
                     '(Налаштування серверу → Приватність) і спробуй ще раз.</p>'
                     f'<p><a class="btn" href="{back}">Назад</a></p></div>', None, status=502)
    request.session["klogin"] = token
    request.session["knext"] = nxt
    request.session["knick"] = str(form.get("nick", "")).strip()[:100]     # для «Надіслати ще раз»: те, що набрано
    return RedirectResponse("/kino/login/wait", status_code=303)


def find_member(nick: str) -> int | None:
    """Учасник кіноклубу за ніком на сервері, глобальним іменем чи логіном Discord (без урахування регістру)."""
    want = nick.strip().lstrip("@").casefold()
    if not want:
        return None
    for u in login_people():
        m = W.dirs.members.get(u) or {}
        if want in {W.dirs.name(u).casefold(), str(m.get("name", "")).casefold(), str(m.get("user", "")).casefold()}:
            return u
    return None


async def send_login_dm(uid: int, token: str, code: str, where: str = "кінозал") -> bool:
    h = {"Authorization": f"Bot {core.TOKEN}"}
    try:
        async with httpx.AsyncClient(timeout=10, headers=h) as c:
            ch = (await c.post(f"{W.API}/users/@me/channels", json={"recipient_id": str(uid)})).json()
            if "id" not in ch:
                return False
            r = await c.post(f"{W.API}/channels/{ch['id']}/messages", json={
                "content": (f"🍿 Хтось входить на **{where}** під твоїм іменем.\nКод на екрані: **{code}**\n"
                            "-# Якщо це не ти — тисни «Ні»: ніхто не увійде, а нових запитів не буде 10 хвилин."),
                "components": [{"type": 1, "components": [
                    {"type": 2, "style": 3, "label": "Так, це я", "emoji": {"name": "✅"},
                     "custom_id": f"kinologin:ok:{token}"},
                    {"type": 2, "style": 4, "label": "Ні", "custom_id": f"kinologin:no:{token}"}]}]})
            return r.status_code == 200
    except httpx.HTTPError:
        return False


@app.get("/kino/login/wait", response_class=HTMLResponse)
async def kino_login_wait(request: Request):
    REQ.set(request)                                 # UA ТВ → сторінки входу для пульта
    token = request.session.get("klogin")
    r = core.db.q("SELECT * FROM kino_login WHERE token=?", (token or "",))
    if not r:
        return RedirectResponse("/kino/login")
    r = r[0]
    public = not via_tailnet(request)
    hint = LOGIN_HINT if public else ""
    if public and r["state"] == "no":        # чужим «Ні» не показуємо: інакше видно, що нік справжній
        r = {**dict(r), "state": "pending"}
    if kinonew.on_tv():
        return kpage("Підтверди вхід", kinonew.wait_tv(r, login_back(request.session.get("knext", "/kino")),
                                                       request.session.get("knick") or W.dirs.name(int(r["uid"])),
                                                       csrf_token(request), LOGIN_TTL, hint), None)
    if r["state"] == "no" or r["state"] == "pending" and time.time() - r["ts"] > LOGIN_TTL:
        # без id="kwait": інакше kino.js перевіряє, бачить «кінець» і перезавантажує цю саму сторінку без кінця
        return kpage("Підтверди вхід", f"""<div class="card center-card"><span class="big" aria-hidden="true">⌛</span>
<h1>{"Вхід відхилено в Discord" if r["state"] == "no" else "Час вийшов"}</h1>
{"<p>Нових запитів не буде 10 хвилин.</p>" if r["state"] == "no" else ""}
{f'<p class="muted small">{hint}</p>' if hint else ""}
<p><a class="btn" href="{login_back(request.session.get("knext", "/kino"))}">{"Назад" if r["state"] == "no" else "Спробувати ще раз"}</a></p></div>""", None)
    return kpage("Підтверди вхід", f"""<div class="card center-card k-wait" id="kwait">
<span class="big" aria-hidden="true">📨</span><h1>Глянь ЛС від mon</h1>
<p>Натисни «Так, це я» в Discord. Код має збігатися:</p>
<p class="k-code">{esc(r["code"])}</p>
<p class="muted small" id="kwaitmsg">Чекаю підтвердження…</p>
{f'<p class="muted small">{hint}</p>' if hint else ""}
<p><a href="{login_back(request.session.get("knext", "/kino"))}">Скасувати</a></p></div>""", None)


@app.get("/kino/login/check")
async def kino_login_check(request: Request):
    token = request.session.get("klogin")
    r = core.db.q("SELECT * FROM kino_login WHERE token=?", (token or "",))
    if not r:
        return JSONResponse({"state": "expired"})
    r = r[0]
    state = r["state"]
    if state == "no" and not via_tailnet(request):   # як у ніка, якого нема: чекаємо, потім «час вийшов»
        state = "pending"
    if state == "pending" and time.time() - r["ts"] > LOGIN_TTL:
        return JSONResponse({"state": "expired"})
    if state == "ok":
        core.db.x("UPDATE kino_login SET state='used' WHERE token=?", (token,))
        nxt = "/" if request.session.get("knext") == "/" else "/kino"
        request.session.clear()
        request.session["uid"] = int(r["uid"])
        W._access.pop(int(r["uid"]), None)
        return JSONResponse({"state": "ok", "next": nxt})
    return JSONResponse({"state": state if state in ("pending", "no") else "expired"})


# ─── Керування: додати посиланням, пошук на Толоці, вибір серій, видалення ──

_tasks: set[asyncio.Task] = set()
_found: dict[str, tuple[float, int, "kino.Release"]] = {}      # токен результату пошуку → роздача
STATE_UA = {"meta": "⏳ беру список файлів", "choosing": "📺 чекає вибору серій", "downloading": "⬇️ качається",
            "processing": "🔧 готую до перегляду", "ready": "✅ готово", "error": "❌ помилка", "removed": "🗑️ видалено"}


def csrf_token(request: Request) -> str:
    tok = request.session.get("kcsrf") or secrets.token_urlsafe(16)
    request.session["kcsrf"] = tok
    return tok


async def post_form(request: Request) -> dict | None:
    """Поля форми (і списки для однакових імен) або None, якщо форма чужа (CSRF)."""
    if not same_origin(request):
        return None
    raw = parse_qs((await request.body()).decode(errors="replace")[:20000])
    if not secrets.compare_digest((raw.get("csrf") or [""])[0], request.session.get("kcsrf", "") or "-"):
        return None
    return raw


def flash(request: Request, text: str) -> None:
    request.session["kflash"] = text[:300]


def take_flash(request: Request) -> str:
    t = request.session.pop("kflash", "")
    return f'<div class="k-note">{esc(t)}</div>' if t else ""


def spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


@app.get("/kino/manage", response_class=HTMLResponse)
async def kino_manage(request: Request, q: str = ""):
    user, deny = await kgate(request)
    if deny:
        return deny
    if kinonew.on_tv():
        return await kinonew.manage_tv(request, user, q)
    tok = csrf_token(request)
    gid = W.guild_id()
    parts = ['<div class="kn-manage">', kinonew._head("Додати й керувати", "Пошук і стан завантажень"),
             '<div class="kn-manage-links"><a class="kn-btn" href="/kino/fav">Мій список</a>'
             '<a class="kn-btn" href="/kino/rating">Статистика роздач</a></div>', take_flash(request)]
    q = q.strip()[:500]
    res_html = ""
    pasted = kino_engine.find_link(q) if q else None
    if pasted:                                   # посилання замість назви — одна кнопка «Качати»
        res_html = (f'<div class="k-rel"><div><b>Посилання на роздачу</b><span class="muted small">{esc(pasted[:120])}</span></div>'
                    f'<form method="post" action="/kino/manage/add" class="k-get"><input type="hidden" name="csrf" value="{esc(tok)}">'
                    f'<input type="hidden" name="link" value="{esc(pasted)}"><button type="submit">{kinonew.bico("dl")}Качати</button></form></div>')
        q = ""
    q = q[:100]
    if q:
        try:
            rels = await search_releases(q)
            if kino_limited(user["id"]):            # Кінолох бачить лише те, що може взяти
                rels = [r for r in rels if r.series or r.size <= W.KINOLOH_GB * 2**30]
        except (kino.KinoError, httpx.HTTPError, ValueError) as e:
            rels, res_html = [], f'<p class="k-err">Пошук не вдався: {esc(str(e))}</p>'
        async with httpx.AsyncClient() as c:          # озвучки (студії) з опису роздач на Толоці
            await kino.fetch_voices(rels, c, 15)
        prioritize_uk_dubbing(rels)
        now = time.time()
        for k in [k for k, v in _found.items() if now - v[0] > 3600]:
            _found.pop(k, None)
        rows = []
        for i, r in enumerate(rels[:25]):
            k = secrets.token_urlsafe(9)
            _found[k] = (now, user["id"], r)
            tags = ("".join(f'<span class="k-q">{esc(t)}</span>' for t in kino.tags_for(r))
                    + ('<span class="k-q k-best">⭐ найкраще</span>' if i == 0 else ""))
            seeds = ("k-seed dead" if r.seeders == 0 else "k-seed low" if r.seeders < 5 else "k-seed")
            seed_t = "мертва роздача — не скачається" if r.seeders == 0 else f"{r.seeders} сідів"
            tl = ""
            if r.details.startswith(("https://toloka.to/", "http://toloka.to/")):
                tl = (f'<a class="k-tl" href="{esc(r.details)}" target="_blank" rel="noopener noreferrer" '
                      f'title="Відкриється, лише якщо ти залогінений на toloka.to">🔗 На Толоці</a>')
            vt = kino.voices_text(r.voices)
            rows.append(f'<li class="k-rel"><div><b>{esc(r.title)}</b><span class="k-tags">{tags}</span>'
                        + (f'<span class="k-voices">🎙 {esc(vt)}</span>' if vt else "")
                        + f'<span class="muted small">{kino.gb(r.size)} · <span class="{seeds}">{seed_t}</span></span></div>'
                        f'<div class="k-acts">{tl}<form method="post" action="/kino/manage/add" class="k-get">'
                        f'<input type="hidden" name="csrf" value="{esc(tok)}">'
                        f'<input type="hidden" name="pick" value="{k}"><button type="submit">Качати</button></form></div></li>')
        if rows:
            res_html = f'<ul class="k-rels">{"".join(rows)}</ul>'
        elif not res_html:
            res_html = '<p class="muted">На Толоці нічого підходящого. Спробуй англійську назву.</p>'
    parts.append(f"""<section class="card kn-manage-search"><h2>Знайти або додати</h2>
<p class="kn-manage-intro">Введи назву фільму чи серіалу або встав посилання на роздачу.</p>
<form method="get" action="/kino/manage" class="k-form k-find"><input class="k-in" name="q" value="{esc(q)}" required
 placeholder="Назва або посилання" aria-label="Назва фільму чи серіалу або посилання на роздачу">
<button type="submit">Шукати</button></form>
<details class="kn-manage-help"><summary>Як додати фільм або серіал</summary><div class="k-help muted small">
<p><b>Назва</b> (українською чи англійською) — шукаю на <a href="https://toloka.to/" target="_blank" rel="noopener noreferrer">Толоці</a>,
українському торент-трекері: там фільми й серіали з українською озвучкою. Вибираєш роздачу зі списку й тиснеш «Качати».
Ще нема з українською — знайди фільм у «Пошуку», відкрий його сторінку й натисни «Повідомити, коли зʼявиться».</p>
<p><b>Посилання</b> — якщо знайшов(-ла) роздачу сам(-а): сторінка на Толоці (<code>toloka.to/t123456</code>),
<code>magnet:?…</code> або посилання на <code>.torrent</code>.</p>
<p>Фільм качається одразу. Серіал — спершу вибираєш сезони й серії (за раз до {limit_gb(user['id']):g} ГБ).
3D не беремо. 4K можна, але з попередженням: він довго качається і в браузері чи на слабкому телевізорі може гальмувати. Як качається й роздається — на сторінці
<a href="/kino/rating">📊 Статистика роздач</a>.</p>
{('<p>⭐ у списку — найкраще для перегляду: 1080p, з українською, багато сідів. 🔗 «На Толоці» — опис роздачі, '
   'скріншоти й коментарі (відкриється, якщо ти залогінений(-а) на toloka.to).</p>' if q else "")}
</div></details>{res_html}</section>""")

    items = core.db.q("SELECT * FROM kino_items WHERE guild_id=? AND state!='removed' ORDER BY id DESC LIMIT 60", (gid,))
    try:
        d = await kino_engine.disk()
        used = d["downloads"] + d["library"]
        pct = min(100, int(100 * used / (kino.LIMIT_GB * 2**30)))
        disk = (f'<p class="muted small">Зайнято {kino.gb(used)} з {kino.LIMIT_GB:.0f} ГБ · '
                f'<a href="/kino/space">Звільнити місце</a></p><span class="bar"><i class="w{pct}"></i></span>')
    except (kino.KinoError, httpx.HTTPError, KeyError):
        disk = ""
    rows = []
    for it in items:
        st, pct, show = item_status(it)
        pk = pause_kind(it)
        pt = f' title="{esc(PAUSE_TEXT[pk][1])}"' if pk else ""
        act = f'<a class="k-btn" href="/kino/manage/{it["id"]}">Відкрити</a>'
        if it["state"] == "ready":
            act = f'<a class="k-btn" href="/kino/{it["id"]}?exact=1">{kinonew.bico("play")}Дивитись</a>'   # рядок = конкретна версія
        bar = bar_html(it, pct, " k-pbar", not show)
        rows.append(f'<li class="k-item" data-id="{it["id"]}" data-state="{esc(it["state"])}"><div><b>{esc(it["title"])}</b>'
                    f'<span class="muted small"><span class="k-st"{pt}>{esc(st)}</span> · {kino.gb(it["size"] or 0)} · '
                    f'{esc(W.dirs.name(it["added_by"]))}</span>{bar}</div>'
                    f'<div class="k-acts">{act}<form method="post" action="/kino/manage/{it["id"]}/delete" class="k-del">'
                    f'<input type="hidden" name="csrf" value="{esc(tok)}"><button type="submit" class="k-x" '
                    f'aria-label="Видалити {esc(it["title"])}">{kinonew.bico("trash", "")}</button></form></div></li>')
    parts.append(f'<section class="card kn-manage-list"><h2>Усе в кінозалі</h2>{disk}'
                 f'<ul class="k-items" id="kitems">{"".join(rows) or "<li class=muted>Поки порожньо.</li>"}</ul></section></div>')
    return kpage("Керування кінозалом", "".join(parts), user)   # стан оновлює kino.js кожні 5 с


ACTIVE_UA = ("meta", "downloading", "processing")

PROCESS_STAGE_UA = {
    "queued": "Чекає в черзі на обробку",
    "probing": "Перевіряю відео й доріжки",
    "video": "Готую відео до перегляду",
    "subtitles": "Обробляю субтитри",
    "intro": "Шукаю початкову заставку",
    "outro": "Шукаю кінцеві титри",
}


def _auto_paused(it) -> bool:
    """Торент зупинили ми (автопауза): статус не залежить від того, коли бот востаннє опитав qBittorrent."""
    h = it["hash"] if "hash" in it.keys() else None
    if not h:
        return False
    try:
        return h in json.loads(core.db.meta(AUTO_KEY) or "[]")
    except ValueError:
        return False


PAUSE_TEXT = kino.PAUSE_TEXT      # вид паузи → (коротко в рядку, повне пояснення); спільне з bot.py


def pause_kind(it) -> str | None:
    """Чому цей запис на паузі, саме ДЛЯ ЗАПИСУ: auto — його зупинила автопауза; hold — він у списку зупинених,
    а роздачі вимкнено вручну (автопаузу вже ніхто не зніме); qbit — пауза поза нашим списком (speed=-1 від бота)."""
    if it["state"] != "downloading":
        return None
    if _auto_paused(it):
        return "hold" if core.db.meta(HOLD_KEY) == "1" else "auto"
    if "speed" in it.keys() and (it["speed"] or 0) < 0:
        return "qbit"
    return None


def item_status(it) -> tuple[str, int, bool]:
    """→ (текст статусу, відсоток, чи показувати смужку) — однаково для сторінки і живого оновлення."""
    pct = int(100 * (it["pct"] or 0))
    st = STATE_UA.get(it["state"], it["state"])
    stage = it["stage"] if "stage" in it.keys() else None
    if it["state"] == "processing":
        st = PROCESS_STAGE_UA.get(stage, "🔧 Готую до перегляду")
    bar = it["state"] == "downloading" or (it["state"] == "processing" and stage != "queued")
    if bar:
        st += f" {pct}%"
    if it["state"] == "processing" and (it["eta"] or 0) > 0:          # оцінка воркера; 0 — ще невідомо
        st += f" · ще ~{core.fmt_dur(max(it['eta'], 60))}"
    pk = pause_kind(it)
    if pk:                                                           # без emoji: ⏸ є не в усіх шрифтах Android/TV
        st = f"На паузі {pct}% · {PAUSE_TEXT[pk][0]}"
    elif it["state"] == "downloading":
        if it["speed"]:
            st += f" · {it['speed'] / 2**20:.1f} МБ/с".replace(".", ",")
        if 0 < (it["eta"] or 0) < 8640000:
            st += f" · ще ~{core.fmt_dur(max(it['eta'], 60))}"
        elif not it["speed"]:
            st += " · чекаю сідів…"
    if it["state"] == "error" and it["error"]:
        st += f": {it['error']}"
    return st, pct, bar


def bar_html(it, pct: int, extra: str = "", hidden: bool = False) -> str:
    """Смужка прогресу; на паузі — з класом paused (сіра, без руху)."""
    paused = " paused" if pause_kind(it) else ""
    return f'<span class="bar{extra}{paused}"{" hidden" if hidden else ""}><i class="w{pct}"></i></span>'


@app.get("/kino/api/progress")
async def kino_progress(request: Request):
    """Стан записів для живого оновлення сторінки керування (без перезавантаження)."""
    if not request.session.get("uid") or not kino_ok(int(request.session["uid"])):
        return JSONResponse({"items": []}, status_code=401)
    out = []
    for it in core.db.q("SELECT * FROM kino_items WHERE guild_id=? AND state!='removed' ORDER BY id DESC LIMIT 60",
                        (W.guild_id(),)):
        text, pct, bar = item_status(it)
        pk = pause_kind(it)
        out.append({"id": it["id"], "state": it["state"], "text": text, "pct": pct, "bar": bar, "paused": bool(pk),
                    "title": PAUSE_TEXT[pk][1] if pk else ""})
    return JSONResponse({"items": out}, headers={"Cache-Control": "no-store"})


QB_STATE = {"downloading": "⬇️ качається", "stalledDL": "⏳ чекає сідів", "metaDL": "⏳ метадані", "forcedDL": "⬇️ качається",
            "pausedDL": "⏸ на паузі", "stoppedDL": "⏸ на паузі", "uploading": "⬆️ роздається", "stalledUP": "🌱 на роздачі",
            "forcedUP": "⬆️ роздається", "pausedUP": "✅ скачано", "stoppedUP": "✅ скачано", "queuedDL": "🕒 у черзі",
            "queuedUP": "🕒 у черзі", "checkingDL": "🔍 перевірка", "checkingUP": "🔍 перевірка", "error": "❌ помилка",
            "missingFiles": "❌ немає файлів", "moving": "📦 переносить"}


_UNITS_UA = {"B": "Б", "KB": "КБ", "MB": "МБ", "GB": "ГБ", "TB": "ТБ", "KIB": "КіБ", "MIB": "МіБ", "GIB": "ГіБ", "TIB": "ТіБ"}


def ua_size(t: str) -> str:
    """«587.48 GB» (так віддає Толока) → «587,5 ГБ»: ті самі одиниці й кома, що й у блоці qBittorrent."""
    def one(m):
        num = float(m.group(1).replace(",", "").replace(" ", ""))
        if m.group(2).upper() == "B":
            return f"{num:.0f} Б"
        return f"{num:.1f}".replace(".", ",") + " " + _UNITS_UA.get(m.group(2).upper(), m.group(2))
    return re.sub(r"(\d[\d ,]*(?:\.\d+)?)\s*([KMGT]i?B|B)(?![A-Za-z])", one, t or "")


def speed(b: float) -> str:
    return f"{b / 2**20:.1f} МБ/с".replace(".", ",") if b >= 2**20 else f"{b / 1024:.0f} КБ/с"


@app.get("/kino/torrents")
async def kino_torrents(request: Request):
    """Стара адреса: «Торенти» тепер частина сторінки «Роздачі» (вхід перевіряє вже вона)."""
    q = request.url.query
    return RedirectResponse("/kino/rating" + (f"?{q}" if q else ""), status_code=303)


def seed_low_warning(s: dict | None, tl: dict) -> str:
    """⚠️ Роздаємо набагато менше, ніж качаємо — за рейтингом Толоки, а коли його нема, за лічильниками qBittorrent."""
    if s is None:
        return ""
    dl, ul = s.get("alltime_dl") or 0, s.get("alltime_ul") or 0
    ratio = ul / dl if dl else 0
    try:
        tl_ratio = float((tl.get("ratio") or "").split()[0].replace(",", "."))
    except (ValueError, IndexError):
        tl_ratio = None
    if not ((tl_ratio is not None and tl_ratio < 0.5) or (tl_ratio is None and "error" in tl and ratio < 0.5 and dl > 5 * 2**30)):
        return ""
    return ('<div class="k-note">⚠️ Роздаємо набагато менше, ніж качаємо. Толока стежить за рейтингом: '
            'якщо він впаде надто низько, акаунт можуть обмежити. Допомагає тримати скачане на роздачі '
            'і відкрити порт для qBittorrent (зараз до нас майже ніхто не може підключитись).</div>')


async def tech_details(request: Request, user: dict, s: dict | None, ts: list, tl: dict, how: bool = True) -> str:
    """«Технічні деталі» сторінки «Роздачі»: керування роздачею, qBittorrent, усі торенти.
    s — server_state qBittorrent (None — не відповів), tl — відповідь воркера про акаунт (або {"error": …});
    самі цифри Толоки вгорі сторінки (kinonew._rtoloka), тут лише причина, чому вона не відповіла."""
    app_, tv_ = kinonew.app_ua(request)                  # у програмі на телефоні вже є своя «← Назад» (kino.js) — другої не треба
    st = seeds_state()
    if s is None:
        dot, txt = "warn", "qBittorrent не відповідає"
    else:
        dot, txt = ("on" if st == "on" else "warn"), SEED_STATE_TXT[st]
    back = "" if app_ and not tv_ else '<a class="kn-how" href="/kino/manage">← Керування</a>'
    parts = [f'<div class="kn-bar"><span class="kn-st {dot}" title="{esc(SEED_STATE_WHY[st])}">{esc(txt)}</span>'
             f'<span class="kn-grow"></span>{back}{SEED_HOW if how else ""}{hold_switch(request, user, "rating")}</div>']
    if s is None:
        parts.append('<p class="k-err">qBittorrent зараз не відповідає. Спробуй за кілька хвилин.</p>')
    if s is not None:
        dl, ul = s.get("alltime_dl") or 0, s.get("alltime_ul") or 0
        ratio = ul / dl if dl else 0
        cls = "bad" if ratio < 0.3 else "warn" if ratio < 1 else "good"
        up_pct = round(100 * ul / (ul + dl)) if ul + dl else 50
        upv, dnv = s.get("up_info_speed") or 0, s.get("dl_info_speed") or 0
        conns = s.get("total_peer_connections") or 0
        live = (f'<span class="kt-up">↑ {speed(upv)}</span>' + (f' · <span>↓ {speed(dnv)}</span>' if dnv else "")
                + f' · {conns} з\'єднань')
        parts.append(
            '<section class="kt-hero" aria-label="Скачано і роздано"><div class="kt-big">'
            f'<span class="kt-lbl">Співвідношення qBittorrent (за весь час)</span><b class="k-ratio {cls}">{f"{ratio:.2f}".replace(".", ",")}</b>'
            '<span class="kt-cap">роздано / скачано, лічильник qBittorrent</span></div>'
            '<div class="kt-split"><div class="kt-sides"><span><b>Роздали</b> '
            f'{kino.gb(ul)}</span><span><b>Скачали</b> {kino.gb(dl)}</span></div>'
            f'<div class="kt-two" aria-hidden="true"><i class="kt-u w{up_pct}"></i></div>'
            f'<p class="kt-live">{live}</p>'
            f'<p class="kt-sub">цього запуску: роздали {kino.gb(s.get("up_info_data") or 0)}, '
            f'скачали {kino.gb(s.get("dl_info_data") or 0)}</p></div></section>')
    if "error" in tl:
        if tl["error"] == "login":
            why = "Сесія на Толоці злетіла — перезайди в Jackett."
        else:
            core.log.warning("kino rating: рейтинг Толоки не взято: %s", tl["error"])
            why = "Толока зараз не відповідає. Спробуй за кілька хвилин."
        parts.append(f'<section class="card"><h2>Акаунт на Толоці</h2><p class="muted">{esc(why)}</p></section>')
    parts.append('<p class="kn-hint">Тут співвідношення рахує наш qBittorrent, а рейтинг на Толоці вгорі — сама Толока '
                 '(ще й додає бонус за те, що роздаємо). Тому цифри різні.</p>')
    if ts:
        tv = kinonew.on_tv()
        peak = max((t.get("uploaded") or 0) for t in ts) or 1
        posters: dict[str, str] = {}                     # хеш → постер: із записів кінозалу й з автороздач (TMDB/Толока)
        for r in core.db.q("SELECT hash, poster FROM kino_items WHERE state NOT IN ('removed','error') AND hash IS NOT NULL"):
            posters[r["hash"]] = r["poster"] or ""
        try:
            for x in await kinonew.seeds():
                posters.setdefault(x["hash"], seed_item(x)[0].get("poster") or "")
        except Exception:  # noqa: BLE001 — без постерів рядки лишаються робочими
            pass

        def poster(h: str, cls: str) -> str:
            p = posters.get(h) or ""
            return (f'<img class="{cls}" src="{esc(p)}" alt="" loading="lazy" decoding="async">'
                    if kino_engine.poster_src(p) else f'<span class="{cls} k-tp0"></span>')
        top = sorted(ts, key=lambda t: -(t.get("uploaded") or 0))[:5]
        if top and (top[0].get("uploaded") or 0) > 0:
            cards = "".join(
                f'<li class="kt-top" title="{esc(t.get("name", "?"))}" aria-label="{esc(t.get("name", "?"))}: '
                f'роздано {kino.gb(t.get("uploaded") or 0)}"{" tabindex=0" if tv else ""}>{poster(t.get("hash", ""), "kt-pos")}'
                f'<b>{kino.gb(t.get("uploaded") or 0)}</b><span>{esc(t.get("name", "?"))}</span></li>'
                for t in top if (t.get("uploaded") or 0) > 0)
            parts.append(f'<section class="card"><h2>Найбільше роздали за весь час (усі торенти)</h2><ul class="kt-tops">{cards}</ul></section>')
        rows = []
        for t in sorted(ts, key=lambda t: -(t.get("added_on") or 0)):
            auto = ' <span class="k-q" title="Автороздача: популярне з Толоки, сам прибереться">авто</span>' \
                if kino_engine.SEED_TAG in (t.get("tags") or "").split(", ") else ""
            stt = QB_STATE.get(t.get("state", ""), t.get("state", ""))
            stt = stt.split(" ", 1)[1] if " " in stt and not stt[0].isalnum() else stt
            upv = t.get("upspeed") or 0
            meta = [stt, f'↓ {kino.gb(t.get("downloaded") or 0)}',
                    f'сіди {t.get("num_seeds", 0)} · лічери {t.get("num_leechs", 0)}']
            if upv:
                meta.append(f"↑ {speed(upv)}")
            rows.append(
                f'<li class="kt-row"{" tabindex=0" if tv else ""}>{poster(t.get("hash", ""), "k-tp")}'
                f'<div class="kt-main"><b>{esc(t.get("name", "?"))}{auto}</b><span>{esc(" · ".join(meta))}</span></div>'
                f'<div class="kt-up2"><b>{kino.gb(t.get("uploaded") or 0)}</b>{W.bar(t.get("uploaded") or 0, peak)}'
                f'<span>рейтинг {rat_ua(t.get("ratio"))}</span></div></li>')
        parts.append(f'<section class="card"><h2>Усі роздачі</h2><ul class="kt-rows">{"".join(rows)}</ul></section>')
    return ('<details class="kn-tech" id="tech"><summary>Технічні деталі</summary>'
            f'<div class="kn-techb">{"".join(parts)}</div></details>')


async def find_src(it) -> tuple[str | None, list]:
    """Для старих записів: сторінка роздачі на Толоці за назвою (точний збіг) і озвучки з неї."""
    rel = re.sub(r"\s*\(S\d+\)\s*$", "", it["release"] or "").strip()
    if not rel:
        return None, []
    async with httpx.AsyncClient() as c:
        q = kino_engine.guess_title(rel)[0]
        for r in await kino.search(q, c):
            t = kino.toloka_id(r.details)
            if t and (r.title == rel or r.title.startswith(rel[:60])):
                try:
                    d = await kino.worker("POST", "/toloka_info", c, json={"t": t})
                    return f"https://toloka.to/t{t}", d.get("voices") or []
                except kino.KinoError:
                    return f"https://toloka.to/t{t}", []
    return None, []


@app.post("/kino/{iid:int}/auto")
async def kino_auto_toggle(request: Request, iid: int):
    user, deny = await kgate(request)
    if deny:
        return deny
    if kino_limited(user["id"]):
        flash(request, NO_AUTO)
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    form = await post_form(request)
    it = item(iid)
    if form is None or not it or it["kind"] != "series":
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    items = kino_engine.group_items(core.db, it, states=kino_auto_state.LIBRARY_STATES)
    gk = kino_engine.group_key(it)
    core.db.x("UPDATE kino_items SET auto_new=0 WHERE guild_id=? AND (grp=? OR (grp IS NULL AND hash=?))",
              (it["guild_id"], gk, gk))
    if (form.get("on") or ["0"])[0] == "1":
        last = items[-1]                               # перевіряємо найновіший запис серіалу
        src, voices = last["src"], None
        if not src:
            try:
                src, voices = await find_src(last)
            except (kino.KinoError, httpx.HTTPError, ValueError):
                src = None
        if not src:
            flash(request, "😕 Не знайшов цю роздачу на Толоці — автоскачування не ввімкнулось. "
                           "Додай серіал заново з пошуку, тоді галочка буде.")
        else:
            core.db.x("UPDATE kino_items SET auto_new=1, src=?" + (", voices=?" if voices else "") + " WHERE id=?",
                      (src, json.dumps(voices, ensure_ascii=False), last["id"]) if voices else (src, last["id"]))
            flash(request, "🔁 Готово: нові серії бот докачає сам (перевіряє раз на 2 години).")
    else:
        flash(request, "Автоскачування нових серій вимкнено.")
    kino_auto_state.clear_refused(core.db, [x["id"] for x in items])
    return RedirectResponse(f"/kino/{iid}", status_code=303)


@app.post("/kino/{iid:int}/auto/now")
async def kino_auto_now(request: Request, iid: int):
    """«Перевірити нові серії зараз»: лишає боту запит (мета-ключ, бот читає його в kino_loop раз на 15 с) —
    та сама перевірка, що раз на 2 години (kino_auto_new у bot.py), але без очікування."""
    user, deny = await kgate(request)
    if deny:
        return deny
    if kino_limited(user["id"]):
        flash(request, NO_AUTO)
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    form = await post_form(request)
    if form is None:
        flash(request, "Сторінка застаріла. Онови її й натисни ще раз.")
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    it = item(iid)
    if not it or it["kind"] != "series":
        return RedirectResponse(f"/kino/{iid}", status_code=303)
    group = kino_engine.group_items(core.db, it, states=kino_auto_state.LIBRARY_STATES)
    gk = kino_engine.group_key(it)
    key = kino_auto_state.REQUEST_PREFIX + gk
    active = next((x for x in reversed(group) if x["auto_new"]), None)
    if not active:
        flash(request, "Спершу увімкни «Нові серії — качати самі» в меню «⋯».")
    elif not active["src"]:
        flash(request, "Для цього серіалу нема роздачі на Толоці, тож нових серій шукати ніде. "
                       "Знайди роздачу через «Пошукати інші роздачі».")
    elif kino_auto_state.request_pending(core.db, gk):
        flash(request, "Запит уже надіслано: бот перевіряє Толоку. Онови сторінку за хвилину.")
    elif any(x["state"] in kino_auto_state.BUSY_STATES        # group_items без збігів віддає сам запис — стан звіряємо ще раз
             for x in kino_engine.group_items(core.db, it, states=kino_auto_state.BUSY_STATES)):
        flash(request, "Цей серіал зараз докачується. Натисни ще раз, коли закінчиться.")
    else:
        last = kino_auto_state.read(core.db, active["id"], active["src"])
        tried = kino_auto_state.last_try(core.db, gk)
        recent = max((last["checked_at"] or 0) if last and last["status"] not in ("error", "refused") else 0, tried["ts"] if tried else 0)
        if time.time() - recent < kino_auto_state.COOLDOWN_S:
            flash(request, "Щойно вже перевіряли. Спробуй за пару хвилин.")
        else:
            core.db.set_meta(key, int(time.time()))
            flash(request, "Запит надіслано: бот перевіряє Толоку. Результат буде в блоці «Нові серії» на вкладці «Серії».")
    return RedirectResponse(f"/kino/{iid}", status_code=303)


async def search_releases(q: str) -> list:
    found: dict[str, kino.Release] = {}
    async with httpx.AsyncClient() as c:
        tm = None
        try:
            tms = await kino.tmdb_search(q, c) if kino.TMDB_TOKEN else []
            tm = tms[0] if tms else None
        except (kino.KinoError, httpx.HTTPError):
            pass
        queries = [q] + ([tm["original"]] if tm and tm.get("original") and tm["original"].lower() != q.lower() else [])
        if tm and tm.get("title") and tm["title"].lower() != q.lower():
            queries.append(tm["title"])
        for qq in queries:
            is_tv = bool(tm and tm.get("kind") in ("tv", "series"))         # серіал: нові сезони виходять роками пізніше — рік не штрафуємо
            for r in await kino.search(qq, c, None if is_tv else (tm or {}).get("year")):
                found.setdefault(r.title, r)
        if not found:
            for qq in kino.variants(q)[1:3]:
                for r in await kino.search(qq, c):
                    found.setdefault(r.title, r)
    rels = [r for r in found.values() if not r.is3d
            and (r.size <= kino_engine.MAX_GB * 2**30 or r.series)]      # великі серіали — вибір серій потім
    rels.sort(key=lambda r: -r.score)
    return rels


def prioritize_uk_dubbing(rels: list) -> None:
    """Першими — доступні роздачі, у яких опис прямо вказує український дубляж."""
    def key(r):
        text = " ".join(str(v) for v in (r.voices or [])).lower()
        ukrainian = any(word in text for word in ("україн", "укр.", "укр ", "ukrainian"))
        dubbing = any(word in text for word in ("дубляж", "дубльов", "дубльован", "dubbed", "dubbing"))
        return (0 if r.seeders > 0 and ukrainian and dubbing else 1,)
    rels.sort(key=key)


@app.post("/kino/manage/add")
async def kino_manage_add(request: Request):
    user, deny = await kgate(request)
    if deny:
        return deny
    form = await post_form(request)
    back = "/kino/manage" if kinonew.on_tv() else "/kino/find"     # сайт: помилку покаже «Пошук» (він і додає)
    if form is None:
        return RedirectResponse(back, status_code=303)
    link = (form.get("link") or [""])[0].strip()
    pick = (form.get("pick") or [""])[0]
    if back == "/kino/find":                                       # сайт: запит не губиться (вставлене посилання, інакше назва)
        keep = link or (form.get("q") or [""])[0].strip()
        if keep:
            back += "?" + urlencode({"q": keep[:500]})
    try:
        async with httpx.AsyncClient() as c:
            if pick:
                hit = _found.get(pick)
                if not hit:
                    raise kino.KinoError("результат пошуку застарів — пошукай ще раз")
                r = hit[2]
                # посилання з нашого ж Jackett (локальна мережа) — береться напряму, як у боті;
                # перевірка «не локальна мережа» — лише для посилань, які вставила людина
                torrent, magnet = await core.fetch_torrent(r.link)
                t = kino.toloka_id(r.details)
                src = {"torrent": torrent, "magnet": magnet, "release": r.title,
                       "src": f"https://toloka.to/t{t}" if t else None, "voices": r.voices}
            else:
                found = kino_engine.find_link(link) or link
                src = await kino_engine.resolve(found, c)
        iid = await kino_engine.add(core.db, W.guild_id(), user["id"], src)
    except kino.NoSpace as e:
        return no_space(request, e)
    except kino_engine.Duplicate as e:                             # уже є: не додаємо вдруге, а ведемо до наявного
        flash(request, f"ℹ️ {e}")
        return RedirectResponse(f"/kino/manage/{e.iid}", status_code=303)
    except (kino.KinoError, httpx.HTTPError) as e:
        flash(request, f"❌ {e}")
        return RedirectResponse(back, status_code=303)
    except (ValueError, KeyError, IndexError):
        flash(request, "❌ Це не схоже на торент.")
        return RedirectResponse(back, status_code=303)
    if kino.warn_2k(item(iid)["release"] or ""):
        flash(request, kino.warn_2k(item(iid)["release"] or ""))
    spawn(kino_engine.finish(core.db, iid))
    return RedirectResponse(f"/kino/manage/{iid}", status_code=303)


TORRENT_FILE_MAX = 5 * 2**20      # .torrent файл — зазвичай кілька десятків КБ; більше 5 МБ не беремо


@app.post("/kino/manage/add-file")
async def kino_manage_add_file(request: Request):
    """Додати роздачу готовим .torrent-файлом (його людина скачала сама, напр. там, де сервер не проходить захист сайту).
    Тіло запиту — сам файл; CSRF — заголовок X-CSRF. Відповідь JSON {ok, url | error}."""
    if not same_origin(request):
        return JSONResponse({"ok": False, "error": "Чужий запит."}, status_code=403)
    user, deny = await kgate(request)
    if deny:
        return JSONResponse({"ok": False, "error": "Потрібен вхід — онови сторінку."}, status_code=401)
    if not secrets.compare_digest(request.headers.get("x-csrf", ""), request.session.get("kcsrf", "") or "-"):
        return JSONResponse({"ok": False, "error": "Сторінка застаріла — онови її й спробуй ще раз."}, status_code=403)
    try:
        if int(request.headers.get("content-length") or 0) > TORRENT_FILE_MAX:
            raise ValueError
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > TORRENT_FILE_MAX:
                raise ValueError
    except ValueError:
        return JSONResponse({"ok": False, "error": "Файл надто великий для .torrent."}, status_code=413)
    data = bytes(body)
    try:
        if not data.startswith(b"d"):
            raise ValueError
        info = await asyncio.to_thread(kino_engine.torrent_info, data)      # розбір не блокує сайт
        if not info.get("name") or (info.get("size") or 0) <= 0:
            raise ValueError
        src = {"torrent": data, "magnet": None, "release": info["name"]}
        iid = await kino_engine.add(core.db, W.guild_id(), user["id"], src)
    except kino.NoSpace as e:
        request.session["kspace"] = [int(e.short), "/kino/find"]
        return JSONResponse({"ok": False, "url": "/kino/space", "error": "Не вистачає місця — відкриваю, що можна прибрати."},
                            status_code=507)
    except kino_engine.Duplicate as e:
        return JSONResponse({"ok": False, "dup": True, "url": f"/kino/manage/{e.iid}", "error": str(e)}, status_code=409)
    except kino.KinoError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError):
        return JSONResponse({"ok": False, "error": "Це не схоже на .torrent-файл."}, status_code=400)
    if kino.warn_2k(item(iid)["release"] or ""):
        flash(request, kino.warn_2k(item(iid)["release"] or ""))
    spawn(kino_engine.finish(core.db, iid))
    return JSONResponse({"ok": True, "url": f"/kino/manage/{iid}"})


@app.get("/kino/manage/{iid:int}", response_class=HTMLResponse)
async def kino_manage_item(request: Request, iid: int):
    user, deny = await kgate(request)
    if deny:
        return deny
    it = item(iid)
    if not it:
        return RedirectResponse("/kino/manage")
    tok = csrf_token(request)
    head = W.head(esc(it["title"]),
                  " · ".join(b for b in ('<a href="/kino/manage">← керування</a>', str(it["year"] or ""), esc(it["release"] or "")) if b))
    st = it["state"]
    pct = int(100 * (it["pct"] or 0))
    refresh = 0
    if st == "meta":
        body = '<section class="card"><p>⏳ Беру список файлів у торенті… (до 3 хвилин)</p></section>'
        refresh = 3
    elif st == "choosing":
        pick = json.loads(it["pick"] or "[]")
        on = " checked" if sum(p["size"] for p in pick) <= limit_gb(user["id"]) * 2**30 else ""   # велика збірка — нічого не вибрано
        seasons: dict = {}
        for p in pick:
            seasons.setdefault(p.get("season") or 0, []).append(p)
        blocks = []
        for s_no, eps in sorted(seasons.items()):
            boxes = "".join(
                f'<label class="k-ep"><input type="checkbox" name="ep" value="{p["index"]}"{on} data-season="{s_no}" data-size="{p["size"]}">'
                f'<span>{("E%02d" % p["episode"]) if p.get("episode") else esc(p["name"].rsplit("/", 1)[-1][:40])}</span>'
                f'<small>{kino.gb(p["size"])}</small></label>' for p in eps)
            name = f"Сезон {s_no}" if s_no else "Без сезону"
            blocks.append(f'<fieldset class="k-season"><legend><label><input type="checkbox" class="k-all" '
                          f'data-season="{s_no}"{on}> {name} · {len(eps)} сер. · {kino.gb(sum(p["size"] for p in eps))}</label></legend>'
                          f'<div class="k-eps-pick">{boxes}</div></fieldset>')
        body = (f'<section class="card"><h2>Які серії качати?</h2><form method="post" action="/kino/manage/{iid}/start">'
                f'<input type="hidden" name="csrf" value="{esc(tok)}">{"".join(blocks)}'
                + (f'<p><label class="k-auto"><input type="checkbox" name="auto" value="1" checked> {kinonew.bico("swap")}Нові серії, що '
                   f'зʼявляться в цій роздачі на Толоці, — качати самі</label></p>' if it["src"] and not kino_limited(user["id"]) else "")
                + (f'<p class="k-note">🍿 Кінолох: за раз — до {W.KINOLOH_GB:g} ГБ.</p>' if kino_limited(user["id"]) else "")
                + f'<p><button type="submit">{kinonew.bico("dl")}Качати вибране</button> <span class="muted small" id="kpicksum"></span></p>'
                f'</form></section>')
    elif st in ("downloading", "processing"):
        status_text, pct, show_bar = item_status(it)
        pk = pause_kind(it)
        progress_bar = bar_html(it, pct) if show_bar else ''
        note = PAUSE_TEXT[pk][1] if pk else "Можна закрити сторінку — бот напише в Discord, коли буде готово."
        body = (f'<section class="card"><p><b>{esc(status_text)}</b></p>{progress_bar}'
                f'<p class="muted small">{esc(note)}</p></section>')
        refresh = 60 if pk else 10                        # на паузі нічого не змінюється щохвилини — не смикаємо сторінку
    elif st == "ready":
        body = f'<section class="card"><p>✅ Готово!</p><p><a class="btn" href="/kino/{iid}?exact=1">{kinonew.bico("play")}Дивитись</a></p></section>'
    elif st == "error":
        body = (f'<section class="card"><h2>Не вдалося скачати</h2><p class="k-err">{esc(it["error"] or "невідома помилка")}</p>'
                '<p class="muted small">Найчастіше допомагає інша роздача — з більшою кількістю сідів.</p>'
                f'<p><a class="kn-btn kn-pri" href="/kino/manage?{urlencode({"q": it["title"] or ""})}">Шукати іншу роздачу</a></p></section>')
    else:
        body = '<section class="card"><p>🗑️ Видалено.</p></section>'
    if st != "removed" and can_delete(user["id"], it):
        body += (f'<form method="post" action="/kino/manage/{iid}/delete" class="k-del"><input type="hidden" name="csrf" '
                 f'value="{esc(tok)}"><button type="submit" class="k-x">{kinonew.bico("trash")}Видалити{" й скасувати" if st != "ready" else ""}</button></form>')
    return kpage(it["title"], head + take_flash(request) + body, user, refresh=refresh)


@app.post("/kino/manage/{iid:int}/start")
async def kino_manage_start(request: Request, iid: int):
    user, deny = await kgate(request)
    if deny:
        return deny
    form = await post_form(request)
    it = item(iid)
    if form is None or not it or it["state"] != "choosing":
        return RedirectResponse(f"/kino/manage/{iid}", status_code=303)
    try:
        allowed = {p["index"] for p in json.loads(it["pick"] or "[]")}
        chosen = [int(x) for x in form.get("ep", []) if int(x) in allowed]
        if not chosen:
            raise kino.KinoError("нічого не вибрано")
        await kino_engine.start(core.db, iid, chosen, auto=bool(form.get("auto")) and not kino_limited(user["id"]))
    except kino.NoSpace as e:
        return no_space(request, e, f"/kino/manage/{iid}")
    except (kino.KinoError, httpx.HTTPError, ValueError) as e:
        flash(request, f"❌ {e}")
    return RedirectResponse(f"/kino/manage/{iid}", status_code=303)


async def drop_item(uid: int, iid: int, down: set | None = None) -> None:
    """Видалити один запис (і його файли) — спільне для /kino/manage і «Що видалити?». Права перевіряє той, хто кличе."""
    await kino_engine.remove(core.db, iid, down)
    core.db.x("UPDATE kino_items SET channel_id=NULL WHERE id=? AND channel_id=-1", (iid,))
    core.log.info("kino: %s deleted item %s via site", uid, iid)


@app.post("/kino/manage/{iid:int}/delete")
async def kino_manage_delete(request: Request, iid: int):
    user, deny = await kgate(request)
    if deny:
        return deny
    form = await post_form(request)
    it = item(iid)
    if form is not None and it and not can_delete(user["id"], it):
        flash(request, NO_DELETE)
    elif form is not None and it and it["guild_id"] == W.guild_id():
        await drop_item(user["id"], iid)
        flash(request, f"🗑️ Видалено: {it['title']}")
    back = (form or {}).get("back", [""])
    back = back[0] if isinstance(back, list) and back else ""
    return RedirectResponse(back if back in ("/kino", "/kino/space") else "/kino/manage", status_code=303)


def no_space(request: Request, e: "kino.NoSpace", back: str = "") -> RedirectResponse:
    """Нове не влазить → сторінка вибору, що прибрати (сам бот нічого не видаляє)."""
    request.session["kspace"] = [int(e.short), back[:100] if back.startswith("/kino") else ""]
    return RedirectResponse("/kino/space", status_code=303)


@app.get("/kino/space", response_class=HTMLResponse)
async def kino_space(request: Request):
    user, deny = await kgate(request)
    if deny:
        return deny
    gid = W.guild_id()
    tok = csrf_token(request)
    short, back = request.session.pop("kspace", None) or [0, ""]
    try:
        d = await kino_engine.disk()
        used = d["downloads"] + d["library"]
        free = await kino_engine.free_bytes(core.db, gid)
    except (kino.KinoError, httpx.HTTPError, KeyError):
        used, free = 0, 0
    pct = min(100, int(100 * used / (kino.LIMIT_GB * 2**30)))
    head = (f'<p class="muted">Зайнято {kino.gb(used)} з {kino.LIMIT_GB:.0f} ГБ'
            f'{f" · вільно ще {kino.gb(max(free, 0))}" if used else ""}. Роздаємо завжди — бот сам нічого не видаляє, '
            f'тож коли нове не влазить, вибираєте ви.</p><span class="bar"><i class="w{pct}"></i></span>')
    if kino_limited(user["id"]):
        head += ('<div class="k-note">🍿 З роллю Кінолох видаляти не можна. Попроси когось із кіноклубу '
                 'звільнити місце, тоді додай ще раз.</div>')
    if short:
        head += (f'<div class="k-note">Для нового не вистачає ~{kino.gb(short)}. Звільни місце нижче й додай ще раз'
                 f'{f" — <a href={chr(34)}{esc(back)}{chr(34)}>повернутись до вибору</a>" if back else ""}.</div>')
    rows = []
    for it in kino_engine.space_candidates(core.db, gid):
        size = it["size"] or 0
        seen = (f'востаннє дивились {W.when(it["last_watch"])}' if it["last_watch"] else "ще ніхто не дивився")
        if it["kind"] == "series":         # кілька записів одного серіалу (докачані сезони) — різнимо сезонами
            ss = sorted({kino.episode_of(f.get("src", ""))[0] or 1 for f in meta_of(it).get("files") or []})
            if ss:
                seen = (f"сезон {ss[0]}" if len(ss) == 1 else f"сезони {', '.join(map(str, ss))}") + " · " + seen
        acts = []
        if it["seeding"] and not kino_limited(user["id"]):
            acts.append(f'<form method="post" action="/kino/space/{it["id"]}/unseed">'
                        f'<input type="hidden" name="csrf" value="{esc(tok)}"><button type="submit" class="k-btn" '
                        f'title="Оригінал зітреться, дивитись можна й далі">{kinonew.bico("seed")}Зупинити роздачу (−{kino.gb(size)})</button></form>')
        if it["kind"] == "series" and not kino_limited(user["id"]):
            acts.append(f'<a class="k-btn" href="/kino/{it["id"]}" title="Видалити окремі сезони">{kinonew.bico("series")}Сезони</a>')
        acts.append(del_form(it, tok, "/kino/space", "k-x", kinonew.bico("trash") + "Видалити"))
        rows.append(f'<li class="k-item"><div><b><a href="/kino/{it["id"]}?exact=1">{esc(it["title"])}</a></b>'
                    f'<span class="muted small">~{kino.gb(size * (2 if it["seeding"] else 1))} · {seen}'
                    f'{" · 🌱 роздається" if it["seeding"] else ""}</span></div><div class="k-acts">{"".join(acts)}</div></li>')
    body = (kinonew._head("Звільнити місце")
            + f'<section class="card">{head}</section>{take_flash(request)}<section class="card"><h2>Що можна прибрати</h2>'
            '<p class="muted small">Зверху — те, що найдовше ніхто не дивився. «Зупинити роздачу» стирає лише оригінал '
            'для пірів, дивитись можна й далі.</p>'
            f'<ul class="k-items">{"".join(rows) or "<li class=muted>Поки нічого готового.</li>"}</ul></section>')
    return kpage("Звільнити місце", body, user)


@app.post("/kino/space/{iid:int}/unseed")
async def kino_space_unseed(request: Request, iid: int):
    user, deny = await kgate(request)
    if deny:
        return deny
    form = await post_form(request)
    it = item(iid)
    if kino_limited(user["id"]):
        flash(request, NO_DELETE)
        return RedirectResponse("/kino/space", status_code=303)
    if form is not None and it and it["guild_id"] == W.guild_id() and it["seeding"]:
        if it["hash"] and not kino_engine.torrent_shared(core.db, it["hash"], iid):
            try:
                await kino_engine.qbit().delete(it["hash"], files=True)
            except (kino.KinoError, httpx.HTTPError) as e:
                flash(request, f"❌ {e}")
                return RedirectResponse("/kino/space", status_code=303)
        core.db.x("UPDATE kino_items SET seeding=0 WHERE id=?", (iid,))
        flash(request, f"🌱 Роздачу «{it['title']}» зупинено — дивитись можна й далі.")
        core.log.info("kino: %s stopped seeding item %s via site", user["id"], iid)
    return RedirectResponse("/kino/space", status_code=303)


@app.get("/kino/api/live")
async def kino_api_live(request: Request):
    """«Зараз дивляться друзі» на Афіші ТВ: оновлення кожні 15 с (kino2.js). Кімнати лише читаємо."""
    user, deny = await kgate(request)
    if deny:
        return JSONResponse({"html": "", "keys": []}, status_code=403)
    if kino_engine.SEED_ON and time.monotonic() - _seed_cache["ts"] > 60 and any(
            isinstance(k[0], str) for k in rooms):     # кімната на роздачі: кеш списку мав застаріти
        _seed_cache["ts"] = time.monotonic()   # до await: без паралельних запитів від кількох ТВ
        try:
            _seed_cache["list"] = await asyncio.wait_for(kino_engine.seed_list(core.db), 8)
        except (kino.KinoError, httpx.HTTPError, asyncio.TimeoutError, ValueError):
            pass
        _seed_cache["ts"] = time.monotonic()
    inner, keys = kinonew.live_inner(user["id"], voice=not kinonew.app_ua(request)[1], app=kinonew.app_ua(request)[0])
    return JSONResponse({"html": inner, "keys": keys}, headers={"Cache-Control": "no-store"})


def del_form(it, tok: str, back: str, cls: str, label: str) -> str:
    if not can_delete(VIEWER.get(), it):
        return ""
    """Кнопка «видалити» (POST з CSRF; підтвердження питає kino.js)."""
    aria = f' aria-label="Видалити {esc(it["title"])}" title="Видалити"' if label == "🗑️" else ""
    return (f'<form method="post" action="/kino/manage/{it["id"]}/delete" class="k-del" '
            f'data-confirm="{esc(kinonew.delete_confirm(it))}">'
            f'<input type="hidden" name="csrf" value="{esc(tok)}"><input type="hidden" name="back" value="{esc(back)}">'
            f'<button type="submit" class="{cls}"{aria}>{label}</button></form>')


import kinofun  # noqa: E402
import kinoguide  # noqa: E402,F401 — довідник «Що означає якість»
import seedweb  # noqa: E402,F401 — роздача в браузері «Разом» (звук на льоту)
import kinotmdb  # noqa: E402 — реакції, «Мій список», рулетка, «хто дивиться» (маршрути реєструються при імпорті)
import kinonew  # noqa: E402 — новий вигляд (макет F): меню зліва, Афіша, списки, пошук з TMDB
import kinospeed  # noqa: E402 — «Тест швидкості» і його статистика (/kino/speed*)
import roomspeed  # noqa: E402 — «Разом»: перевірка швидкості всій кімнаті
import kino_netpage  # noqa: E402,F401 — «Хто дивиться» (/kino/net): власник і роль «Бох»
