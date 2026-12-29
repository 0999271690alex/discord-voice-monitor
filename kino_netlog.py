"""Журнал з'єднань кінозалу: один рядок на перегляд — щоб зрозуміти, чому в декого підвисає.

Пише в окрему базу data/kino-net.db (звіт: scripts/kino_net_report.py, сторінка: /kino/net — kino_netpage.py).
IP-адрес і токенів у базі нема: адреса пристрою живе лише в пам'яті, щоб спитати Tailscale «напряму чи ні».

Що вимірюється: ASGI-обгортка бачить, скільки байтів відео сервер віддав і за який час. «Швидкість» — це
швидкість віддачі з uvicorn у tailscaled: між ним і людиною є буфери (кілька МБ), тому вона ЗАВИЩЕНА,
особливо на малих шматках. Чесніше за неї — повільні/завмерлі шматки та цифри самого плеєра (player_kbit).

Нічого тут не має зламати відео: усі обліки в try, а виклики send/receive сервера передаються як є.
Дані накопичуються в пам'яті й раз на 30 с пишуться в базу з окремого потоку.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import statistics
import threading
import time
from collections import deque

import anyio

log = logging.getLogger("uvicorn.error")

PREFIXES = ("/kino/m/", "/kino/sv/", "/kino/sw/")
KEEP_DAYS = 60
FLUSH_EVERY = 30
IDLE_CLOSE = 15 * 60          # с без запитів — перегляд закінчено (пауза довше = новий рядок)
MAX_SESSIONS = 300
RATE_MIN_BYTES = 1_000_000    # швидкість рахуємо лише на шматках від 1 МБ: менші повністю ховаються в буферах
SLOW_SECS = 6.0               # шматок віддавався довше, ніж грає (HLS по 6 с) — запас тане
FROZEN_SECS = 20.0            # шматок «завмер»
POLL_BYTES = 1 << 20          # як часто перевіряти, чи клієнт ще на зв'язку
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
BEAT_EVERY = 8                # с: частіші заміри плеєра відкидаємо (сайт шле раз на 15 с)
TS_CACHE = 10                 # с: як довго вірити відповіді `tailscale status`
TS_TIMEOUT = 3
LINK_SAMPLE = 20              # с між замірами «напряму чи ретранслятор» для одного перегляду

COLS = ("sid", "uid", "name", "src", "item", "n", "title", "client", "ver", "path", "started", "ended", "bytes",
        "segs", "rated", "typical_kbit", "worst_kbit", "slow", "frozen", "aborted", "stalls", "stall_s",
        "seek_waits", "reconnects", "cant", "player_kbit", "film_kbit", "avg_kbit", "errors", "height", "link")
# Колонки, яких не було в першій версії таблиці, — додаються до наявної бази перед записом.
ADDED = {"film_kbit": "INTEGER", "avg_kbit": "INTEGER", "errors": "INTEGER", "height": "INTEGER", "link": "TEXT"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS kino_net(
    sid TEXT PRIMARY KEY, uid INTEGER, name TEXT, src TEXT, item TEXT, n INTEGER, title TEXT,
    client TEXT, ver INTEGER, path TEXT, started INTEGER, ended INTEGER, bytes INTEGER, segs INTEGER,
    rated INTEGER, typical_kbit INTEGER, worst_kbit INTEGER, slow INTEGER, frozen INTEGER, aborted INTEGER,
    stalls INTEGER, stall_s REAL, seek_waits INTEGER, reconnects INTEGER, cant INTEGER, player_kbit INTEGER,
    film_kbit INTEGER, avg_kbit INTEGER, errors INTEGER, height INTEGER, link TEXT);
CREATE INDEX IF NOT EXISTS kino_net_started ON kino_net(started);
CREATE INDEX IF NOT EXISTS kino_net_ended ON kino_net(ended);
"""


class Session:
    def __init__(self, uid: int, src: str, item: str, n: int, path: str):
        self.sid = secrets.token_hex(8)
        self.uid, self.src, self.item, self.n, self.path = uid, src, item, n, path
        self.name, self.title, self.group = "", "", item
        self.client, self.ver = "", None
        self.started = self.ended = time.time()
        self.seen = time.monotonic()
        self.active = 0
        self.dirty = True
        self.bytes = self.segs = self.slow = self.frozen = self.aborted = 0
        self.stalls = self.seek_waits = self.reconnects = self.cant = 0
        self.stall_s = 0.0
        self.rated = 0
        self.rates: deque[float] = deque(maxlen=3000)
        self.worst: float | None = None
        self.player_kbit: int | None = None
        # зі слів плеєра (beat/diag)
        self.film_kbit = 0                       # середній бітрейт відео; 0 — невідомо
        self.errors = self.height = 0
        self.speeds: deque[int] = deque(maxlen=1000)
        self.cur_kbit: int | None = None
        self.cur_buf: float | None = None
        self.kbit_at = self.buf_at = 0.0         # monotonic, коли прийшло
        self.beat_at = -1e9
        # Tailscale: адреса пристрою — лише тут, у пам'яті; у row() і на сторінку не потрапляє
        self.ip = ""
        self.link_now = ""                       # "direct" / "relay" / "" — невідомо
        self.link_direct = self.link_relay = 0
        self.link_at = -1e9

    def link(self) -> str:
        """Як ішло більшу частину перегляду."""
        if self.link_relay > self.link_direct:
            return "relay"
        return "direct" if self.link_direct else ""

    def touch(self) -> None:
        self.ended, self.seen, self.dirty = time.time(), time.monotonic(), True

    def row(self) -> tuple:
        typical = round(statistics.median(self.rates)) if self.rates else None
        worst = round(self.worst) if self.worst is not None else None
        return (self.sid, self.uid, self.name, self.src, self.item, self.n, self.title, self.client, self.ver,
                self.path, int(self.started), int(self.ended), self.bytes, self.segs, self.rated, typical, worst,
                self.slow, self.frozen, self.aborted, self.stalls, round(self.stall_s, 1), self.seek_waits,
                self.reconnects, self.cant, self.player_kbit, self.film_kbit,
                round(statistics.median(self.speeds)) if self.speeds else None, self.errors, self.height, self.link())


SESSIONS: dict[tuple, Session] = {}
_hints: dict[tuple, tuple] = {}        # (uid, хеш адреси) та uid → (версія, "ТВ"/"телефон"/""); лише в пам'яті
_db = {"path": "", "pruned": 0.0, "warned": 0.0}
_db_lock = threading.Lock()
_task: dict = {}


def _warn(what: str, e: BaseException) -> None:
    """Збій обліку — не частіше разу на 10 хв у журнал."""
    if time.monotonic() - _db["warned"] > 600 or not _db["warned"]:
        _db["warned"] = time.monotonic()
        log.warning("kino netlog: %s: %s", what, type(e).__name__)


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers") or ():
        if k == name:
            return v.decode("latin-1")
    return ""


def _client_ip(scope) -> str:
    return (scope.get("client") or ("", 0))[0] or ""


def path_of(scope) -> str:
    """lan — напряму з домашньої мережі; funnel — публічна адреса; tailscale — прямий доступ через Tailscale.
    Адресу за tailscaled визначає uvicorn (--proxy-headers); саму адресу ніде не зберігаємо."""
    if scope.get("lan_client"):
        return "lan"
    if _header(scope, b"tailscale-funnel-request"):
        return "funnel"
    try:
        a = ipaddress.ip_address(_client_ip(scope))
    except ValueError:
        return "other"
    return "tailscale" if any(a in n for n in TAILNET) else "other"


# ─── Чим дивляться ──────────────────────────────────────────────────────────

_APP = re.compile(r"KinoTV/\d{1,3}(?: v(\d{1,4}))?")
_TV_UA = re.compile(r"SmartTV|SMART-TV|Tizen|Web0S|webOS|BRAVIA|Android ?TV|\bAFT[A-Z]", re.I)


def hint(uid: int, ip: str, ua: str) -> None:
    """Програма сама називає версію (і WebView — що це ТВ), а відео тягне з безликим «Dalvik/…»: запам'ятовуємо."""
    try:
        m = _APP.search(ua or "")
        if not uid or not m or not m.group(1):
            return
        old = _hints.get((uid, hash(ip))) or _hints.get(uid)
        if "Mozilla" in ua:                          # WebView: тут видно, телевізор це чи ні
            device = "ТВ" if ua.rstrip().endswith(" TV") else "телефон"
        else:
            device = old[1] if old else ""
        if len(_hints) > 1000:
            _hints.clear()
        _hints[(uid, hash(ip))] = _hints[uid] = (int(m.group(1)), device)
    except Exception as e:  # noqa: BLE001
        _warn("hint", e)


def client_of(ua: str, known: tuple | None) -> tuple[str, int | None]:
    ver, device = known or (None, "")
    m = _APP.search(ua)
    app = lambda d: ("програма " + d).strip()  # noqa: E731
    if m:
        if ua.rstrip().endswith(" TV"):
            device = "ТВ"
        elif "Mozilla" in ua:
            device = "телефон"
        return app(device), int(m.group(1)) if m.group(1) else ver
    if ua.startswith(("Dalvik/", "ExoPlayer", "okhttp")) or "AndroidXMedia3" in ua:
        return app(device), ver
    if "VLC" in ua:
        return "VLC", None
    if "Mozilla" not in ua:
        return "інше", None
    if _TV_UA.search(ua):
        return "браузер ТВ", None
    return ("браузер телефон" if re.search(r"Mobi|Android|iPhone|iPad", ua) else "браузер ПК"), None


# ─── Перегляд і його лічильники ─────────────────────────────────────────────

def mark(scope, uid: int, src: str, item, n: int, info=None) -> None:
    """Ендпоінт відео після перевірки доступу каже, чий це запит. info() → (нік, назва, ключ групи[, бітрейт відео
    в кбіт/с]) — викликається один раз на новий перегляд."""
    scope["kino_net"] = (int(uid), src, str(item), int(n), info)


def _family(client: str) -> str:
    """«програма» з невідомим пристроєм і «програма ТВ» — той самий перегляд; браузери ПК й телефона — різні."""
    first = (client.split() or [""])[0]
    return client if first == "браузер" else first


def _session(scope) -> Session:
    uid, src, item, n, info = scope["kino_net"]
    path, ip, ua = path_of(scope), _client_ip(scope), _header(scope, b"user-agent")
    hint(uid, ip, ua)
    client, ver = client_of(ua, _hints.get((uid, hash(ip))) or _hints.get(uid))
    family = _family(client)
    key = (uid, src, item, n, path, family)
    s = SESSIONS.get(key)
    if s and not s.active and time.monotonic() - s.seen > IDLE_CLOSE:
        SESSIONS[("closed", s.sid)] = SESSIONS.pop(key)
        s = None
    if s is None:
        if len(SESSIONS) >= MAX_SESSIONS:
            SESSIONS.pop(min(SESSIONS, key=lambda k: SESSIONS[k].seen))
        s = SESSIONS[key] = Session(uid, src, item, n, path)
        if info:
            try:
                name, title, group, *extra = info()
                s.name, s.title, s.group = str(name)[:64], str(title)[:200], str(group)
                s.film_kbit = max(0, int(extra[0])) if extra else 0
            except Exception as e:  # noqa: BLE001
                _warn("info", e)
    if len(client) >= len(s.client):
        s.client = client
    if ver is not None:
        s.ver = ver
    s.ip = ip
    return s


_PART = re.compile(r"bytes=\d+-\d+")


class _Transfer:
    """Одна відповідь із відео."""

    def __init__(self, scope):
        self.s = _session(scope)
        self.segment = scope["path"].endswith(".m4s")
        # Програма 2.16 тягне шматок відео частинами з кількох входів одразу («bytes=a-b»): швидкість однієї частини
        # нічого не каже про людину, а зайва копія обривається навмисно — рахуємо лише байти
        self.part = self.segment and bool(_PART.fullmatch(_header(scope, b"range")))
        self.t0 = time.monotonic()
        self.size = self.polled = 0
        self.gone = self.complete = self.closed = False
        self.s.active += 1
        self.s.touch()

    def add(self, size: int) -> None:
        if not self.gone:
            self.size += size
            self.s.bytes += size
            self.s.touch()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        s = self.s
        s.active -= 1
        s.touch()
        took = time.monotonic() - self.t0
        if self.part:
            return
        broken = self.gone or not self.complete
        if broken:
            s.aborted += 1
        if not self.segment:              # суцільний файл (роздача): плеєр сам гальмує читання — час нічого не каже
            return
        if took >= FROZEN_SECS:
            s.frozen += 1
        elif took > SLOW_SECS:
            s.slow += 1
        if broken:
            return
        s.segs += 1
        if self.size >= RATE_MIN_BYTES:
            kbit = self.size * 8 / max(took, 0.001) / 1000
            s.rated += 1
            s.rates.append(kbit)
            s.worst = kbit if s.worst is None else min(s.worst, kbit)


async def _gone(receive) -> bool:
    """Чи клієнт уже відключився (не чекаючи). uvicorn після цього мовчки «віддає» все далі — без перевірки
    обірване завантаження виглядало б як миттєве. Пусте http.request, яке тут може з'їстись, для GET нічого не значить."""
    message = None
    with anyio.CancelScope() as scope:
        scope.cancel()
        message = await receive()
    return bool(message) and message.get("type") == "http.disconnect"


class Middleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "GET" or not scope.get("path", "").startswith(PREFIXES):
            await self.app(scope, receive, send)
            if scope["type"] == "http" and scope.get("path", "").startswith("/kino"):
                try:
                    ua = _header(scope, b"user-agent")
                    if "KinoTV/" in ua:
                        hint(int((scope.get("session") or {}).get("uid") or 0), _client_ip(scope), ua)
                except Exception as e:  # noqa: BLE001
                    _warn("hint", e)
            return
        tr: list = []

        async def watched(message):
            kind = message.get("type")
            t = tr[0] if tr else None
            try:
                if kind == "http.response.start" and "kino_net" in scope and message.get("status") in (200, 206):
                    t = _Transfer(scope)
                    tr.append(t)
                elif t and kind == "http.response.body":
                    final = not message.get("more_body", False)
                    if not t.gone and (final or t.size - t.polled >= POLL_BYTES):
                        t.polled = t.size
                        t.gone = await _gone(receive)
            except Exception as e:  # noqa: BLE001
                _warn("send", e)
            await send(message)
            try:
                if t and kind == "http.response.body":
                    t.add(len(message.get("body", b"")))
                    if not message.get("more_body", False):
                        t.complete = True
                        t.close()
                elif t and kind == "http.response.pathsend":
                    t.add(os.path.getsize(message["path"]))
                    t.complete = True
                    t.segment = False
                    t.close()
            except Exception as e:  # noqa: BLE001
                _warn("count", e)

        try:
            await self.app(scope, receive, watched)
        finally:
            if tr:
                try:
                    tr[0].close()
                except Exception as e:  # noqa: BLE001
                    _warn("close", e)


_STALLS = re.compile(r"buf x(\d{1,4})/\d+s(?: (\d{1,7})k)?(?: (\d{1,5})s)?")
_KBIT = re.compile(r"(\d{1,7})k")


def _find(uid: int, iid, n: int, primary, ua: str = "", strict: bool = False) -> Session | None:
    """Перегляд, якого стосується повідомлення плеєра. ua — щоб телефон і ТВ тієї ж людини не змішались;
    strict — без пристрою того ж виду не беремо нікого."""
    now = time.monotonic()
    if str(iid).startswith("s"):                   # кімната роздачі: iid = «s»+hash
        group = str(iid)[1:]
    else:                                          # усі версії фільму — один перегляд
        group = str(primary(int(iid), n) if primary else iid)
    found = [s for s in SESSIONS.values()
             if s.uid == uid and s.n == n and s.group == group and (s.active or now - s.seen < IDLE_CLOSE)]
    if ua and found:
        family = _family(client_of(ua, None)[0])
        same = [s for s in found if _family(s.client) in (family, "інше")]    # «інше» — рідний плеєр iPhone
        found = same if same or strict else found
    return max(found, key=lambda x: x.seen) if found else None


def diag(uid: int, iid, n: int, kind: str, value: float, why: str, primary=None, ua: str = "") -> None:
    """Повідомлення плеєра (вже перевірені kinoweb.diag_log) → до перегляду, що зараз триває."""
    try:
        if kind not in ("stall", "seek", "reconnect", "cant"):
            return
        s = _find(uid, iid, n, primary, ua)
        if not s:
            return
        now = time.monotonic()
        speed = buf = None
        if kind == "stall":
            m = _STALLS.match(why)
            s.stalls += int(m.group(1)) if m else 1
            if why != "seedweb-err":                   # там v=99 — не секунди, а позначка помилки
                s.stall_s += max(0.0, min(value, 3600.0))
            speed = int(m.group(2)) if m and m.group(2) else None
            buf = float(m.group(3)) if m and m.group(3) else None
        elif kind == "seek":
            s.seek_waits += 1
        elif kind == "reconnect":
            s.reconnects += 1
            m = _KBIT.fullmatch(why)
            speed = int(m.group(1)) if m else None
            buf = max(0.0, min(value, 7200.0))
        else:
            s.cant += 1
        if speed is not None:
            s.player_kbit = speed if s.player_kbit is None else min(s.player_kbit, speed)
            s.cur_kbit, s.kbit_at = speed, now
        if buf is not None:
            s.cur_buf, s.buf_at = buf, now
        s.dirty = True
    except Exception as e:  # noqa: BLE001
        _warn("diag", e)


def _num(x, hi: float) -> float | None:
    """Число з клієнта в межах 0..hi; bool, NaN і не-числа — None."""
    if isinstance(x, bool) or not isinstance(x, (int, float)) or x != x or x < 0:
        return None
    return float(min(x, hi))


def beat(uid: int, iid, n: int, ua: str, data=None, primary=None) -> None:
    """Плеєр живий (зберіг позицію чи надіслав замір). data — {kbit, buf, h, err} зі слів плеєра, все необов'язкове.
    Нового рядка в базі не створює: лише оновлює перегляд, який уже бачили по запитах відео."""
    try:
        s = _find(uid, iid, n, primary, ua, strict=True)
        if not s:
            return
        s.touch()
        if not isinstance(data, dict):
            return
        err = _num(data.get("err"), 100)
        if err:
            s.errors = min(s.errors + int(err), 9999)
        now = time.monotonic()
        if now - s.beat_at < BEAT_EVERY:
            return
        s.beat_at = now
        kbit, buf, height = _num(data.get("kbit"), 2_000_000), _num(data.get("buf"), 7200), _num(data.get("h"), 4320)
        if kbit:
            s.cur_kbit, s.kbit_at = int(kbit), now
            s.speeds.append(int(kbit))
        if buf is not None:
            s.cur_buf, s.buf_at = buf, now
        if height:
            s.height = int(height)
    except Exception as e:  # noqa: BLE001
        _warn("beat", e)


# ─── Tailscale: напряму чи через ретранслятор ───────────────────────────────

_ts: dict = {"at": -1e9, "map": {}}


def parse_status(raw: bytes | str) -> dict:
    """`tailscale status --json` → {адреса пристрою в tailnet: "direct" | "relay"}. Пристрої без свіжого трафіку
    пропускаємо: у них CurAddr порожній і тоді, коли з'єднання буде прямим."""
    out: dict = {}
    for peer in (json.loads(raw).get("Peer") or {}).values():
        if peer.get("CurAddr"):
            label = "direct"
        elif peer.get("Active") and (peer.get("PeerRelay") or peer.get("Relay")):
            label = "relay"
        else:
            continue
        for ip in peer.get("TailscaleIPs") or ():
            try:
                out[ipaddress.ip_address(ip)] = label
            except ValueError:
                pass
    return out


async def _status_raw() -> bytes:
    p = await asyncio.create_subprocess_exec("tailscale", "status", "--json", stdin=asyncio.subprocess.DEVNULL,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), TS_TIMEOUT)
    finally:
        if p.returncode is None:
            p.kill()
            await p.wait()
    return out


async def tailnet_links() -> dict:
    """Кеш на TS_CACHE с; нема Tailscale чи він не відповів — порожньо («невідомо»)."""
    now = time.monotonic()
    if now - _ts["at"] >= TS_CACHE:
        _ts["at"] = now                       # одразу: паралельний запит не запускає другий процес
        try:
            _ts["map"] = parse_status(await _status_raw())
        except FileNotFoundError:
            _ts["map"] = {}
        except Exception as e:  # noqa: BLE001
            _ts["map"] = {}
            _warn("tailscale", e)
    return _ts["map"]


async def refresh_links() -> None:
    """Позначити переглядам через Tailscale, напряму вони зараз чи ні."""
    try:
        now = time.monotonic()
        live = [s for s in SESSIONS.values() if s.path == "tailscale" and s.ip and (s.active or now - s.seen < 90)]
        if not live:
            return
        links = await tailnet_links()
        for s in live:
            try:
                s.link_now = links.get(ipaddress.ip_address(s.ip), "")
            except ValueError:
                continue
            if s.link_now and now - s.link_at >= LINK_SAMPLE:
                s.link_at = now
                if s.link_now == "direct":
                    s.link_direct += 1
                else:
                    s.link_relay += 1
                s.dirty = True
    except Exception as e:  # noqa: BLE001
        _warn("links", e)


# ─── Запис ──────────────────────────────────────────────────────────────────

def _write(path: str, rows: list[tuple], prune: bool) -> None:
    with _db_lock:
        c = sqlite3.connect(path, timeout=5)
        try:
            with c:
                c.executescript(SCHEMA)
                have = {r[1] for r in c.execute("PRAGMA table_info(kino_net)")}
                for col, kind in ADDED.items():
                    if col not in have:
                        c.execute(f"ALTER TABLE kino_net ADD COLUMN {col} {kind}")
                c.executemany(f"INSERT OR REPLACE INTO kino_net({','.join(COLS)}) "
                              f"VALUES({','.join('?' * len(COLS))})", rows)
                if prune:
                    c.execute("DELETE FROM kino_net WHERE ended < ?", (int(time.time()) - KEEP_DAYS * 86400,))
        finally:
            c.close()


def _collect() -> tuple[list, list, bool]:
    """Знімок змінених переглядів (у циклі подій, без очікувань). Закінчені — прибрати після запису."""
    now = time.monotonic()
    changed, done = [], []
    for key, s in list(SESSIONS.items()):
        if s.dirty:
            changed.append((s, s.row()))
            s.dirty = False
        if not s.active and (key[0] == "closed" or now - s.seen > IDLE_CLOSE):
            done.append(key)
    prune = not _db["pruned"] or now - _db["pruned"] > 3600
    return changed, done, prune


async def flush() -> None:
    try:
        if not _db["path"]:
            return
        await refresh_links()
        changed, done, prune = _collect()
        if changed or prune:
            try:
                await asyncio.to_thread(_write, _db["path"], [row for _, row in changed], prune)
            except BaseException:
                for s, _ in changed:          # не записалось (чи нас скасували) — спробуємо наступного разу
                    s.dirty = True
                raise
            if prune:
                _db["pruned"] = time.monotonic()
        for key in done:
            s = SESSIONS.get(key)
            if s and not s.active and not s.dirty:
                del SESSIONS[key]
    except Exception as e:  # noqa: BLE001
        _warn("flush", e)


async def _loop() -> None:
    while True:
        await flush()
        await asyncio.sleep(FLUSH_EVERY)


async def _startup() -> None:
    if not _task or _task["t"].done():
        _task["t"] = asyncio.get_running_loop().create_task(_loop())


async def _shutdown() -> None:
    t = _task.pop("t", None)
    if t:
        t.cancel()
        try:
            await t
        except BaseException:  # noqa: BLE001 — CancelledError самої задачі
            pass
    await flush()


def install(app, db_path: str) -> None:
    _db["path"] = db_path
    app.add_middleware(Middleware)
    try:
        app.router.on_startup.append(_startup)
        app.router.on_shutdown.append(_shutdown)
    except AttributeError:
        app.add_event_handler("startup", _startup)
        app.add_event_handler("shutdown", _shutdown)
