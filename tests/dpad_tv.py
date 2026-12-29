"""Автоматичний прогін пульта ТВ (↑↓←→ / OK / «Назад») по сторінках нового вигляду кінозалу.

Що робить: піднімає сайт на ТИМЧАСОВІЙ базі (нова порожня + посіяні тестові дані; справжню не чіпає, у кінці все видаляє),
запускає headless Chrome (через CDP, без Playwright і без зайвих пакетів) у вигляді ТВ — UA «KinoTV/1 v15 TV»,
вікно 960×540 при DPR 2 (як WebView на 1080p), і справжніми натисканнями клавіш обходить кожну сторінку.

Для кожної сторінки перевіряє (див. check_* нижче):
  • початковий фокус стоїть на видимому елементі в межах екрана (не на смузі меню, не на «порожньому» місці);
  • кожне «↓» веде лише на видимі, не закриті й не декоративні елементи (лише a[href] / button / summary / поле / блок прокрутки);
  • усі фокусовані елементи сторінки досяжні стрілками (↓ і ←/→ по рядках), число натискань до низу розумне;
  • з найнижчого елемента ↑ доводить до смуги меню (на пункт поточного розділу), «Назад» одразу піднімає нагору;
  • смуга меню: лого не фокусується, порядок і склад пунктів, ←/→ не виходять за краї, «▦» відкривається/закривається;
  • немає горизонтальної прокрутки і бокової панелі (смуга меню зверху);
  • OK на пілюлях/рядках робить те, що треба (перемикає, кличе KinoTV.play, відкриває пошук для прибраних…).

Запуск (з теки проєкту, у venv сайту; потрібні fastapi, uvicorn, httpx, itsdangerous, discord.py як для tests/smoke.py):
    python tests/dpad_tv.py                # сторінки етапу 1: /kino, /kino/history (+?who=all, порожній стан)
    python tests/dpad_tv.py --extra        # + інформативно: каталог, роздачі, фільм, «Додати», Улюблене, Рейтинг
    python tests/dpad_tv.py --size 1920x1080 --shots shots-dpad   # інший екран; знімки кожної сторінки в теку
Код виходу 0 — усе гаразд, 1 — є помилки (таблиця «сторінка → OK / що не так» у кінці виводу).
Chrome шукається за змінною CHROME, потім у стандартних місцях Windows/Linux/macOS.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from types import SimpleNamespace

from fastapi import Request                       # на рівні модуля: FastAPI розпізнає тип за рядковою анотацією

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
os.chdir(BASE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:  # noqa: BLE001
    pass

TV_UA = "Mozilla/5.0 (Linux; Android 9; BRAVIA 4K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0 Safari/537.36 KinoTV/1 v15 TV"
DESK_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"

# ─── тимчасова база ────────────────────────────────────────────────────────────
TMP = tempfile.mkdtemp(prefix="vm-dpad-")
os.environ["DB_PATH"] = os.path.join(TMP, "t.db")           # нова база: схему створює bot.py при імпорті
os.environ["GUILD_ID"] = "5000"
DATA_DIR = os.path.join(BASE, "data")
DATA_EXISTED = os.path.isdir(DATA_DIR)                       # web.py кладе туди web_secret; якщо теки не було — приберемо

OWNER, OLYA, MAKS, IRYNA, SONYA, TARAS, ANDRII, IVAN, NEWBIE = 1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008, 1099
NAMES = {OWNER: "Олег", OLYA: "Оля", MAKS: "Макс", IRYNA: "Ірина", SONYA: "Соя", TARAS: "Тарас", ANDRII: "Андрій",
         IVAN: "Іван", NEWBIE: "Новачок"}


def seed(W, K, core) -> dict:
    """Тестові дані в тимчасовій базі: фільми, серіали, прибрані записи, історія на кілька тижнів, жива кімната."""
    gid = 5000
    now = int(time.time())
    db = core.db
    ids: dict = {}

    def item(title, year, kind, files=1, state="ready", prefix="Film", seasons=1):
        fs = []
        for i in range(files):
            src = f"{prefix}.S{i % seasons + 1:02d}E{i // seasons + 1:02d}.1080p.mkv" if kind == "series" else f"{prefix}.{year}.1080p.mkv"
            fs.append({"n": i, "src": src, "duration": 3000 if kind == "series" else 7200, "height": 1080, "width": 1920})
        db.x("INSERT INTO kino_items(guild_id, title, year, kind, state, meta, ts, ready_ts, size, added_by) VALUES(?,?,?,?,?,?,?,?,?,?)",
             (gid, title, year, kind, state, json.dumps({"files": fs}), now - 90000, now - 90000, 3 << 30, OWNER))
        iid = db.q("SELECT MAX(id) m FROM kino_items")[0]["m"]
        ids[title] = iid
        return iid

    item("Шерлок", 2010, "series", 4, prefix="Sherlock")
    item("Гра престолів", 2011, "series", 3, prefix="GoT")
    item("Чорне дзеркало", 2011, "series", 4, prefix="BlackMirror", seasons=2)
    for t, y in (("Королівство", 2015), ("Тіні забутих предків", 1965), ("Інтерстеллар", 2014),
                 ("Великий Лебовскі", 1998), ("Ла-Ла Ленд", 2016), ("Початок", 2010), ("Матриця", 1999), ("Гладіатор", 2000),
                 ("Джокер", 2019), ("Паразити", 2019), ("Оппенгеймер", 2023), ("Барбі", 2023)):
        item(t, y, "movie", prefix=t.split()[0])
    item("Дюна: Частина друга", 2024, "series", 3, prefix="Dune")      # серіал-заглушка: різні n в історії
    item("Кіборги", 2017, "movie", state="removed", prefix="Cyborgs")
    item("Залізне серце", 2023, "movie", state="removed", prefix="Iron")

    def w(uid, title, n, frac, day, hour=20):
        iid = ids[title]
        dur = 3000 if db.q("SELECT kind FROM kino_items WHERE id=?", (iid,))[0]["kind"] == "series" else 7200
        ts = now - day * 86400 - (day and hour * 3600 or 600 + n * 60)
        db.x("INSERT OR REPLACE INTO kino_watch(uid, item_id, n, pos, dur, ts) VALUES(?,?,?,?,?,?)",
             (uid, iid, n, int(dur * frac), dur, ts))

    # Сьогодні: розпочате (разом із друзями), досмотрене, наступна серія. Ключ запису в базі — (людина, фільм, серія):
    # кожна пара нижче унікальна, інакше пізніший запис затирає ранішій
    w(OWNER, "Шерлок", 3, 0.42, 0)
    w(OLYA, "Шерлок", 3, 0.40, 0)
    w(MAKS, "Шерлок", 3, 0.30, 0)
    w(OWNER, "Королівство", 0, 1.0, 0)
    w(OWNER, "Гра престолів", 0, 0.98, 0)               # → «Далі: S01E02» (серія 2 ще не почата)
    w(OLYA, "Інтерстеллар", 0, 0.5, 0)                   # лише в «Усіх»
    plan = [(1, "Тіні забутих предків", 0, 0.64), (1, "Початок", 0, 1.0), (2, "Інтерстеллар", 0, 0.72), (2, "Кіборги", 0, 1.0),
            (4, "Чорне дзеркало", 0, 1.0), (4, "Чорне дзеркало", 1, 1.0), (4, "Ла-Ла Ленд", 0, 1.0),
            (6, "Дюна: Частина друга", 0, 1.0), (7, "Великий Лебовскі", 0, 0.6), (7, "Залізне серце", 0, 0.1),
            (9, "Матриця", 0, 1.0), (10, "Шерлок", 0, 1.0), (10, "Шерлок", 1, 1.0), (11, "Гладіатор", 0, 0.3),
            (13, "Джокер", 0, 0.9), (14, "Паразити", 0, 1.0), (15, "Оппенгеймер", 0, 1.0),
            (16, "Барбі", 0, 0.5), (18, "Дюна: Частина друга", 1, 0.3), (20, "Дюна: Частина друга", 2, 0.99),
            (21, "Гра престолів", 2, 1.0), (22, "Шерлок", 2, 1.0), (25, "Чорне дзеркало", 1, 0.2)]
    seen = set()
    for i, (day, title, n, frac) in enumerate(plan):
        if title not in ids:
            continue
        w(OWNER, title, n, frac, day, 19 + i % 3)
        if i % 3 == 0:
            w((OLYA, MAKS, IRYNA, SONYA)[i % 4], title, n, 0.5, day, 19 + i % 3)
    for u, title in ((TARAS, "Матриця"), (ANDRII, "Початок"), (IVAN, "Королівство"), (TARAS, "Дюна: Частина друга"),
                     (ANDRII, "Інтерстеллар"), (IVAN, "Ла-Ла Ленд"), (IRYNA, "Гра престолів"), (SONYA, "Шерлок")):
        w(u, title, 0, 0.6, 3 + (u % 5))

    # люди й доступ (Discord API тут недоступний — каталог людей задаємо руками)
    W.dirs.members = {u: {"name": nm, "avatar": None, "roles": [1] if u == NEWBIE else [], "user": nm} for u, nm in NAMES.items()}
    W.dirs.role_names = {1: W.KINOLOH_ROLE}
    W.dirs.owner = OWNER
    W.dirs.guild_name = "Тест"
    W.dirs.ts = time.time() + 10 ** 7
    # власник колись вибрав СТАРИЙ вигляд: на ТВ усе одно має бути новий
    import kinonew
    kinonew.set_pref(OWNER, v="old", offer=now)
    # жива кімната на Афіші
    iid = ids["Шерлок"]
    K.rooms[(iid, 2)] = SimpleNamespace(peers={object(): OLYA, object(): MAKS}, away={}, now_pos=lambda: 2533.0, playing=True, by=0, hist=[], rate=1.0)
    return ids


SEED_H = ["%040x" % (0xA1B2C3D4E5F6 * (i + 3)) for i in range(7)]      # хеші фальшивих роздач


def seed2(W, K, core, ids: dict) -> None:
    """Дані етапу 2: роздачі (підміна qBittorrent), «Мій список» (і колишнє «Бажане»), журнал роздач, пошук TMDB."""
    import kino
    import kino_engine
    import kinorecs
    now = int(time.time())
    db = core.db
    names = [("Dune.Part.Two.2024.1080p.WEB-DL", "Дюна: Частина друга", 2024, 1.0), ("Oppenheimer.2023.1080p.BluRay", "Оппенгеймер", 2023, 1.0),
             ("Poor.Things.2023.1080p.WEB-DL", "Бідолашні створіння", 2023, 1.0), ("Anatomy.of.a.Fall.2023.1080p", "Анатомія падіння", 2023, 0.42),
             ("Past.Lives.2023.1080p.WEB-DL", "Минулі життя", 2023, 1.0), ("The.Holdovers.2023.1080p", "Ті, хто залишився", 2023, 1.0),
             ("Saltburn.2023.1080p.WEB-DL", "Солтберн", 2023, 1.0)]
    lst = []
    for i, (nm, title, year, pr) in enumerate(names):
        lst.append({"hash": SEED_H[i], "name": nm, "size": (3 + i) << 30, "progress": pr, "tid": None, "seeds": 10 + i, "leech": i,
                    "uploaded": (i + 1) << 28, "added": now - (i + 1) * 86400, "upspeed": 0, "iid": None, "save_path": "",
                    "meta": {"tmdb": {"title": title, "year": year, "poster": None, "overview": "Опис для тесту. " * 6, "id": None},
                             "toloka": {"genre": "Драма", "country": "США", "runtime": "2:00", "director": "Режисер"}}})
        ids["seed:" + title] = SEED_H[i]
    kino_engine.SEED_ON = True

    async def seed_list(_db):
        return lst
    kino_engine.seed_list = seed_list
    K._seed_cache["ts"] = 0

    async def seed_videos(h):
        return [{"i": 0, "name": "Film.mkv", "path": "x", "size": 1}]
    K.seed_videos = seed_videos

    async def seed_quality(x):
        return '<p>Якість: 1080p · H.264 · 5.1</p>'
    K.seed_quality = seed_quality

    async def tmdb_search(q, c):
        if "дюн" in q.lower() or "dune" in q.lower():
            return [{"id": 100 + i, "kind": "movie", "title": f"Дюна · варіант {i}", "original": "Dune", "year": 2000 + i,
                     "poster": None, "overview": ""} for i in range(5)]
        return []
    kino.tmdb_search = tmdb_search

    async def search_releases(q):
        if "Нема" in q:                                 # фільм, якого на Толоці нема
            return []
        return [kino.Release(title=f"{q} · реліз {i}", link="magnet:?xt=urn:btih:abc", size=(2 + i) << 30, seeders=20 - i * 6, peers=1,
                             details="", res=1080, ukr=1) for i in range(3)]
    K.search_releases = search_releases

    # улюблене: власник — 9 карток, Ірина відкрила свій список
    for i, (t, iid) in enumerate(list(ids.items())[:9]):
        if isinstance(iid, int):
            db.x("INSERT OR REPLACE INTO kino_later(uid, key, item_id, kind, tmdb_id, title, year, poster, ts) VALUES(?,?,?,?,?,?,?,?,?)",
                 (OWNER, f"k{iid}", iid, "movie", None, t, 2000 + i, None, now - i * 3600))
    for i in range(3):
        db.x("INSERT OR REPLACE INTO kino_later(uid, key, item_id, kind, tmdb_id, title, year, poster, ts) VALUES(?,?,?,?,?,?,?,?,?)",
             (IRYNA, f"movie:{500 + i}", None, "movie", 500 + i, f"Фільм Ірини {i}", 2010 + i, None, now - i * 600))
    import kinonew
    kinonew.set_pref(IRYNA, pub=1)
    kinonew.set_pref(OWNER, pub=1)
    # колишнє «Бажане» — переноситься в «Мій список», як на старті сайту
    for i in range(6):
        db.x("INSERT INTO kino_wish(guild_id, uid, title, year, release, link, details, size, seeders, tags, ts, state, votes) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (5000, (OLYA, MAKS, OWNER)[i % 3], f"Бажаний фільм {i}", 2020 + i, f"Release.{i}.1080p", "magnet:?xt=urn:btih:x", "",
              (2 + i) << 30, 5 + i, "1080p", now - i * 100, "open", json.dumps([OLYA, MAKS][: i % 3])))
    import kinofun
    kinofun.migrate_wishes()
    kinorecs.save_avail(db, "movie:500", "found")        # «є роздача» — пул рулетки
    kinorecs.save_avail(db, "movie:501", "none")
    # рейтинг роздач: журнал (без qBittorrent)
    for i in range(8):
        db.set_meta(f"seedlog:{'%040x' % (i + 77)}", json.dumps({"name": f"Seed.Name.{i}.2022.1080p", "up": (9 - i) << 30, "size": 4 << 30,
                                                              "added": now - i * 86400, "gone": 0 if i % 3 else now - 3600, "pct": 1.0}))


# ─── мінімальний клієнт CDP (WebSocket на stdlib, без зайвих пакетів) ───────────
class WS:
    def __init__(self, url: str) -> None:
        host, rest = url[5:].split("/", 1)
        h, p = host.split(":")
        self.s = socket.create_connection((h, int(p)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET /{rest} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(4096)
            if not chunk:                                   # Chrome закрив з'єднання під час рукостискання
                raise ConnectionError("CDP закрито до відповіді")
            buf += chunk
        if b" 101 " not in buf.split(b"\r\n")[0]:
            raise RuntimeError("WebSocket: " + buf[:80].decode(errors="replace"))
        self.extra = buf.split(b"\r\n\r\n", 1)[1]

    def _read(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            if self.extra:
                take, self.extra = self.extra[:n - len(out)], self.extra[n - len(out):]
                out += take
                continue
            chunk = self.s.recv(n - len(out))
            if not chunk:
                raise ConnectionError("CDP закрито")
            out += chunk
        return out

    def send(self, text: str) -> None:
        data = text.encode()
        head = bytearray([0x81])
        ln = len(data)
        head += bytes([0x80 | ln]) if ln < 126 else bytes([0x80 | 126]) + struct.pack(">H", ln) if ln < 65536 else bytes([0x80 | 127]) + struct.pack(">Q", ln)
        mask = os.urandom(4)
        self.s.sendall(bytes(head) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> str:
        msg = b""
        while True:
            b1, b2 = self._read(2)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(ln)
            op = b1 & 0x0F
            if op == 8:
                raise ConnectionError("CDP: close")
            if op in (1, 0, 2):
                msg += payload
                if b1 & 0x80:
                    return msg.decode()


class CDP:
    def __init__(self, ws: WS) -> None:
        self.ws, self.i, self.events = ws, 0, []

    def call(self, method: str, **params):
        self.i += 1
        mid = self.i
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        deadline = time.time() + 120                         # потік подій не має тримати виклик вічно
        while True:
            if time.time() > deadline:
                raise TimeoutError(f"CDP: {method} без відповіді 120 с")
            m = json.loads(self.ws.recv())
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})
            if "method" in m:
                self.events.append(m)

    def ev(self, expr: str):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            raise RuntimeError("JS: " + json.dumps(r["exceptionDetails"], ensure_ascii=False)[:400])
        return r["result"].get("value")


# ─── JS-помічники в сторінці ───────────────────────────────────────────────────
HELPERS = r"""
window.__dp = (function () {
  var FOC = 'a[href], button:not([disabled]), summary, input:not([type=hidden]):not([disabled]), select, textarea, [tabindex]';
  var n = 0;
  function shown(el) {
    if (el.closest('[hidden]')) return false;
    var d = el.closest('details:not([open])'); if (d && el.parentNode !== d) return false;
    var r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
  }
  function idOf(el) { if (!el.hasAttribute('data-dpid')) el.setAttribute('data-dpid', ++n); return +el.getAttribute('data-dpid'); }
  function real(el) {
    var t = el.tagName;
    if (t === 'A') { var h = el.getAttribute('href'); return !!h && h !== '#'; }
    return t === 'BUTTON' || t === 'SUMMARY' || t === 'INPUT' || t === 'SELECT' || t === 'TEXTAREA' || el.classList.contains('kn-scrl');
  }
  function desc(el) {
    if (!el || el === document.body || el === document.documentElement) return null;
    var r = el.getBoundingClientRect(), W = innerWidth, H = innerHeight, vis = r.width > 0 && r.height > 0 &&
      r.top >= -1 && r.left >= -1 && r.bottom <= H + 1 && r.right <= W + 1;
    var hit = null;
    if (r.width > 0 && r.height > 0) {
      hit = document.elementFromPoint(Math.max(1, Math.min(W - 1, r.left + r.width / 2)), Math.max(1, Math.min(H - 1, r.top + r.height / 2)));
    }
    var open = !hit || hit === el || el.contains(hit) || hit.contains(el);
    var txt = (el.getAttribute('aria-label') || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 42);
    return { id: idOf(el), tag: el.tagName, cls: String(el.className && el.className.baseVal !== undefined ? el.className.baseVal : el.className).slice(0, 50),
      href: el.getAttribute('href'), txt: txt, rail: !!el.closest('.kn-rail'), main: !!el.closest('.kn-main'),
      layer: !!el.closest('.kn-box, .kn-sov, dialog'), on: el.classList.contains('on'), start: el.hasAttribute('data-start'),
      real: real(el), vis: vis, free: open, t: Math.round(r.top), b: Math.round(r.bottom), l: Math.round(r.left), r: Math.round(r.right),
      iid: el.getAttribute('data-iid'), dn: el.getAttribute('data-n') };
  }
  function targets() {
    return Array.prototype.slice.call(document.querySelectorAll(FOC)).filter(function (el) { return (el.getAttribute('tabindex') !== '-1' || el.getAttribute('role') === 'tab') && shown(el); });
  }
  return {
    cur: function () { return desc(document.activeElement); },
    all: function () { return targets().map(desc); },
    rect: function (sel) { var e = document.querySelector(sel); if (!e) return null; var r = e.getBoundingClientRect(); return { l: r.left, t: r.top, r: r.right, b: r.bottom, id: idOf(e) }; },
    focusSel: function (sel, skip) { var l = document.querySelectorAll(sel), el = l[skip || 0]; if (!el) return null; el.focus({ preventScroll: true }); return desc(el); },
    focus: function (id) { var el = document.querySelector('[data-dpid="' + id + '"]'); if (el) el.focus({ preventScroll: true }); },
    byText: function (t) { var f = targets().filter(function (e) { return (e.getAttribute('aria-label') || e.textContent).replace(/\s+/g, ' ').trim().indexOf(t) === 0; }); return f.length ? desc(f[0]) : null; },
    metrics: function () {
      var rail = document.querySelector('.kn-rail'), rin = document.querySelector('.kn-rin'), main = document.querySelector('.kn-main');
      var rr = rail ? rail.getBoundingClientRect() : null, ri = rin ? rin.getBoundingClientRect() : null, mr = main ? main.getBoundingClientRect() : null;
      return { sy: Math.round(window.pageYOffset), sx: Math.round(window.pageXOffset), sh: document.documentElement.scrollHeight, sw: document.documentElement.scrollWidth,
        iw: innerWidth, ih: innerHeight, htmlTv: document.documentElement.classList.contains('tv'),
        railTop: rr ? Math.round(rr.top) : null, railW: rr ? Math.round(rr.width) : null, railH: rr ? Math.round(rr.height) : null,
        rinPos: rin ? getComputedStyle(rin).position : null, rinW: ri ? Math.round(ri.width) : null,
        mainLeft: mr ? Math.round(mr.left) : null, mainTop: mr ? Math.round(mr.top) : null,
        plays: window.__plays || [], url: location.pathname + location.search, errs: window.__errs || [] };
    }
  };
})();
"""

STUB = r"""
window.__errs = [];
window.addEventListener('error', function (e) { window.__errs.push(String(e.message) + ' @' + String(e.filename).split('/').pop() + ':' + e.lineno); });
window.__plays = [];
window.KinoTV = { isTv: function () { return true; }, version: function () { return 15; },
  play: function (a, b) { window.__plays.push(['play', a, b]); }, playSeed: function (h, i) { window.__plays.push(['seed', h, i]); },
  update: function () {} };
// банер «є нова версія програми» (у TV_UA стара v15) — як після «Продовжити без оновлення», інакше він тримає фокус на кожній сторінці
try { sessionStorage.setItem('kn-oldapp-done', '1'); } catch (e) {}
"""


# ─── прогін ────────────────────────────────────────────────────────────────────
class Run:
    def __init__(self, cdp: CDP, base: str, size: tuple, shots: str | None) -> None:
        self.c, self.base, self.size, self.shots = cdp, base, size, shots
        self.press_count = 0

    # навігація
    def load(self, path: str) -> None:
        self.c.events.clear()
        self.c.call("Page.navigate", url=self.base + path)
        t0 = time.time()
        while time.time() - t0 < 20:
            try:
                ok = self.c.ev("document.readyState === 'complete' && location.pathname + location.search === " + json.dumps(path))
            except RuntimeError:
                ok = False                                 # документ саме міняється
            if ok:
                break
            time.sleep(0.1)
        time.sleep(0.9)                                   # start() у kino2.js ставить фокус через 80 мс після load
        self.c.ev(HELPERS)
        self.settle()

    def ensure(self) -> None:
        if not self.c.ev("!!window.__dp"):
            self.c.ev(HELPERS)

    def settle(self, maxw: float = 2.0) -> None:
        self.ensure()
        t0, last, same = time.time(), None, 0
        while time.time() - t0 < maxw:
            y = self.c.ev("Math.round(window.pageYOffset)")
            same = same + 1 if y == last else 0
            if same >= 2:
                return
            last = y
            time.sleep(0.04)

    def press(self, key: str) -> dict | None:
        vk = {"ArrowDown": 40, "ArrowUp": 38, "ArrowLeft": 37, "ArrowRight": 39, "Enter": 13, "Escape": 27}[key]
        kw = dict(key=key, code=key, windowsVirtualKeyCode=vk, nativeVirtualKeyCode=vk)
        if key == "Enter":
            self.c.call("Input.dispatchKeyEvent", type="keyDown", text="\r", **kw)
        else:
            self.c.call("Input.dispatchKeyEvent", type="keyDown", **kw)
        self.c.call("Input.dispatchKeyEvent", type="keyUp", **kw)
        self.press_count += 1
        time.sleep(0.03)
        self.settle()
        return self.cur()

    def cur(self):
        self.ensure()
        return self.c.ev("window.__dp ? window.__dp.cur() : null")

    def m(self) -> dict:
        self.ensure()
        return self.c.ev("window.__dp.metrics()")

    def back(self):
        """«Назад» так, як його питає програма (MainActivity.goBack): window.knBack()."""
        r = self.c.ev("!!(window.knBack && knBack())")
        self.settle()
        return r

    def shot(self, name: str) -> None:
        if not self.shots:
            return
        os.makedirs(self.shots, exist_ok=True)
        name = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in name)
        d = self.c.call("Page.captureScreenshot", format="png")["data"]
        with open(os.path.join(self.shots, name + ".png"), "wb") as f:
            f.write(base64.b64decode(d))

    def set_cookie(self, uid: int | None) -> None:
        self.c.call("Network.clearBrowserCookies")
        if uid:
            self.c.call("Network.setCookie", name="vm_session", value=COOKIE(uid), url=self.base + "/")


COOKIE = None   # заповнюється в main()
GL: dict = {}   # core, K — для сценаріїв, що правлять тимчасову БД


def fmt(c) -> str:
    return "—" if not c else f'{c["tag"].lower()}.{c["cls"].split(" ")[0]}[{c["txt"][:24]}]'


def vis_problem(c, m, first_screen_ok=True) -> str | None:
    """Чи фокус на видимому елементі в межах екрана й чи тримає відступи від країв при прокрутці (правило 6)."""
    if not c:
        return "фокус нікуди не потрапив (body)"
    if not c["vis"]:
        return f"фокус поза екраном: {fmt(c)} top={c['t']} bottom={c['b']} (екран {m['ih']})"
    if not c["free"]:
        return f"фокус на закритому іншим елементом: {fmt(c)}"
    if m["sy"] > 0 and not c["rail"] and (c["b"] - c["t"]) < m["ih"] - 150:
        if c["t"] < 96 - 10:
            return f"фокус ближче 96 px до верху ({c['t']}): {fmt(c)}"
        if c["b"] > m["ih"] - 48 + 10:
            return f"фокус ближче 48 px до низу ({m['ih'] - c['b']}): {fmt(c)}"
    return None


def check_page(R: Run, name: str, path: str, expect: dict) -> dict:
    """Один сценарій: обхід сторінки пультом. Повертає {name, problems[], stats}."""
    P: list[str] = []
    st: dict = {}
    R.load(path)
    m0 = R.m()
    if R.c.ev("document.querySelectorAll('.kn-rail').length") != 1:
        P.append("нема смуги меню (.kn-rail)")
    # 0. каркас: смуга зверху, без бокової панелі, без горизонтальної прокрутки
    if not m0["htmlTv"]:
        P.append("на <html> нема класу tv")
    if m0["rinPos"] != "static" or m0["railTop"] != 0 or m0["railW"] < m0["iw"] - 2 or m0["rinW"] < m0["iw"] - 100:
        P.append(f"меню не зверху на всю ширину: rin={m0['rinPos']} top={m0['railTop']} w={m0['railW']}/{m0['iw']}")
    if m0["mainLeft"] is not None and m0["mainLeft"] > 4:
        P.append(f"вміст зсунуто вправо (бокова панель?): left={m0['mainLeft']}")
    if m0["sw"] > m0["iw"] + 1:
        P.append(f"горизонтальна прокрутка: {m0['sw']} > {m0['iw']}")
    if m0["errs"]:
        P.append("помилки JS: " + "; ".join(m0["errs"][:3]))
    R.shot(name.split(" ")[0].replace("/", "_") + "-0top")
    F = R.c.ev("window.__dp.all()")
    byid = {c["id"]: c for c in F}
    main_t = [c for c in F if c["main"] and not c["layer"]]
    rail_t = [c for c in F if c["rail"] and not c["layer"]]
    st["цілей"] = len(main_t)
    dec = [c for c in F if not c["real"]]
    if dec:
        P.append("декоративні цілі фокуса (без дії): " + ", ".join(fmt(c) for c in dec[:4]))
    logo = R.c.ev("(function(){var a=document.querySelector('.kn-logo'); return a ? a.getAttribute('tabindex') : 'none'})()")
    if logo != "-1":
        P.append(f"лого .kn-logo фокусується (tabindex={logo})")

    # 1. початковий фокус
    c0 = R.cur()
    start = next((c for c in main_t if c["start"]), None)
    if not c0 or c0["rail"]:
        P.append(f"початковий фокус не у вмісті: {fmt(c0)}")
    else:
        pr = vis_problem(c0, m0)
        if pr:
            P.append("початковий фокус: " + pr)
        if start and c0["id"] != start["id"]:
            P.append(f"початковий фокус {fmt(c0)}, а має бути {fmt(start)}")
    if expect.get("start") and c0 and expect["start"] not in (c0["txt"] + " " + (c0["cls"] or "")):
        P.append(f"початковий фокус {fmt(c0)} ≠ очікуваного «{expect['start']}»")

    # 2. вниз до упору (+ крок убік у кожному рядку)
    maxn = len(main_t) * 2 + 40
    visited: dict = {}
    if c0:
        visited[c0["id"]] = c0
    stuck, downs, side_restores = 0, 0, 0
    bottom = c0
    state = {"prev": (c0["id"] if c0 else None, R.m()["sy"])}
    walked: set = set()                                       # елементи, чий рядок уже пройдено ←/→

    def landed(n, sym):
        """Перевірки елемента, на який потрапили: у списку цілей, справжня дія, видимий, у межах екрана."""
        # «Прибрати» під карткою «Продовжити» з'являється лише разом із фокусом картки, тож у початковому списку його нема
        if n["id"] not in byid and n["id"] not in visited and not n["txt"].startswith("Прибрати з «Продовжити»"):
            P.append(f"{sym} вивело на елемент поза списком цілей: {fmt(n)}")
        if not n["real"]:
            P.append(f"{sym} вивело на декоративний елемент: {fmt(n)}")
        pr = vis_problem(n, R.m())
        if pr:
            P.append(f"{sym}: {pr}")

    def side_walk(c):
        """←/→ по рядку до країв: усі елементи рядка досяжні, на краю стоїмо, у смугу меню не вистрибуємо."""
        nonlocal side_restores
        for key, back in (("ArrowRight", "ArrowLeft"), ("ArrowLeft", "ArrowRight")):
            steps, pos_id, sym = 0, c["id"], ("→" if key == "ArrowRight" else "←")
            for _ in range(40):
                n = R.press(key)
                if not n or n["id"] == pos_id:            # край рядка: стоїмо
                    break
                if n["rail"]:
                    P.append(f"{sym} вистрибнуло зі вмісту в смугу меню: {fmt(n)}")
                    break
                landed(n, sym)
                visited[n["id"]] = n
                pos_id = n["id"]
                steps += 1
            for _ in range(steps):
                R.press(back)
            cc = R.cur()
            if not cc or cc["id"] != c["id"]:
                side_restores += 1
                R.c.ev(f"window.__dp.focus({c['id']})")
                R.settle()
        state["prev"] = (c["id"], R.m()["sy"])

    if c0 and not c0["rail"]:
        walked.add(c0["id"])
        side_walk(c0)
    for _ in range(maxn):
        c = R.press("ArrowDown")
        m = R.m()
        now = (c["id"] if c else None, m["sy"])
        if c:
            landed(c, "↓")
        if m["sx"] != 0:
            P.append(f"сторінка зсунулась вбік (scrollX={m['sx']})")
        if now == state["prev"]:
            stuck += 1
            if stuck >= 2:
                break
            continue
        stuck = 0
        downs += 1
        if m["sy"] < state["prev"][1] - 2:
            P.append(f"↓ прокрутило сторінку вгору: {state['prev'][1]} → {m['sy']} (фокус {fmt(c)}) — рух вниз має бути монотонним")
        if c:
            visited[c["id"]] = c
            bottom = c
        state["prev"] = now
        # Рядок проходимо раз. На вкладці ↓ гортає сторінку, а фокус лишається: повторний ←/→ перемикав би вкладки різної
        # висоти, сторінка вкорочувалась і відскакувала, і обхід «↓» не закінчувався ніколи (людина ←/→ тут не тисне).
        if c and not c["rail"] and c["id"] not in walked:
            walked.add(c["id"])
            side_walk(c)
    st["↓ натискань"] = downs
    st["низ"] = fmt(bottom)
    R.shot(name.split(" ")[0].replace("/", "_") + "-1bottom")
    mb = R.m()
    if mb["sh"] > mb["ih"] + 4 and mb["sy"] + mb["ih"] < mb["sh"] - 4:
        P.append(f"до самого низу не дійшли: scrollY={mb['sy']}+{mb['ih']} < {mb['sh']}")
    if downs > max(len(main_t) + 10, 14):                       # ≈ одне натискання на рядок/ціль (з запасом на блоки .kn-scrl)
        P.append(f"забагато натискань до низу: {downs} при {len(main_t)} цілях")

    # 3. з низу — вгору до меню
    ups, steps_max = 0, len(main_t) * 2 + 40
    cu = R.cur()
    for _ in range(steps_max):
        cu = R.press("ArrowUp")
        ups += 1
        m = R.m()
        if cu and cu["rail"]:
            break
        if cu:
            landed(cu, "↑")
            visited[cu["id"]] = cu
    st["↑ натискань"] = ups
    if not cu or not cu["rail"]:
        P.append("↑ з низу не довело до смуги меню")
    else:
        if expect.get("rail") and expect["rail"] not in cu["txt"]:
            P.append(f"↑ довело до «{cu['txt']}», а має бути пункт «{expect['rail']}»")
        if not cu["on"] and expect.get("rail"):
            P.append(f"пункт «{cu['txt']}» не підкреслений (.on)")
    if R.m()["sy"] != 0:
        P.append(f"у меню сторінка не на початку (scrollY={R.m()['sy']})")
    # ↓ зі смуги — туди, звідки пішли
    cd = R.press("ArrowDown")
    if not cd or cd["rail"]:
        P.append("↓ зі смуги меню не повернув у вміст")

    # усі цілі досяжні: що не зустрілось на шляху — шукаємо стрілками від уже відвіданих (напр. другий рядок плиток збоку від банера)
    lost = [c for c in main_t if c["id"] not in visited]
    if lost:
        queue, seen_src, t_bfs = [c for c in visited.values() if not c["rail"] and c["id"] in byid], set(), time.time()
        while queue and lost and time.time() - t_bfs < 45:          # пошук недосяжного обмежено за часом
            src = queue.pop(0)
            if src["id"] in seen_src:
                continue
            seen_src.add(src["id"])
            for key in ("ArrowDown", "ArrowUp", "ArrowRight", "ArrowLeft"):
                R.c.ev(f"window.__dp.focus({src['id']})")
                R.settle()
                n = R.press(key)
                if n and n["id"] not in visited and n["id"] in byid and not n["rail"]:
                    visited[n["id"]] = n
                    queue.append(n)
            lost = [c for c in main_t if c["id"] not in visited]
    if lost:
        P.append(f"недосяжні пультом ({len(lost)} з {len(main_t)}): " + ", ".join(fmt(c) for c in lost[:4]))

    # 4. «Назад» з низу
    for _ in range(maxn):                                     # знову вниз (швидко)
        a = R.cur()
        b = R.press("ArrowDown")
        if b and a and b["id"] == a["id"] and R.m()["sy"] + R.m()["ih"] >= R.m()["sh"] - 4:
            break
    deep = R.m()["sy"]
    r = R.back()
    mb2 = R.m()
    cb = R.cur()
    if deep > 0:
        if not r:
            P.append("«Назад» з прокрученої сторінки не повернув true (програма пішла б на попередню сторінку)")
        elif mb2["sy"] != 0:
            P.append(f"«Назад» не прокрутив нагору (scrollY={mb2['sy']})")
        elif not cb or cb["rail"] or (start and cb["id"] != start["id"]):
            P.append(f"після «Назад» фокус {fmt(cb)}, а має бути початковий елемент")
    st["прокрутка вниз, px"] = deep
    if cb and not cb["rail"]:
        # ↑ ще раз — меню
        k = 0
        while k < 6:
            cu = R.press("ArrowUp")
            k += 1
            if cu and cu["rail"]:
                break
        if not cu or not cu["rail"]:
            P.append(f"після «Назад» ↑ не довело до меню за 6 натискань")
        else:
            st["після Назад ↑ до меню"] = k
    # 5. «Назад» нагорі — на сторінці без шару не перехоплюється (крім Афіші: «натисни ще раз»)
    R.load(path)
    r2 = R.back()
    if expect.get("home"):
        if not r2:
            P.append("Афіша: перше «Назад» нагорі має показати «ще раз для виходу» (true)")
        else:
            r3 = R.back()
            if r3:
                P.append("Афіша: друге «Назад» має віддати вихід програмі (false)")
    elif r2:
        P.append("«Назад» нагорі перехоплено сторінкою — програма не зможе піти на попередню")
    if expect.get("far"):                                    # службові сторінки з єдиною дією внизу чи без дій: початковий фокус/меню/«Назад» — інакше
        skip = ("початковий фокус", "меню не зверху", "«Назад» не прокрутив", "«Назад» нагорі", "↑ з низу", "↓ зі смуги", "↓ прокрутило")
        P = [x for x in P if not x.startswith(skip)]
    return {"name": name, "problems": P, "stats": st}


def check_rail(R: Run) -> list[str]:
    """Смуга меню: склад, порядок, краї, «▦» (відкрити, ↓ по пунктах, «Назад» закриває і повертає фокус)."""
    P: list[str] = []
    R.load("/kino/history")
    R.press("ArrowUp"); R.press("ArrowUp")
    c = R.cur()
    if not c or not c["rail"]:
        P.append("не вдалось потрапити у смугу меню")
        return P
    # ← до упору, потім → до упору
    seq = []
    for _ in range(20):
        n = R.press("ArrowLeft")
        if not n or n["id"] == c["id"]:
            break
        c = n
    seq.append(c)
    for _ in range(20):
        n = R.press("ArrowRight")
        if not n or n["id"] == c["id"]:
            break
        c = n
        seq.append(c)
    labels = [x["txt"] for x in seq]
    want = ["Афіша", "Каталог", "Добірки", "Роздаємо", "Історія", "Пошук", "Додати фільм", "Ще", "Світла тема"]
    got = [next((w for w in want if t.startswith(w)), t) for t in labels]
    if got != want:
        P.append(f"пункти смуги {got}, а має бути {want}")
    if any(x["txt"].startswith("Кінозал") for x in seq):
        P.append("лого входить у обхід смуги")
    xs = [x["l"] for x in seq]
    if xs != sorted(xs):
        P.append(f"пункти смуги не зліва направо: {xs}")
    # ширина не стрибає при фокусі: міряємо перший і останній пункт у стані фокуса й без нього
    w_focus = R.c.ev("(function(){var a=document.activeElement.getBoundingClientRect(); return Math.round(a.width)})()")
    if w_focus > 90 and seq[-1]["txt"].startswith("Світла"):
        P.append(f"кнопка теми розширюється при фокусі ({w_focus} px) — смуга «стрибає»")
    # ▦ «Ще»
    more = next((x for x in seq if x["txt"].startswith("Ще")), None)
    if more:
        R.c.ev(f"window.__dp.focus({more['id']})")
        R.settle()
        w1 = R.c.ev("Math.round(document.activeElement.getBoundingClientRect().width)")
        if w1 > 70:
            P.append(f"▦ розширюється при фокусі ({w1} px)")
        R.press("Enter")
        time.sleep(0.2)
        items = R.c.ev("window.__dp.all().filter(function(x){return x.layer;})")
        first = R.cur()
        if not first or not first["layer"]:
            P.append(f"після OK на ▦ фокус не в меню: {fmt(first)}")
        else:
            labels = [i["txt"] for i in items]
            if len(labels) < 5:
                P.append(f"у меню «Ще» лише {len(labels)} пунктів: {labels}")
            if any("старий вигляд" in t.lower() for t in labels):
                P.append("у меню «Ще» на ТВ є «Повернути старий вигляд»")
            if not any(t.startswith("Вийти") for t in labels):
                P.append("у меню «Ще» нема «Вийти»")
            if any(("Статистика роздач" in t and ("технічні деталі" in t)) for t in labels):
                P.append("у меню «Ще» лишились описи-підзаголовки")
            seen = [first["txt"]]
            for _ in range(len(items) + 2):
                n = R.press("ArrowDown")
                if not n or not n["layer"]:
                    P.append(f"↓ у меню «Ще» вивело за межі меню: {fmt(n)}")
                    break
                if n["txt"] == seen[-1]:
                    break
                seen.append(n["txt"])
            if len(seen) != len(items):
                P.append(f"↓ у меню «Ще» дійшло до {len(seen)} з {len(items)} пунктів")
            n = R.press("ArrowUp")
            for _ in range(len(items)):
                n2 = R.press("ArrowUp")
                if n2 and n and n2["id"] == n["id"]:
                    break
                n = n2
            if not n or not n["layer"]:
                P.append("↑ з меню «Ще» вийшло за його межі")
            ret = R.back()
            cr = R.cur()
            if not ret:
                P.append("«Назад» не закрило меню «Ще»")
            elif not cr or not cr["txt"].startswith("Ще"):
                P.append(f"після закриття меню фокус {fmt(cr)}, а має бути на ▦")
    return P


def check_history_actions(R: Run, ids: dict) -> list[str]:
    """OK на пілюлях і рядках історії: ▶ → KinoTV.play, «Далі» → плеєр з наступної серії, прибрані → пошук, пілюлі — лише по OK."""
    P: list[str] = []
    R.load("/kino/history")
    rows = [c for c in R.c.ev("window.__dp.all()") if "kn-hrow" in c["cls"]]
    if not rows:
        return ["рядків історії нема"]
    inner = R.c.ev("document.querySelectorAll('.kn-hrow a, .kn-hrow button, .kn-hrow [tabindex]').length")
    if inner:
        P.append(f"у рядках історії є вкладені цілі фокуса: {inner}")
    labels = R.c.ev("Array.prototype.map.call(document.querySelectorAll('.kn-hrow .kn-hra'), function(e){return e.textContent})")
    if not any(t.startswith("з ") for t in labels):
        P.append(f"нема рядка «▶ з …»: {labels[:6]}")
    if not any(t.startswith("Далі: S") for t in labels):
        P.append(f"нема рядка «Далі: SxxExx»: {labels[:6]}")
    if "Прибрали" not in labels:
        P.append("прибраних фільмів у списку нема")
    # ▶ рядок → KinoTV.play (і лишаємось на сторінці)
    for sel, what in (("a.kn-hrow.kn-go[data-iid]", "▶/Далі"),):
        for skip in (0, 1):
            c = R.c.ev(f"window.__dp.focusSel('{sel}', {skip})")
            if not c:
                P.append(f"нема рядка {what} №{skip + 1}")
                continue
            R.settle()
            n0 = len(R.m()["plays"])
            url0 = R.m()["url"]
            R.press("Enter")
            time.sleep(0.3)
            m = R.m()
            if len(m["plays"]) != n0 + 1 or m["plays"][-1][0] != "play" or str(m["plays"][-1][1]) != c["iid"] or str(m["plays"][-1][2]) != c["dn"]:
                P.append(f"OK на «{c['txt'][:34]}» не викликав KinoTV.play({c['iid']}, {c['dn']}): {m['plays']}")
            if m["url"] != url0:
                P.append(f"OK на ▶-рядку ще й перейшов на {m['url']}")
    # «Далі: S…» веде на наступну серію (ep n=1 «Гри престолів»)
    nxt = R.c.ev("(function(){var a=Array.prototype.filter.call(document.querySelectorAll('a.kn-hrow'), function(e){return /Далі/.test(e.textContent)})[0]; return a ? [a.getAttribute('href'), a.getAttribute('data-iid'), a.getAttribute('data-n')] : null})()")
    if nxt and (nxt[0] != f"/kino/{ids['Гра престолів']}?n=1" or nxt[2] != "1"):
        P.append(f"«Далі» веде на {nxt}, а має бути серія n=1 «Гри престолів»")
    # без програми (нема KinoTV.play) OK на ▶-рядку — звичайний перехід по href
    R.c.ev("window.KinoTV.play = undefined")
    R.c.ev("window.__dp.focusSel('a.kn-hrow.kn-go[data-iid]', 0)")
    R.settle()
    R.press("Enter")
    time.sleep(1.2)
    if not R.m()["url"].startswith("/kino/") or "history" in R.m()["url"]:
        P.append(f"без KinoTV.play OK на ▶-рядку не відкрив сторінку фільму: {R.m()['url']}")
    # прибрані → пошук за назвою
    R.load("/kino/history")
    c = R.c.ev("window.__dp.focusSel('a.kn-hrow.kn-gone', 0)")
    if not c:
        P.append("нема рядка «Прибрали»")
    else:
        R.settle()
        R.press("Enter")
        time.sleep(1.2)
        u = R.m()["url"]
        if not u.startswith("/kino/find?q="):
            P.append(f"OK на «Прибрали» → {u}, а має бути /kino/find?q=…")
    # пілюля «Усіх»: від самого фокуса не перемикається, по OK — так
    R.load("/kino/history")
    c = R.c.ev("window.__dp.focusSel('.kn-seg a[href*=\"who=all\"]', 0)")
    if not c:
        P.append("нема пілюлі «Усіх»")
    else:
        R.settle()
        u0 = R.m()["url"]
        time.sleep(0.5)
        if R.m()["url"] != u0:
            P.append("пілюля «Усіх» перемикається від самого фокуса (має — лише по OK)")
        R.press("Enter")
        time.sleep(1.5)
        if "who=all" not in R.m()["url"]:
            P.append(f"OK на «Усіх» не перемкнув: {R.m()['url']}")
        else:
            c = R.cur()
            if not c or c["href"] != "/kino/history?who=all":      # правило 11: після перезавантаження фокус лишається на натиснутій пілюлі
                P.append(f"після перемикання на «Усіх» фокус {fmt(c)}, а має бути та сама пілюля")
    # порожній стан: OK на «Обрати, що подивитись» → каталог
    R.set_cookie(NEWBIE)
    R.load("/kino/history")
    c = R.cur()
    if not c or "Обрати" not in c["txt"]:
        P.append(f"порожній стан: початковий фокус {fmt(c)}")
    else:
        R.press("Enter")
        time.sleep(1.2)
        if not R.m()["url"].startswith("/kino/catalog"):
            P.append(f"OK на «Обрати, що подивитись» → {R.m()['url']}")
    R.set_cookie(OWNER)
    return P


def check_return_focus(R: Run) -> list[str]:
    """Повернення на той самий елемент: рядок історії → фільм → «Назад» (історія браузера) → фокус на тому ж рядку."""
    P: list[str] = []
    R.load("/kino/history")
    c = R.c.ev("window.__dp.focusSel('a.kn-hrow:not([data-iid]):not(.kn-gone)', 2)")
    if not c:
        return ["не знайшов рядок «Ще раз» для перевірки повернення"]
    R.settle()
    c = R.cur()
    R.press("Enter")
    time.sleep(1.5)
    if "history" in R.m()["url"]:
        P.append("OK на «Ще раз» не відкрив фільм")
    R.c.ev("history.back()")
    time.sleep(1.8)
    R.settle()
    r = R.cur()
    if not r or r["href"] != c["href"]:
        P.append(f"після повернення фокус {fmt(r)} ({r and r['href']}), а був {c['href']}")
    else:
        pr = vis_problem(r, R.m())
        if pr:
            P.append("після повернення: " + pr)
    return P


def check_scrl(R: Run) -> list[str]:
    """Блок довгого тексту (.kn-scrl): ↓ спершу гортає всередині, фокус не застрягає і йде далі."""
    P: list[str] = []
    R.load("/__dpad/scrl")
    c = R.cur()
    if not c:
        return ["нема початкового фокуса"]
    seq = []
    for _ in range(30):
        n = R.press("ArrowDown")
        if not n:
            break
        info = R.c.ev("(function(){var e=document.activeElement; return [e.className, e.scrollTop, e.scrollHeight-e.clientHeight]})()")
        seq.append((fmt(n), info[1], info[2]))
        if "Після" in n["txt"]:
            break
    names = [s[0] for s in seq]
    if not any("Після" in n for n in names):
        P.append(f"↓ не вийшов із блоку тексту до кнопки після нього: {seq[-3:]}")
    inside = [s for s in seq if "kn-scrl" in s[0]]
    if not inside:
        P.append("блок .kn-scrl не отримав фокус")
    else:
        if inside[-1][1] < inside[-1][2] - 3:
            P.append(f"фокус пішов далі, не дочитавши блок: scrollTop={inside[-1][1]} з {inside[-1][2]}")
        if len(inside) > 12:
            P.append(f"забагато натискань у блоці тексту: {len(inside)}")
    # назад угору: ↑ гортає блок вгору і лише тоді іде до попереднього
    up = []
    for _ in range(30):
        n = R.press("ArrowUp")
        if not n:
            break
        up.append(fmt(n))
        if "Кнопка" in n["txt"] or n["rail"]:
            break
    if not up or ("Кнопка" not in (R.cur() or {"txt": ""})["txt"] and not (R.cur() or {"rail": False})["rail"]):
        P.append(f"↑ не вибрався з блоку тексту: {up[-3:]}")
    return P


# ─── етап 2: екранна клавіатура, вкладки фільму, діалоги, картки Афіші ─────────────
def goto_key(R: Run, sel: str, maxn: int = 70) -> bool:
    """Пультом дійти до елемента sel (↑↓←→ за положенням); True — стоїмо на ньому."""
    for _ in range(maxn):
        tgt = R.c.ev(f"window.__dp.rect({json.dumps(sel)})")
        cur = R.cur()
        if not tgt:
            return False
        if cur and cur["id"] == tgt["id"]:
            return True
        if not cur:
            return False
        cx, cy = (cur["l"] + cur["r"]) / 2, (cur["t"] + cur["b"]) / 2
        tx, ty = (tgt["l"] + tgt["r"]) / 2, (tgt["t"] + tgt["b"]) / 2
        if abs(ty - cy) > 14:
            key = "ArrowDown" if ty > cy else "ArrowUp"
        else:
            key = "ArrowRight" if tx > cx else "ArrowLeft"
        before = cur["id"]
        n = R.press(key)
        if n and n["id"] == before:                       # стоїмо: інший напрямок
            alt = ("ArrowRight" if tx > cx else "ArrowLeft") if key in ("ArrowDown", "ArrowUp") else ("ArrowDown" if ty > cy else "ArrowUp")
            n = R.press(alt)
            if n and n["id"] == before:
                return False
    return False


def type_keys(R: Run, text: str) -> list[str]:
    P: list[str] = []
    for ch in text:
        k = "space" if ch == " " else ch
        if not goto_key(R, f'.kn-kbd [data-k="{k}"]'):
            P.append(f"пультом не дійшов до клавіші «{ch}»: {fmt(R.cur())}")
            return P
        R.press("Enter")
    return P


def check_keyboard(R: Run) -> list[str]:
    """Пошук: екранна клавіатура — відкрити, набрати літери (пультом), ⌫, результати праворуч, «Назад», «нічого немає», EN."""
    P: list[str] = []
    R.set_cookie(OWNER)
    R.load("/kino")
    if not R.c.ev("!!window.__dp.focusSel('.kn-rail a[data-kn=search]', 0)"):
        return ["нема пункту «Пошук» у смузі"]
    R.settle()
    R.press("Enter")
    time.sleep(0.5)
    c = R.cur()
    if R.c.ev("document.getElementById('knsov').hidden"):
        return ["OK на «Пошук» не відкрив оверлей"]
    if not c or c.get("tag") != "BUTTON" or "kn-key" not in c["cls"]:
        P.append(f"після відкриття фокус не на клавіші: {fmt(c)}")
    if R.c.ev("document.activeElement.id === 'knq' || document.activeElement.tagName === 'INPUT'"):
        P.append("поле вводу отримало фокус (має бути лише «табло»)")
    if R.c.ev("document.getElementById('knq').readOnly") is not True:
        P.append("поле вводу не readonly — на ТВ з'явиться системна клавіатура")
    nk = R.c.ev("document.querySelectorAll('.kn-kbd .kn-key').length")
    if nk < 40:
        P.append(f"клавіш замало: {nk}")
    R.shot("kbd-open")
    P += type_keys(R, "дюн")
    val = R.c.ev("document.getElementById('knq').value")
    if val != "дюн":
        P.append(f"набрано «{val}», а мало бути «дюн»")
    time.sleep(0.9)
    nres = R.c.ev("document.querySelectorAll('#knres a.kn-r').length")
    if nres < 2:
        P.append(f"результатів за «дюн» {nres}, очікував ≥ 2 (у нас + TMDB)")
    R.shot("kbd-typing")
    # ⌫
    if goto_key(R, '.kn-kbd [data-k="del"]'):
        R.press("Enter")
        if R.c.ev("document.getElementById('knq').value") != "дю":
            P.append("⌫ не стер літеру")
        R.press("ArrowLeft") if False else None
    else:
        P.append("до «⌫ стерти» не дійшов")
    time.sleep(0.6)
    # з правого краю клавіатури → результати; ← назад у клавіатуру; ↑↓ не виходять із шару
    goto_key(R, '.kn-kbd [data-k="ж"]')
    seen_res = False
    for _ in range(3):
        n = R.press("ArrowRight")
        if n and R.c.ev("!!document.activeElement.closest('#knres')"):
            seen_res = True
            break
    if not seen_res:
        P.append("→ з правого краю клавіатури не привело до результатів")
    else:
        for _ in range(8):
            n = R.press("ArrowDown")
            if n and not R.c.ev("!!document.activeElement.closest('.kn-sov')"):
                P.append(f"↓ у результатах вивело за межі оверлея: {fmt(n)}")
                break
            pr = vis_problem(n, R.m())
            if pr:
                P.append("результати: " + pr)
                break
        for _ in range(8):
            R.press("ArrowUp")
        n = R.press("ArrowLeft")
        if not (n and n["tag"] == "BUTTON" and "kn-key" in n["cls"]):
            P.append(f"← з результату не повернув на клавіатуру: {fmt(n)}")
    # «Назад» закриває й повертає фокус на «Пошук»
    if not R.back() or not R.c.ev("document.getElementById('knsov').hidden"):
        P.append("«Назад» не закрив пошук")
    c = R.cur()
    if not c or "Пошук" not in c["txt"]:
        P.append(f"після «Назад» фокус {fmt(c)}, а має бути «Пошук»")
    # знову: текст пам'ятається; OK на результат веде на сторінку
    R.press("Enter")
    time.sleep(0.6)
    if R.c.ev("document.getElementById('knq').value") != "дю":
        P.append("набраний текст не запам'ятався до наступного відкриття")
    time.sleep(0.8)
    first = R.c.ev("(function(){var a=document.querySelector('#knres a.kn-r:not(.kn-rec)'); return a ? a.getAttribute('href') : null})()")
    if first:
        R.c.ev("window.__dp.focusSel('#knres a.kn-r:not(.kn-rec)', 0)")
        R.settle()
        R.press("Enter")
        time.sleep(1.2)
        if not R.m()["url"].startswith(("/kino/", "/kino/t/")):
            P.append(f"OK на результат не відкрив сторінку: {R.m()['url']}")
    else:
        P.append("нема результатів для OK")
    # «нічого немає» + розкладка EN
    R.load("/kino")
    R.c.ev("window.__dp.focusSel('.kn-rail a[data-kn=search]', 0)")
    R.settle()
    R.press("Enter")
    time.sleep(0.4)
    R.c.ev("sessionStorage.removeItem('knsq'); document.getElementById('knq').value=''")
    if goto_key(R, '.kn-kbd [data-k="lang:en"]'):
        R.press("Enter")
        if R.c.ev("document.querySelector('.kn-kbd').getAttribute('data-lang')") != "en":
            P.append("«EN» не перемкнув розкладку")
        P += type_keys(R, "zzq")
        time.sleep(1.0)
        if not R.c.ev("!!document.querySelector('#knres .kn-snone')"):
            P.append("стан «нічого не знайшли» не показано")
        else:
            R.c.ev("window.__dp.focusSel('#knres .kn-snone a', 0)")
            R.settle()
            R.shot("kbd-nothing")
            R.press("Enter")
            time.sleep(1.2)
            if not R.m()["url"].startswith("/kino/manage?q="):
                P.append(f"«Шукати на Толоці» → {R.m()['url']}")
    else:
        P.append("до «EN» не дійшов")
    return P


def check_film_ui(R: Run, ids: dict) -> list[str]:
    """Сторінка серіалу: ▶ і ⋯ (без «Наступної серії» та VLC), вкладки перемикаються від фокуса, блоки .kn-scrl, сезони, діалог видалення."""
    P: list[str] = []
    R.set_cookie(OWNER)
    sh = ids["Шерлок"]
    R.load(f"/kino/{sh}")
    c = R.cur()
    if not c or c["id"] != R.c.ev("window.__dp.rect('#knplay')")["id"]:
        P.append(f"початковий фокус {fmt(c)}, а має бути ▶")
    acts = R.c.ev("Array.prototype.map.call(document.querySelectorAll('.kn-acts > a, .kn-acts > button, .kn-acts > details > summary, .kn-acts > form > button'), function(e){return e.textContent.trim()})")
    if len(acts) != 2:
        P.append(f"у ряду дій {len(acts)} цілі: {acts} (очікував ▶ і ⋯)")
    if "Наступна" in " ".join(acts):
        P.append("біля ▶ є «Наступна серія ›»")
    # ▶ → ⋯ → меню
    n = R.press("ArrowRight")
    if not n or "⋯" not in n["txt"] and n["tag"] != "SUMMARY":
        P.append(f"→ з ▶ не привело на ⋯: {fmt(n)}")
    R.press("Enter")
    time.sleep(0.3)
    menu = R.c.ev("Array.prototype.map.call(document.querySelectorAll('details.kn-dots[open] .kn-menu a, details.kn-dots[open] .kn-menu button'), function(e){return e.textContent.trim()})")
    if any("VLC" in m for m in menu):
        P.append(f"у меню ⋯ є VLC: {menu}")
    if not any("Прибрати з мого списку" in m for m in menu):
        P.append(f"у меню ⋯ нема «Прибрати з мого списку» (Шерлок у списку): {menu}")
    if R.c.ev("!!document.querySelector('.kn-menu .k-del') && document.querySelector('.kn-menu .k-del').getClientRects().length"):
        P.append("«Видалити з кінозалу» видно на ТВ (kino.css ховає .tv .k-del — пультом видаляти не можна)")
    c = R.cur()
    if not c or not R.c.ev("!!document.activeElement.closest('.kn-menu')"):
        P.append(f"після відкриття ⋯ фокус не в меню: {fmt(c)}")
    R.shot("film-menu")
    # «Прибрати з мого списку»: OK відправляє форму одразу (зворотна дія — без діалогу)
    if R.c.ev("!!document.querySelector('details.kn-dots[open]')"):
        R.back()
    c = R.cur()
    if not c or "⋯" not in c["txt"] and c["tag"] != "SUMMARY":
        P.append(f"після закриття меню фокус {fmt(c)}, а має бути ⋯")
    # вкладки: від ▶ вниз → вибрана вкладка; → / ← перемикають без OK
    R.c.ev("window.__dp.focusSel('#knplay', 0)")
    R.settle()
    n = R.press("ArrowDown")
    if not n or "kn-tab" not in n["cls"]:
        P.append(f"↓ з ▶ не привело на вкладку: {fmt(n)}")
    else:
        sel0 = R.c.ev("document.querySelector('.kn-tab[aria-selected=true]').dataset.tab")
        seq = [sel0]
        for _ in range(6):
            n = R.press("ArrowRight")
            seq.append(R.c.ev("document.querySelector('.kn-tab[aria-selected=true]').dataset.tab"))
            vis = R.c.ev("Array.prototype.filter.call(document.querySelectorAll('.kn-pane'), function(p){return !p.hidden}).map(function(p){return p.dataset.pane})")
            if vis != [seq[-1]]:
                P.append(f"вкладка {seq[-1]}: видимі панелі {vis}")
        if seq[:5] != ["eps", "about", "quality", "who", "log"] or seq[5] != "log":
            P.append(f"порядок вкладок за → : {seq}")
        for _ in range(6):
            R.press("ArrowLeft")
        # Блок ловить фокус, лише коли є що гортати (scrlMark). Короткий «Про»: ↓ з вкладки гортає сторінку, увесь текст видно
        R.press("ArrowRight")
        SCRL = "(function(){var e=document.querySelector('#knpane-%s .kn-scrl'), r=e.getBoundingClientRect(); return {over: e.scrollHeight - e.clientHeight, foc: e.getAttribute('tabindex') === '0', t: r.top, b: r.bottom, st: e.scrollTop}})()"
        s = R.c.ev(SCRL % "about")
        if s["over"] > 2:
            P.append(f"короткий опис «Про» не вміщається у блок ({s['over']} px сховано)")
        if s["foc"]:
            P.append("короткий блок «Про» ловить фокус, хоч гортати нічого")
        for _ in range(3):
            n = R.press("ArrowDown")
        s, m = R.c.ev(SCRL % "about"), R.m()
        if not n or "kn-tab" not in n["cls"] or s["t"] < 0 or s["b"] > m["ih"]:
            P.append(f"короткий «Про» після ↓ не видно повністю: top={s['t']:.0f} bottom={s['b']:.0f}, фокус {fmt(n)}")
        # Довгий «Про»: ↓ з вкладки → блок, ↓ гортає його до кінця
        R.c.ev("(function(){var e=document.querySelector('#knpane-about .kn-scrl'); for (var i = 0; i < 30; i++) { var p = document.createElement('p'); p.textContent = 'Рядок довгого опису ' + i; e.appendChild(p); } window.knScrlRefresh();})()")
        R.c.ev("window.__dp.focusSel('.kn-tab[data-tab=about]', 0)")
        R.settle()
        n = R.press("ArrowDown")
        if not n or "kn-scrl" not in n["cls"]:
            P.append(f"↓ з вкладки «Про» не привело до блоку тексту: {fmt(n)}")
        else:
            pr = vis_problem(n, R.m())
            if pr:
                P.append("блок «Про»: " + pr)
            R.shot("film-about")
            for _ in range(20):
                R.press("ArrowDown")
            s = R.c.ev(SCRL % "about")
            if s["st"] < s["over"] - 2:
                P.append(f"довгий блок «Про» не догортався до кінця: {s['st']} з {s['over']}")
        # «Хто дивився» й «Журнал» — один блок кожна: ціль фокуса, лише коли текст не вміщається
        for tab, nm in (("who", "Хто дивився"), ("log", "Журнал")):
            R.c.ev("window.__dp.focusSel('.kn-tab[data-tab=%s]', 0)" % tab)
            R.c.ev("document.querySelector('.kn-tab[data-tab=%s]').click()" % tab)
            R.settle()
            cnt = R.c.ev("document.querySelectorAll('#knpane-%s a, #knpane-%s button, #knpane-%s [tabindex=\"0\"]').length" % (tab, tab, tab))
            over = R.c.ev(SCRL % tab)["over"]
            if cnt != (1 if over > 2 else 0):
                P.append(f"вкладка «{nm}»: цілей фокуса {cnt}, сховано {over} px тексту (ціль має бути лише там, де є що гортати)")
    # сезони: «Чорне дзеркало» має 2 сезони — пілюлі перемикаються від фокуса
    R.load(f"/kino/{ids['Чорне дзеркало']}")
    R.c.ev("window.__dp.focusSel('.kn-tab[data-tab=eps]', 0)")
    R.c.ev("document.querySelector('.kn-tab[data-tab=eps]').click()")
    R.settle()
    pills = R.c.ev("document.querySelectorAll('.kn-spill').length")
    if pills != 2:
        P.append(f"пілюль сезонів {pills}, очікував 2")
    else:
        R.c.ev("window.__dp.focusSel('.kn-spill', 0)")
        R.settle()
        R.press("ArrowRight")
        on = R.c.ev("document.querySelector('.kn-spill.on').getAttribute('data-sea')")
        shown_ = R.c.ev("Array.prototype.filter.call(document.querySelectorAll('.kn-sealist'), function(l){return !l.hidden}).map(function(l){return l.dataset.sea})")
        if on != "2" or shown_ != ["2"]:
            P.append(f"пілюля сезону 2 на фокусі: on={on}, список={shown_}")
        n = R.press("ArrowDown")
        if not n or "kn-eprow" not in n["cls"]:
            P.append(f"↓ з пілюль не привело до першої серії: {fmt(n)}")
        else:
            plays = len(R.m()["plays"])
            R.press("Enter")
            time.sleep(0.3)
            pl = R.m()["plays"]
            if len(pl) != plays + 1 or pl[-1][0] != "play":
                P.append(f"OK на серії не викликав KinoTV.play: {pl[-2:]}")
    # фільм: першої вкладки «Серії» нема
    R.load(f"/kino/{ids['Інтерстеллар']}")
    first_tab = R.c.ev("document.querySelector('.kn-tab').textContent.trim()")
    if not first_tab.startswith("Про"):
        P.append(f"у фільму перша вкладка «{first_tab}», а має бути «Про фільм»")
    return P


def check_seed_ui(R: Run) -> list[str]:
    """Сторінка роздачі: ▶ · «Забрати назавжди» · ⋯; мітка не кнопка; «Деталі роздачі» з блоком «Чому тимчасово?»; діалог «Забрати»."""
    P: list[str] = []
    R.load(f"/kino/seed/{SEED_H[0]}")
    acts = R.c.ev("Array.prototype.map.call(document.querySelectorAll('.kn-acts > a, .kn-acts > button, .kn-acts > details > summary, .kn-acts > form > button'), function(e){return e.textContent.trim()})")
    if len(acts) != 3 or "Забрати" not in acts[1]:
        P.append(f"дії на банері: {acts} (очікував ▶, «Забрати назавжди», ⋯)")
    if R.c.ev("!!document.querySelector('.kn-pseed .kn-q')"):
        P.append("у мітці роздачі лишилась «?» — пояснення має бути у вкладці «Деталі роздачі»")
    R.press("ArrowRight")
    c = R.cur()
    if not c or "Забрати" not in c["txt"]:
        P.append(f"→ з ▶ не привело на «Забрати назавжди»: {fmt(c)}")
    else:
        R.press("Enter")
        time.sleep(0.3)
        c = R.cur()
        if not c or "Забрати" not in c["txt"] or not R.c.ev("!!document.querySelector('dialog.kn-cdlg[open]')"):
            P.append(f"діалог «Забрати»: фокус {fmt(c)} (має бути головна кнопка «Забрати»)")
        R.back()
    R.c.ev("document.querySelector('.kn-tab[data-tab=details]').click()")
    R.settle()
    if not R.c.ev("!!document.querySelector('#knpane-details .kn-kv')"):
        P.append("у «Деталі роздачі» на ТВ нема спрощеного блоку станів (.kn-kv)")
    if R.c.ev("!!document.querySelector('.kn-menu a[href*=\"vlc\"], .kn-menu a[download]')"):
        P.append("у ⋯ роздачі є VLC")
    return P


def check_afisha_cards(R: Run) -> list[str]:
    """Афіша: «Продовжити» і «Зараз дивляться друзі» → KinoTV.play; після повернення з плеєра фокус на тій самій картці."""
    P: list[str] = []
    R.load("/kino")
    card = R.c.ev("window.__dp.focusSel('a.kn-cont', 0)")
    R.settle()
    R.press("ArrowDown")
    R.settle()
    btn = R.cur()
    R.press("ArrowUp")
    R.settle()
    back = R.cur()
    if not card or not btn or not btn["txt"].startswith("Прибрати з «Продовжити»"):
        P.append(f"↓ з картки «Продовжити» → {fmt(btn)}, а має бути «Прибрати»")
    if not card or not back or back["id"] != card["id"]:
        P.append(f"↑ з «Прибрати» → {fmt(back)}, а має бути та сама картка")
    for sel, what in (("a.kn-cont[data-iid]", "Продовжити"), ("a.kn-live[data-iid]", "Зараз дивляться друзі")):
        c = R.c.ev(f"window.__dp.focusSel('{sel}', 0)")
        if not c:
            P.append(f"нема картки «{what}»")
            continue
        R.settle()
        n0 = len(R.m()["plays"])
        url0 = R.m()["url"]
        R.press("Enter")
        time.sleep(0.3)
        m = R.m()
        if len(m["plays"]) != n0 + 1 or str(m["plays"][-1][1]) != c["iid"]:
            P.append(f"OK на «{what}» не викликав KinoTV.play({c['iid']}): {m['plays'][-1:]}")
        if m["url"] != url0:
            P.append(f"OK на «{what}» ще й перейшов на {m['url']}")
        # повернення з рідного плеєра: WebView міг загубити фокус → той самий елемент
        R.c.ev("document.activeElement.blur(); document.dispatchEvent(new Event('visibilitychange'))")
        time.sleep(0.3)
        r = R.cur()
        if not r or r["id"] != c["id"]:
            P.append(f"після повернення з плеєра («{what}») фокус {fmt(r)}, а був {fmt(c)}")
    return P


def check_manage_flow(R: Run) -> list[str]:
    """«Додати фільм»: поле-кнопка → клавіатура → «Шукати» → рядки Толоки → OK → діалог «Додати»."""
    P: list[str] = []
    R.load("/kino/manage")
    c = R.cur()
    if not c or "kn-fld" not in c["cls"]:
        P.append(f"початковий фокус {fmt(c)}, а має бути поле-кнопка")
        return P
    R.press("Enter")
    time.sleep(0.4)
    if R.c.ev("document.getElementById('knsov').hidden"):
        return P + ["поле не відкрило клавіатуру"]
    if not R.c.ev("!!document.querySelector('.kn-ksub')"):
        P.append("у режимі «Додати» нема кнопки «Шукати»")
    P += type_keys(R, "дюна")
    if goto_key(R, ".kn-ksub"):
        R.shot("add-kbd")
        R.press("Enter")
        time.sleep(1.5)
        if not R.m()["url"].startswith("/kino/manage?q="):
            P.append(f"«Шукати» → {R.m()['url']}")
        else:
            rows = R.c.ev("document.querySelectorAll('.kn-arow').length")
            if rows != 3:
                P.append(f"рядків результату {rows}, очікував 3")
            c = R.cur()
            if not c or "kn-arow" not in c["cls"]:
                P.append(f"початковий фокус після пошуку {fmt(c)}, а має бути перший рядок")
            else:
                R.press("Enter")
                time.sleep(0.3)
                c = R.cur()
                if not R.c.ev("!!document.querySelector('dialog.kn-cdlg[open]')") or not c or "Додати" not in c["txt"]:
                    P.append(f"діалог «Додати»: фокус {fmt(c)}")
                R.shot("add-confirm")
                R.back()
    else:
        P.append("до «Шукати» не дійшов")
    return P


# ─── етап 3: вхід без меню, очікування, помилки й порожні стани ─────────────────────
def no_rail_problems(R: Run) -> list[str]:
    P: list[str] = []
    m = R.m()
    if R.c.ev("document.querySelectorAll('.kn-rail').length"):
        P.append("на сторінці входу є меню (.kn-rail) — його там не має бути")
    if not m["htmlTv"]:
        P.append("на <html> нема класу tv")
    if m["sw"] > m["iw"] + 1:
        P.append(f"горизонтальна прокрутка: {m['sw']} > {m['iw']}")
    if m["errs"]:
        P.append("помилки JS: " + "; ".join(m["errs"][:3]))
    return P


def walk_all(R: Run, label: str) -> list[str]:
    """Обійти пультом усі цілі сторінки (↓/→), жодної не пропустити; ні на що поза списком; нічого декоративного."""
    P: list[str] = []
    F = R.c.ev("window.__dp.all()")
    want = {c["id"] for c in F if c["main"] and not c["layer"]}
    seen = {R.cur()["id"]} if R.cur() else set()
    for key in ("ArrowRight", "ArrowDown") * 14:
        n = R.press(key)
        if n:
            seen.add(n["id"])
            pr = vis_problem(n, R.m())
            if pr:
                P.append(f"{label}: {pr}")
                break
    for key in ("ArrowLeft", "ArrowUp") * 14:
        n = R.press(key)
        if n:
            seen.add(n["id"])
    lost = want - seen
    if lost:
        P.append(f"{label}: недосяжні пультом {len(lost)} з {len(want)}")
    if R.c.ev("window.knBack ? !!knBack() : false"):
        P.append(f"{label}: «Назад» перехоплено — програма не зможе піти назад")
    return P


def check_login(R: Run) -> list[str]:
    P: list[str] = []
    core = GL["core"]
    R.set_cookie(None)
    R.load("/kino/login")
    P += no_rail_problems(R)
    c = R.cur()
    if not c:
        return P + ["на вході немає початкового фокуса"]
    if "kn-av" not in c["cls"] and "kn-btn" not in c["cls"]:
        P.append(f"початковий фокус {fmt(c)}, а має бути аватарка або «Ввести нік»")
    nav = R.c.ev("document.querySelectorAll('.kn-av').length")
    if nav < 1:
        P.append("аватарок нема (у tailnet мають бути всі з кіноклубу)")
    R.shot("login")
    # запам'ятана аватарка: фокус на ній після повторного відкриття
    if nav:
        R.c.ev("window.__dp.focusSel('.kn-av', 0)")
        R.c.ev("localStorage.setItem('knlastuid', document.querySelectorAll('.kn-av')[0].getAttribute('data-u'))")
        R.load("/kino/login")
        c = R.cur()
        if not c or "kn-av" not in c["cls"] or c["id"] != R.c.ev("window.__dp.rect('.kn-av[data-u=\"' + localStorage.getItem('knlastuid') + '\"]').id"):
            P.append(f"після повторного входу фокус {fmt(c)}, а має бути остання аватарка")
        R.c.ev("localStorage.removeItem('knlastuid')")
        R.load("/kino/login")
    P += walk_all(R, "вхід")
    # «Ввести нік» → клавіатура (EN) → uk → нік → «Увійти» → очікування
    if not R.c.ev("!!window.__dp.focusSel('[data-kbd=post]', 0)"):
        return P + ["нема кнопки «Ввести нік»"]
    R.settle()
    R.press("Enter")
    time.sleep(0.4)
    if R.c.ev("document.getElementById('knsov').hidden"):
        return P + ["«Ввести нік» не відкрило клавіатуру"]
    if R.c.ev("document.querySelector('.kn-kbd').getAttribute('data-lang')") != "en":
        P.append("клавіатура входу має відкриватись англійською")
    if not goto_key(R, '.kn-kbd [data-k="lang:uk"]'):
        return P + ["до «UK» не дійшов"]
    R.press("Enter")
    time.sleep(0.2)
    if R.c.ev("document.querySelector('.kn-kbd').getAttribute('data-lang')") != "uk":
        P.append("«УКР» не перемкнув розкладку")
    P += type_keys(R, "олег")
    if R.c.ev("document.getElementById('knq').value") != "олег":
        P.append("нік набрано неправильно")
    R.shot("login-nick")
    R.back()
    if not R.c.ev("document.getElementById('knsov').hidden"):
        P.append("«Назад» не закрив клавіатуру входу")
    c = R.cur()
    if not c or "data-kbd" not in R.c.ev("document.activeElement.outerHTML.slice(0,120)"):
        P.append(f"після «Назад» фокус {fmt(c)}, а має бути «Ввести нік»")
    R.press("Enter")
    time.sleep(0.4)
    if goto_key(R, '.kn-kbd [data-k="lang:uk"]'):             # після повторного відкриття розкладка знову EN
        R.press("Enter")
        time.sleep(0.2)
    R.c.ev("document.getElementById('knq').value = ''")
    P += type_keys(R, "олег")
    if goto_key(R, '.kn-kbd [data-k="go"]'):
        R.press("Enter")
        t0 = time.time()
        while time.time() - t0 < 8 and R.c.ev("location.pathname") != "/kino/login/wait":
            time.sleep(0.2)
    if R.c.ev("location.pathname") != "/kino/login/wait":
        return P + [f"після «Увійти» маємо {R.c.ev('location.pathname')}, а не /kino/login/wait"]
    time.sleep(1.2)
    R.c.ev(HELPERS)
    # очікування
    P += no_rail_problems(R)
    if not R.c.ev("/\\S+ \\d+/.test(document.querySelector('.k-code').textContent)"):
        P.append("код на екрані не показано")
    c = R.cur()
    if not c or "Інший нік" not in c["txt"]:
        P.append(f"початковий фокус очікування {fmt(c)}, а має бути «Інший нік»")
    dis = R.c.ev("(function(){var b=document.querySelector('.kn-rsf button'); return b ? b.disabled : null})()")
    if dis is not True:
        P.append("«Надіслати ще раз» має бути неактивною перші 60 с")
    foc = [x["txt"] for x in R.c.ev("window.__dp.all()") if x["main"]]
    if any("ще раз" in t for t in foc):
        P.append(f"неактивна «Надіслати ще раз» потрапила у фокус: {foc}")
    R.shot("login-wait")
    P += walk_all(R, "очікування")
    # час вийшов: код лишається, «Надіслати ще раз» — головна й у фокусі
    core.db.x("UPDATE kino_login SET ts=ts-400")
    R.load("/kino/login/wait")
    c = R.cur()
    if not c or "Надіслати ще раз" not in c["txt"]:
        P.append(f"«Час вийшов»: фокус {fmt(c)}, а має бути «Надіслати ще раз»")
    if not R.c.ev("/Час вийшов/.test(document.getElementById('kwaitmsg').textContent)"):
        P.append("нема повідомлення «Час вийшов»")
    R.shot("login-expired")
    P += walk_all(R, "час вийшов")
    R.set_cookie(OWNER)
    return P


def check_states(R: Run, ids: dict) -> list[dict]:
    """Помилки й порожні стани (макети 11-*): 404-фільм, прибраний, ще готується, 404-сторінка, 500, порожній каталог."""
    core = GL["core"]
    out: list[dict] = []
    R.set_cookie(OWNER)
    mv = ids["Інтерстеллар"]
    rows = [("/kino/999999 (нема)", "/kino/999999", "На Афішу"),
            ("/kino/нема-такої (404)", "/kino/no-such-page-xyz", "На Афішу"),
            ("/kino/__boom (500)", "/kino/__boom", "Спробувати ще раз")]
    for name, path, start in rows:
        R.press_count = 0
        try:
            res = check_page(R, name, path, {"start": start})
        except Exception:  # noqa: BLE001
            res = {"name": name, "problems": ["тест впав:\n" + traceback.format_exc()[-500:]], "stats": {}}
        out.append(res)
    old = core.db.q("SELECT state, pct FROM kino_items WHERE id=?", (mv,))[0]
    try:
        for name, state, pct, start in (("фільм прибрано", "removed", 1, "Шукати"), ("ще готується", "downloading", 0.42, "До кінозалу")):
            core.db.x("UPDATE kino_items SET state=?, pct=? WHERE id=?", (state, pct, mv))
            R.load(f"/kino/{mv}")
            bar_ok = R.c.ev("!!document.querySelector('.kn-empty .bar i.w42')")
            try:
                res = check_page(R, f"/kino/{mv} ({name})", f"/kino/{mv}", {"start": start})
            except Exception:  # noqa: BLE001
                res = {"name": name, "problems": ["тест впав:\n" + traceback.format_exc()[-500:]], "stats": {}}
            if state == "downloading" and not bar_ok:
                res["problems"].append("нема смуги прогресу «42%»")
            out.append(res)
    finally:
        core.db.x("UPDATE kino_items SET state=?, pct=? WHERE id=?", (old["state"], old["pct"], mv))
    saved = core.db.q("SELECT id, state FROM kino_items")
    core.db.x("UPDATE kino_items SET state='removed'")
    try:
        res = check_page(R, "/kino/catalog (порожньо)", "/kino/catalog", {"rail": "Каталог", "start": "Додати"})
    except Exception:  # noqa: BLE001
        res = {"name": "/kino/catalog (порожньо)", "problems": ["тест впав:\n" + traceback.format_exc()[-500:]], "stats": {}}
    out.append(res)
    for r_ in saved:
        core.db.x("UPDATE kino_items SET state=? WHERE id=?", (r_["state"], r_["id"]))
    return out


def check_misc_pages(R: Run, ids: dict) -> list[dict]:
    """Решта сторінок, що відкриваються пультом (rating, space, manage/{id}, app, recs, later): без пасток."""
    out = []
    R.set_cookie(OWNER)
    for path in ("/kino/rating", "/kino/space", f"/kino/manage/{ids['Шерлок']}", "/kino/app", "/kino/recs"):
        R.press_count = 0
        try:
            res = check_page(R, path, path, {"far": True} if path in ("/kino/rating", "/kino/space", "/kino/app") or "/kino/manage/" in path else {})
        except Exception:  # noqa: BLE001
            res = {"name": path, "problems": ["тест впав:\n" + traceback.format_exc()[-500:]], "stats": {}}
        out.append(res)
    return out


def check_list_tv(R: Run) -> list[str]:
    """ТВ: «Повідомити, коли зʼявиться» на сторінці фільму з TMDB, пульт доходить до кнопки; у «Усіх» — «+ мені теж»
    і «Прибрати» з підтвердженням."""
    P: list[str] = []
    R.set_cookie(OWNER)

    def focus_btn(sel: str) -> bool:
        return goto_key(R, sel, 40)
    R.load("/kino/t/movie/778")
    for _ in range(40):
        if R.c.ev("!!document.querySelector('form[data-knlist] .kn-face-wait:not([hidden])')"):
            break
        time.sleep(0.2)
    else:
        P.append("на Толоці нема, а кнопка не стала «Повідомити, коли зʼявиться»")
    txt = R.c.ev("(document.querySelector('.kn-listbtn')||{}).innerText")
    if "Повідомити, коли зʼявиться" not in (txt or "") or "У мій список" in (txt or ""):
        P.append(f"кнопка списку: {txt!r}")
    R.shot("tmdb-wait")
    if not focus_btn(".kn-listbtn"):
        P.append(f"пульт не доходить до кнопки «Повідомити»: {fmt(R.cur())}")
    else:
        R.press("Enter")
        time.sleep(1.5)
        R.ensure()
        txt = R.c.ev("(document.querySelector('.kn-listbtn')||{}).innerText")
        if "У списку · повідомимо" not in (txt or ""):
            P.append(f"після OK кнопка: {txt!r}")
        R.shot("tmdb-waiting")
    R.load("/kino/fav")
    st = R.c.ev("(function(){var c=[].slice.call(document.querySelectorAll('.kn-card')).filter(function(a){"
                "return a.querySelector('.kn-cn').textContent==='Нема на Толоці'})[0]; return c ? c.querySelector('.kn-fst').textContent : null})()")
    if st != "чекаємо роздачу":
        P.append(f"у «Моєму» стан нового фільму: {st!r}")
    R.load("/kino/fav?t=all")
    R.shot("fav-all")
    n = R.c.ev("document.querySelectorAll('.kn-mebtn').length")
    if not n:
        P.append("у «Усіх» нема «+ мені теж»")
    elif not focus_btn(".kn-mebtn"):
        P.append("пульт не доходить до «+ мені теж»")
    else:
        R.press("Enter")
        time.sleep(1.5)
        R.ensure()
        if R.c.ev("document.querySelectorAll('.kn-mebtn').length") != n - 1:
            P.append("«+ мені теж» не додав фільм")
    R.load("/kino/fav?t=all")
    m = R.c.ev("document.querySelectorAll('.kn-favx-tv').length")
    if not m or not focus_btn(".kn-favx-tv .kn-mini"):
        P.append(f"пульт не доходить до «Прибрати» в «Усіх» ({m})")
    else:
        R.press("Enter")
        time.sleep(0.4)
        dlg = R.c.ev("(function(){var d=document.querySelector('dialog[open]'); return d ? d.innerText : ''})()")
        if "зникне з твого списку" not in dlg:
            P.append(f"«Прибрати» без підтвердження: {dlg!r}")
        else:
            R.shot("fav-confirm")
            R.press("Enter")                              # фокус на «так» (дія зворотна)
            time.sleep(1.5)
            R.ensure()
            if R.c.ev("document.querySelectorAll('.kn-favx-tv').length") != m - 1:
                P.append("«Прибрати» не прибрав фільм")
    return P


def check_web_structure(base: str, cookie) -> list[str]:
    """Сайт (ПК/телефон) і ТВ без браузера: нова структура кінозалу (Афіша без повної сітки, «Мій список» з «Мої | Усіх»,
    редиректи старих адрес, «Пошук» із Толокою) — і те, що на ТВ меню лишилось як було."""
    import urllib.error
    import urllib.parse

    class NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    op = urllib.request.build_opener(NoRedir)

    def get(path, ua):
        rq = urllib.request.Request(base + path, headers={"User-Agent": ua, "Cookie": f"vm_session={cookie(OWNER)}"})
        try:
            r = op.open(rq, timeout=60)
            return r.status, "", r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Location", ""), e.read().decode(errors="replace")

    P: list[str] = []

    def need(cond, msg):
        if not cond:
            P.append(msg)

    def fly(html_):                                   # пункти меню «Ще»
        return html_.split('class="kn-fly"', 1)[-1].split("</details>", 1)[0] if 'class="kn-fly"' in html_ else ""
    q = urllib.parse.quote("дюна")
    # ── сайт ──
    c, _, h = get("/kino", DESK_UA)
    need(c == 200 and "Нове в кінозалі" in h and 'class="kn-catall" href="/kino/catalog"' in h, "сайт: Афіша без «Нове в кінозалі» і рядка «Увесь каталог»")
    need("Усе в кінозалі" not in h and 'class="kn-grid"' not in h.split("Роздаємо", 1)[0], "сайт: на Афіші лишилась повна сітка «Усе в кінозалі»")
    need('>Додати фільм<' not in h.split('class="kn-main"', 1)[0], "сайт: у меню лишився «Додати фільм»")   # у «Ще» є «Додати й керувати»
    rail = h.split('class="kn-main"', 1)[0]
    need('href="/kino/find"' in rail and "data-kn=search" not in rail.split('href="/kino/find"', 1)[1].split("</a>", 1)[0],
         "сайт: лупа в меню має вести на сторінку /kino/find, а не відкривати спливаючий пошук")
    need('data-kn="search"' in h, "сайт: спливаючий пошук у шапці зник")
    _, _, htv = get("/kino", TV_UA)
    need("data-kn=search" in htv, "ТВ: лупа в меню має відкривати пошук, як і було")
    f = fly(h)
    need("Довідка" in f and "Якість і стиснення" not in f, "сайт: «Ще» — пункт має називатись «Довідка»")
    need("Рулетка</b>" not in f and "Що подивитись</b>" not in f and "списки, що подивитись і рулетка" in f, "сайт: «Ще» — окремі «Рулетка»/«Що подивитись» мали зникнути")
    c, _, h = get("/kino/catalog", DESK_UA)
    need(c == 200 and "<h2>Продовжити</h2>" not in h and 'class="kn-grid"' in h, "сайт: Каталог без «Продовжити», із сіткою")
    for ua in (DESK_UA, TV_UA):
        for old, want in (("/kino/wish", "/kino/fav?t=all"), ("/kino/fav?t=wish", "/kino/fav?t=all"),
                          ("/kino/fav?t=others", "/kino/fav?t=all"), ("/kino/random", "/kino/fav?t=all#kroll"),
                          ("/kino/later", "/kino/fav")):
            c, loc, _ = get(old, ua)
            need(c == 303 and loc == want, f"{'ТВ' if ua == TV_UA else 'сайт'}: {old} → {want}, а віддав {c} {loc}")
    c, loc, _ = get("/kino/recs", DESK_UA)
    need(c == 303 and loc == "/kino/fav?t=recs", f"сайт: /kino/recs → /kino/fav?t=recs, а віддав {c} {loc}")
    c, loc, _ = get("/kino/wish?won=1&iid=2", DESK_UA)
    need(c == 303 and "won=1" in loc and "iid=2" in loc, f"сайт: /kino/wish?won=…&iid=… втратив параметри: {loc}")
    c, _, h = get("/kino/fav", DESK_UA)
    need(c == 200 and all(x in h for x in (">Списки</a>", ">Що подивитись</a>", ">Мої</a>", ">Усіх</a>", "бачать усі"))
         and ">Спільне</a>" not in h and "Списки інших" not in h and "✕ Прибрати" in h and "kn-mebtn" not in h,
         "сайт: /kino/fav — «Мій список» із перемикачем «Мої | Усіх», «Прибрати» й «бачать усі», без «Спільного»")
    c, _, h = get("/kino/fav?t=all", DESK_UA)
    need(c == 200 and 'aria-current=page>Усіх' in h and 'id="kroll"' in h and "kn-mebtn" in h and "Бажаний фільм 0" in h
         and "Фільм Ірини 0" in h and 'class="kn-wants"' in h and "є роздача" in h and "чекаємо роздачу" in h,
         "сайт: «Усіх» — мої й відкриті списки (і перенесене «Бажане»), стани, «+ мені теж», рулетка")
    c, _, h_won = get("/kino/fav?t=all&won=1&iid=2", DESK_UA)
    need(c == 200 and 'id="kwon"' in h_won and "kn-grid" in h_won, "сайт: «Усіх» з ?won= — блок «Випало» і картки")
    c, _, h = get("/kino/fav?t=all", TV_UA)
    need(c == 200 and ">Усіх</a>" in h and "kn-whose" not in h and "kn-favx-tv" in h and 'id="kroll"' in h,
         "ТВ: «Усіх» — вкладка, рулетка, «Прибрати» з підтвердженням, без другого перемикача")
    c, _, h = get("/kino/fav?t=recs", DESK_UA)
    need(c == 200 and 'aria-current=page>Що подивитись' in h and 'href="/kino/fav?t=all#kroll"' in h
         and h.index("Рулетка") < h.index("Для тебе"), "сайт: вкладка «Що подивитись» — «Рулетка» першим рядком, потім підбірки")
    c, _, h = get(f"/kino/find?q={q}", DESK_UA)
    need(c == 200 and "Роздачі на Толоці" in h and 'id="knrels"' in h and "У нас — одразу дивитись" in h, "сайт: «Пошук» — блок «Роздачі на Толоці» (окремим запитом)")
    c, _, h = get("/kino/find", DESK_UA)
    need(c == 200 and "Роздачі на Толоці" not in h, "сайт: порожній «Пошук» не має шукати на Толоці")
    c, _, h = get("/kino/find?q=" + urllib.parse.quote("https://toloka.to/t123456"), DESK_UA)
    need(c == 200 and 'id="knrels"' in h, "сайт: посилання на Толоку в «Пошуку» — рядок «Качати»")
    c, _, h = get("/kino/api/trels?q=" + urllib.parse.quote("https://toloka.to/t123456"), DESK_UA)
    need(c == 200 and "Посилання на роздачу" in h and "/kino/manage/add" in h, "сайт: /kino/api/trels для посилання має давати «Качати»")
    c, _, h = get(f"/kino/api/trels?q={q}", DESK_UA)
    need(c == 200 and "/kino/manage/add" in h and "/kino/wish/add" not in h and json.loads(h).get("ua") is True,
         "сайт: /kino/api/trels для назви: лише «Качати» і прапорець ua")
    c, _, h = get("/kino/manage", DESK_UA)
    need(c == 200 and "Знайти або додати" in h, "сайт: /kino/manage має лишитись робочою сторінкою")
    c, _, h = get("/kino/quality", DESK_UA)
    need(c == 200 and "<h1>Довідка</h1>" in h and "Що означає якість" not in h.split("<h1>", 1)[-1].split("</h1>", 1)[0], "сайт: сторінка «Довідка» має мати h1 «Довідка»")
    c, _, h = get("/kino/find?q=" + urllib.parse.quote("абвгде"), DESK_UA)
    need(c == 200 and "TMDB" not in h.split('class="kn-resp"', 1)[-1].split('id="knsov"', 1)[0].split("kn-tol", 1)[0].replace("На TMDB — у нас ще нема", ""), "сайт: у порожньому стані «Пошуку» не має бути «TMDB»")
    c, _, h = get("/kino/find", DESK_UA)
    need("TMDB" not in h.split('class="kn-resp"', 1)[-1].split('id="knsov"', 1)[0], "сайт: порожній «Пошук» згадує TMDB")
    c, _, h = get("/kino/find", DESK_UA)
    need('id="knfind"' in h and 'id="knsg"' in h and 'role="listbox"' in h and 'role="combobox"' in h and 'aria-expanded="false"' in h
         and 'placeholder="Назва або посилання"' in h and "Шукай за назвою" not in h and "<code>toloka.to/…</code>" in h
         and "Нове в кінозалі" in h and "style=" not in h.split('id="knfind"', 1)[-1].split('id="knsov"', 1)[0],
         "сайт: «Пошук» — нема поля з підказками (combobox/listbox), короткої підказки чи «Нове в кінозалі», або inline style")
    c, _, h = get("/kino/find?q=" + urllib.parse.quote("toloka.to/t123456"), DESK_UA)
    need(c == 200 and 'id="knrels"' in h and 'value="https://toloka.to/t123456"' in h, "сайт: «toloka.to/t123456» без https:// має працювати як посилання")
    c, _, h = get("/kino/find?q=" + urllib.parse.quote("https://toloka.to/abc"), DESK_UA)
    need(c == 200 and "Це не схоже на посилання на роздачу" in h and 'id="knrels"' not in h and "На TMDB" not in h,
         "сайт: невалідне посилання — зрозуміле повідомлення, без пошуку по TMDB і Толоці")
    c, _, h = get("/kino/find", TV_UA)
    need(c == 200 and 'id="knfind"' not in h and "kn-sinf" not in h and 'id="knsg"' not in h and 'data-kbd="search"' in h
         and "У нас і на TMDB одночасно." in h, "ТВ: «Пошук» змінився (має лишитись поле-кнопка з клавіатурою)")
    c, _, h = get("/kino/fav", DESK_UA)
    need(">Списки</a>" in h, "сайт: перша вкладка має називатись «Списки»")
    c, _, h = get(f"/kino/api/trels?q={q}", DESK_UA)
    need('aria-label="Качати: ' in h.replace('\\"', '"') and "У бажане" not in h, "сайт: кнопки Толоки без aria-label з назвою релізу чи лишилось «У бажане»")
    c, _, h = get("/kino/quality", TV_UA)
    need("Що означає якість" in h, "ТВ: заголовок довідки змінився")
    c, _, h = get("/kino/fav", TV_UA)
    need(">Мої</a>" in h and ">Усіх</a>" in h and ">Мій список</a>" not in h.split("<h1>", 1)[0], "ТВ: вкладки «Улюбленого» — «Мої | Усіх»")
    # ── ТВ: без змін ──
    c, _, h = get("/kino", TV_UA)
    need("Усе в кінозалі" in h and "kn-catall" not in h and "Нове в кінозалі" not in h and 'href="/kino/manage"' in h, "ТВ: Афіша змінилась (має бути повна сітка, «+»)")
    need("<h2>Продовжити</h2>" in h, "ТВ: на Афіші зникло «Продовжити»")
    f = fly(h)
    need("Рулетка" in f and "Що подивитись" in f and "Якість і стиснення" in f, "ТВ: змінилось меню «Ще»")
    c, _, h = get("/kino/catalog", TV_UA)
    need(c == 200 and "<h2>Продовжити</h2>" not in h and 'class="kn-grid"' in h, "ТВ: у Каталозі лишилось «Продовжити» (має бути лише на Афіші)")
    for path in ("/kino/recs", "/kino/manage", "/kino/fav", "/kino/fav?t=all"):
        c, loc, _ = get(path, TV_UA)
        need(c == 200, f"ТВ: {path} має відкриватись без переадресації, а віддав {c} {loc}")
    return P


def check_list_web(R: Run) -> list[str]:
    """Сайт (телефон і комп'ютер, без ТВ-заглушки): «Мій список» і «Усіх» — без переповнення й помилок JS, «+ мені теж»
    і «✕ Прибрати» наживо, рулетка. Змінює тимчасову базу — тому після усіх інших перевірок."""
    P: list[str] = []
    c = R.c
    c.call("Network.setUserAgentOverride", userAgent=DESK_UA)
    sid = c.call("Page.addScriptToEvaluateOnNewDocument", source="try{delete window.KinoTV}catch(e){} window.KinoTV=undefined;")["identifier"]

    def wait_nav(old_doc: str) -> None:
        t0 = time.time()
        while time.time() - t0 < 25:
            try:
                if c.ev("document.readyState==='complete' && window.__doc!==" + json.dumps(old_doc)):
                    break
            except RuntimeError:
                pass
            time.sleep(0.15)
        time.sleep(0.6)

    def click(expr: str) -> None:
        tag = "d%d" % int(time.time() * 1000)
        c.ev("window.__doc=" + json.dumps(tag))
        c.ev(expr + ".click()")
        wait_nav(tag)
        c.ev(HELPERS)
    try:
        R.set_cookie(OWNER)
        for width, height, mobile in ((390, 844, True), (1440, 900, False)):
            c.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=mobile)
            for path in ("/kino/fav", "/kino/fav?t=all", "/kino/t/movie/777", "/kino/t/movie/778"):
                R.load(path)
                time.sleep(0.8)
                if c.ev("document.documentElement.scrollWidth > innerWidth + 1"):
                    P.append(f"{width} {path}: горизонтальне переповнення")
                errs = c.ev("window.__errs")
                if errs:
                    P.append(f"{width} {path}: JS-помилки {errs}")
                R.shot(f"web{width}{path}")
        R.load("/kino/fav?t=all")
        n = c.ev("document.querySelectorAll('.kn-mebtn').length")
        key = c.ev("(function(){var b=document.querySelector('.kn-mebtn'); return b ? b.form.querySelector('[name=key]').value : ''})()")
        if not key:
            P.append("«Усіх»: нема «+ мені теж»")
        else:
            click("document.querySelector('.kn-mebtn')")
            mine = "document.querySelector('.kn-favx input[name=key][value=\\'%s\\']')" % key
            if c.ev("document.querySelectorAll('.kn-mebtn').length") != n - 1 or not c.ev(f"!!{mine}"):
                P.append("«+ мені теж» не додав фільм у мій список")
            else:
                click(f"{mine}.form.querySelector('button')")
                if c.ev("document.querySelectorAll('.kn-mebtn').length") != n:
                    P.append("«✕ Прибрати» не повернув «+ мені теж»")
        if not c.ev("!!document.querySelector('#krollf button')"):
            P.append("«Усіх»: нема кнопки рулетки")
        else:
            tag = "d%d" % int(time.time() * 1000)
            c.ev("window.__doc=" + json.dumps(tag))
            c.ev("document.querySelector('#krollf button').click()")   # барабан крутиться, потім форма летить
            time.sleep(0.3)
            if not c.ev("document.querySelector('#krollf button').disabled"):
                P.append("рулетка: кнопка не гаситься, поки крутиться")
            time.sleep(6)
            wait_nav(tag)
            url = c.ev("location.pathname + location.search")
            body = c.ev("document.body.innerText.slice(0, 600)")
            if "Internal Server Error" in body or not (url.startswith("/kino/fav?t=all") or url.startswith("/kino/manage/")):
                P.append(f"рулетка: несподіваний результат {url}: {body[:160]!r}")
    finally:
        c.call("Page.removeScriptToEvaluateOnNewDocument", identifier=sid)
        c.call("Network.setUserAgentOverride", userAgent=TV_UA)
        c.call("Emulation.setDeviceMetricsOverride", width=R.size[0], height=R.size[1], deviceScaleFactor=2 if R.size == (960, 540) else 1, mobile=False)
    return P


def check_find_live(R: Run, shots: str | None = None) -> list[str]:
    """Сайт, «Пошук» (комп'ютерний UA): підказки під час набору без submit, ↓ + Enter, Esc, історія (дедуплікація, ✕, «Очистити»),
    посилання (https, без схеми, magnet) одразу дають рядок «Качати» без TMDB-підказок і не потрапляють в історію, збій мережі — тихо.
    Лише читає базу (GET); ТВ тут не чіпаємо — його HTML порівнює check_web_structure."""
    P: list[str] = []
    c = R.c
    c.call("Network.setUserAgentOverride", userAgent=DESK_UA)
    sid = c.call("Page.addScriptToEvaluateOnNewDocument", source="try{delete window.KinoTV}catch(e){} window.KinoTV=undefined;")["identifier"]
    INP = "document.querySelector('#knfind input[name=q]')"

    def key(k: str, vk: int) -> None:
        kw = dict(key=k, code=k, windowsVirtualKeyCode=vk, nativeVirtualKeyCode=vk)
        if k == "Enter":
            c.call("Input.dispatchKeyEvent", type="keyDown", text="\r", **kw)
        else:
            c.call("Input.dispatchKeyEvent", type="keyDown", **kw)
        c.call("Input.dispatchKeyEvent", type="keyUp", **kw)

    def typ(text: str, wait: float = 0.9) -> None:
        c.ev(f"(function(){{var i={INP}; i.focus(); i.value=''; i.dispatchEvent(new Event('input',{{bubbles:true}}));}})()")
        c.call("Input.insertText", text=text)
        time.sleep(wait)

    def st() -> dict:
        return c.ev("(function(){var sg=document.getElementById('knsg'),wr=document.getElementById('knsgw'),fl=document.getElementById('knfl'),i=" + INP + ";"
                    "return {sg:!wr.hidden, st:document.getElementById('knst').textContent, opts:sg.querySelectorAll('a.kn-r[role=option]').length, exp:i.getAttribute('aria-expanded'),"
                    "ad:i.getAttribute('aria-activedescendant'), live:!!fl.firstChild, flvis:fl.getBoundingClientRect().width>0 || fl.offsetParent!==null, livetx:fl.textContent, pghid:document.getElementById('knpg').hidden,"
                    "dl:!!fl.querySelector('form[action=\"/kino/manage/add\"] button'), tmdb:/TMDB/.test(sg.textContent+fl.textContent),"
                    "path:location.pathname+location.search, hist:localStorage.getItem('knrecent'), errs:window.__errs||[]}})()")

    def wait_path(pred: str, maxw: float = 15.0) -> bool:
        t0 = time.time()
        while time.time() - t0 < maxw:
            try:
                if c.ev(f"document.readyState==='complete' && ({pred})"):
                    time.sleep(0.5)
                    return True
            except RuntimeError:
                pass
            time.sleep(0.15)
        return False

    def fetched(part: str) -> bool:
        return bool(c.ev("performance.getEntriesByType('resource').some(function(e){return e.name.indexOf(" + json.dumps(part) + ")>=0})"))
    try:
        for w_, h_, name in ((1440, 900, "ПК"), (390, 844, "телефон")):
            c.call("Emulation.setDeviceMetricsOverride", width=w_, height=h_, deviceScaleFactor=1, mobile=(w_ < 500))
            R.set_cookie(OWNER)
            R.load("/kino/find")
            c.ev("localStorage.clear()")
            R.load("/kino/find")
            tag = f"[{name}] "
            s = st()
            m = c.ev("(function(){var t=function(sel){return [].map.call(document.querySelectorAll(sel),function(e){var r=e.getBoundingClientRect();return Math.round(r.height)})};"
                     "return {sw:document.documentElement.scrollWidth,iw:innerWidth,cards:document.querySelectorAll('#knpg .kn-frow .kn-card').length,"
                     "hint:(document.querySelector('.kn-fhint')||{}).textContent||'',old:document.body.textContent.indexOf('Шукай за назвою')>=0,"
                     "btn:t('#knfind .kn-sinf .kn-btn'),inp:t('#knfind .kn-sinf input'),ph:" + INP + ".placeholder}})()")
            if m["sw"] > m["iw"]:
                P.append(tag + f"порожній стан: горизонтальне переповнення {m['sw']}>{m['iw']}")
            if m["old"] or "toloka.to" not in m["hint"] or not m["cards"]:
                P.append(tag + f"порожній стан: нема короткої підказки або стрічки «Нове в кінозалі» ({m['hint'][:40]!r}, карток {m['cards']}, старий текст {m['old']})")
            if min(m["btn"] + m["inp"]) < 44:
                P.append(tag + f"тач-цілі в полі замалі: {m}")
            if s["sg"] or s["live"]:
                P.append(tag + "порожній стан: список підказок відкрито без набору")
            if shots:
                R.shot(f"find_{name}_empty")
            # ── живі підказки без submit ──
            typ("дю")
            s = st()
            if not (s["sg"] and s["opts"] >= 1 and s["exp"] == "true" and s["path"] == "/kino/find"):
                P.append(tag + f"«дю»: підказки не з'явились без submit: {s}")
            if shots:
                R.shot(f"find_{name}_suggest")
            if c.ev("document.documentElement.scrollWidth > innerWidth"):
                P.append(tag + "підказки: горизонтальне переповнення")
            h = c.ev("Math.min.apply(null,[].map.call(document.querySelectorAll('#knsg a.kn-r'),function(e){return e.getBoundingClientRect().height}))")
            if h < 44:
                P.append(tag + f"рядок підказки нижчий за 44px: {h}")
            # Esc закриває
            key("Escape", 27)
            s = st()
            if s["sg"] or s["exp"] != "false":
                P.append(tag + f"Esc не закрив підказки: {s}")
            # клік поза списком закриває
            typ("дю")
            c.ev("document.querySelector('.kn-h h1').click()")
            if st()["sg"]:
                P.append(tag + "клік поза списком не закрив підказки")
            # ↓ + Enter відкриває підсвічену
            typ("дю")
            key("ArrowDown", 40)
            s = st()
            sel = c.ev("(document.querySelector('#knsg a.kn-r.sel')||{}).id")
            if not (s["ad"] and s["ad"] == sel):
                P.append(tag + f"↓ не підсвітив підказку / нема aria-activedescendant: {s['ad']!r} {sel!r}")
            target = c.ev("(document.querySelector('#knsg a.kn-r.sel')||{}).getAttribute('href')")
            key("Enter", 13)
            if not wait_path("location.pathname !== '/kino/find'") or c.ev("location.pathname") != target:
                P.append(tag + f"↓+Enter не відкрив підсвічену ({target!r}): {c.ev('location.pathname')}")
            # ── історія ──
            R.load("/kino/find")
            c.ev("localStorage.clear()")
            for q_ in ("Дюна", "Інтерстеллар", "дюна"):
                typ(q_, 0.3)
                key("Enter", 13)
                if not wait_path("location.search.indexOf('q=') >= 0"):
                    P.append(tag + f"Enter на «{q_}» не відкрив результати")
                R.load("/kino/find")
            hist = json.loads(c.ev("localStorage.getItem('knrecent')") or "[]")
            if hist != ["дюна", "Інтерстеллар"]:
                P.append(tag + f"історія після submit: {hist}, а має бути ['дюна', 'Інтерстеллар'] (новіше зверху, без дублів за регістром)")
            chips = c.ev("[].map.call(document.querySelectorAll('#knhist .kn-chip'),function(e){return e.textContent})")
            if chips != ["дюна", "Інтерстеллар"]:
                P.append(tag + f"чіпи історії у порожньому стані: {chips}")
            ch = c.ev("[].map.call(document.querySelectorAll('#knhist .kn-chip, #knhist .kn-chx, #knhist .kn-fclr'),function(e){return Math.round(e.getBoundingClientRect().height)})")
            if not ch or min(ch) < 44:
                P.append(tag + f"тач-цілі історії < 44px: {ch}")
            if c.ev("document.documentElement.scrollWidth > innerWidth"):
                P.append(tag + "історія: горизонтальне переповнення")
            if shots:
                R.shot(f"find_{name}_history")
            c.ev("document.querySelector('#knhist .kn-chx').click()")
            hist = json.loads(c.ev("localStorage.getItem('knrecent')") or "[]")
            if hist != ["Інтерстеллар"] or c.ev("document.querySelectorAll('#knhist .kn-chip').length") != 1:
                P.append(tag + f"✕ не прибрав запис: {hist}")
            c.ev("document.querySelector('#knhist .kn-fclr').click()")
            if json.loads(c.ev("localStorage.getItem('knrecent')") or "[]") != [] or not c.ev("document.getElementById('knhist').hidden"):
                P.append(tag + "«Очистити історію» не очистила")
            # клік по чіпу — повний пошук
            c.ev("localStorage.setItem('knrecent', JSON.stringify(['дюна']))")
            R.load("/kino/find")
            c.ev("document.querySelector('#knhist .kn-chip').click()")
            if not wait_path("location.search.indexOf('q=') >= 0"):
                P.append(tag + "клік по чіпу історії не відкрив результати")
            c.ev("localStorage.setItem('knrecent', JSON.stringify(['дюна','Інтерстеллар']))")
            # на сторінці з результатами порожнє поле в фокусі показує історію списком, ✕ в ньому працює
            c.ev(f"(function(){{var i={INP}; i.value=''; i.focus(); i.dispatchEvent(new Event('focus'));}})()")
            time.sleep(0.2)
            s = st()
            if not (s["sg"] and c.ev("document.querySelectorAll('#knsg .kn-rec').length") == 2 and
                    c.ev("document.querySelectorAll('#knsgx .kn-fclr').length") == 1 and c.ev("document.querySelectorAll('#knsg button').length") == 0):
                P.append(tag + f"сторінка з результатами: історія при фокусі на порожньому полі не показалась: {s}")
            else:
                if shots:
                    R.shot(f"find_{name}_history_dropdown")
                c.ev("document.querySelector('#knsg .kn-chx').click()")
                left = c.ev("[].map.call(document.querySelectorAll('#knsg .kn-rec b'),function(e){return e.textContent})")
                if json.loads(c.ev("localStorage.getItem('knrecent')") or "[]") != ["Інтерстеллар"] or left != ["Інтерстеллар"]:
                    P.append(tag + f"✕ у списку історії не прибрав запис з екрана: {left}")
                c.ev("document.querySelector('#knsgx .kn-fclr').click()")
                if json.loads(c.ev("localStorage.getItem('knrecent')") or "[]") != [] or st()["sg"]:
                    P.append(tag + "«Очистити історію» у списку не очистила / не закрила список")
            # ── посилання ──
            for lnk, what in (("https://toloka.to/t123456", "https"), ("toloka.to/t123456", "без схеми"),
                              ("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=Test", "magnet")):
                R.load("/kino/find")
                c.ev("localStorage.clear()")
                typ(lnk, 1.0)
                s = st()
                if not (s["live"] and s["dl"] and "Посилання на роздачу" in s["livetx"] and "Роздачі на Толоці" in s["livetx"] and s["pghid"]):
                    P.append(tag + f"{what}: нема рядка «Посилання на роздачу» з «Качати»: {s['livetx'][:120]!r}")
                if s["sg"] or s["tmdb"] or fetched("/api/find"):
                    P.append(tag + f"{what}: для посилання показано TMDB-підказки / питали /api/find: {s}")
                if shots and what == "https":
                    R.shot(f"find_{name}_link")
                key("Enter", 13)                              # Enter теж працює: повна сторінка з тим самим рядком
                if not wait_path("location.search.indexOf('q=') >= 0"):
                    P.append(tag + f"{what}: Enter не відкрив сторінку")
                else:
                    ok = False
                    for _ in range(30):
                        if c.ev("!!document.querySelector('#knrels form[action=\"/kino/manage/add\"] button')"):
                            ok = True
                            break
                        time.sleep(0.2)
                    if not ok:
                        P.append(tag + f"{what}: після Enter нема рядка «Качати»: {c.ev('document.getElementById(\"knrels\").textContent')!r}")
                if c.ev("localStorage.getItem('knrecent')"):
                    P.append(tag + f"{what}: посилання потрапило в історію: {c.ev('localStorage.getItem(\"knrecent\")')}")
            R.load("/kino/find")
            typ("https://toloka.to/abc", 1.0)
            s = st()
            if not (s["live"] and "Це не схоже на посилання" in s["livetx"] and not s["dl"] and not s["sg"]):
                P.append(tag + f"невалідне посилання: нема зрозумілого повідомлення: {s['livetx'][:120]!r}")
            typ("магнет", 0.3)                                # назва після посилання: живий блок зникає, повертається сторінка
            time.sleep(0.6)
            s = st()
            if s["live"] or s["pghid"]:
                P.append(tag + f"після повернення до назви блок посилання лишився: {s}")
            # ── XSS: запит із розміткою зберігається в історії як текст і ніде не виконується ──
            evil, quoted = '"><img src=x onerror=window.__xss=1>', '"Дюна"'
            R.load("/kino/find")
            c.ev("localStorage.clear()")
            for q_ in (evil, quoted):
                typ(q_, 0.6)
                key("Enter", 13)
                wait_path("location.search.indexOf('q=') >= 0")
                R.load("/kino/find")
            chips = c.ev("[].map.call(document.querySelectorAll('#knhist .kn-chip'),function(e){return e.textContent})")
            if chips != [quoted, evil] or c.ev("window.__xss") is not None or c.ev("document.querySelectorAll('#knhist img, #knfind img[src=x]').length"):
                P.append(tag + f"XSS: чіпи історії {chips}, __xss={c.ev('window.__xss')!r}")
            c.ev("document.querySelectorAll('#knhist .kn-chip')[1].click()")
            wait_path("location.search.indexOf('q=') >= 0")
            if c.ev("document.querySelector('#knfind input[name=q]').value") != evil or c.ev("window.__xss") is not None:
                P.append(tag + "XSS: клік по запису підставив не точний текст або виконав код")
            # ── збій мережі: підказки тихо ховаються ──
            R.load("/kino/find")
            c.ev("window.fetch=function(){return Promise.reject(new TypeError('Failed to fetch'))}")
            typ("дю", 0.9)
            s = st()
            if s["sg"] or s["errs"]:
                P.append(tag + f"збій мережі: підказки не сховались тихо: {s}")
            errs = c.ev("window.__errs")
            if errs:
                P.append(tag + f"JS-помилки: {errs}")
    finally:
        c.call("Page.removeScriptToEvaluateOnNewDocument", identifier=sid)
        c.call("Network.setUserAgentOverride", userAgent=TV_UA)
        c.call("Emulation.setDeviceMetricsOverride", width=R.size[0], height=R.size[1], deviceScaleFactor=2 if R.size == (960, 540) else 1, mobile=False)
    return P


def check_popup_xss(R: Run) -> list[str]:
    """ТВ (екранна клавіатура): «Нещодавні пошуки» зі сховища з розміткою не виконуються (раніше ea() екранувало один символ),
    запис клікабельний і підставляє точний текст; нестрокові елементи сховища ігноруються."""
    P: list[str] = []
    c = R.c
    R.set_cookie(OWNER)
    R.load("/kino")
    evil, quoted = '"><img src=x onerror=window.__xss=1>', '"Дюна" & <b>x</b> \'q\''
    c.ev("localStorage.setItem('knrecent', JSON.stringify([" + json.dumps(evil) + "," + json.dumps(quoted) + ", 5, null, {a:1}]))")
    c.ev("window.__xss = undefined; window.knOpenKbd('')")
    time.sleep(0.5)
    got = c.ev("[].map.call(document.querySelectorAll('#knres .kn-rec'),function(e){return [e.getAttribute('data-q'), e.querySelector('b').textContent]})")
    if got != [[evil, evil], [quoted, quoted]]:
        P.append(f"спливаючий пошук: записи історії спотворені або нестрокові не відсіяні: {got}")
    if c.ev("window.__xss") is not None or c.ev("document.querySelectorAll('#knres img').length"):
        P.append("спливаючий пошук: код із запису історії виконався (XSS)")
    c.ev("document.querySelectorAll('#knres .kn-rec')[1].click()")
    time.sleep(0.4)
    if c.ev("document.getElementById('knq').value") != quoted:
        P.append("спливаючий пошук: клік по запису підставив не точний текст")
    c.ev("localStorage.clear()")
    return P


def start(w_: int, h_: int, shots: str | None):
    """Сайт на тимчасовій базі + headless Chrome в режимі ТВ. → (Run, ids, cookie(uid)→str, base, stop())."""
    dpr = 2 if (w_, h_) == (960, 540) else 1
    import itsdangerous
    import uvicorn

    import bot as core
    import kino_engine
    import kinoweb as K
    import web as W

    kino_engine.SEED_ON = False                     # без qBittorrent/Толоки
    import kinofun
    import kinonew
    kinofun.CHECK_FIRST = 10 ** 9                   # фонова перевірка роздач — не в цьому тесті

    async def tmdb_page_data(kind, tid):            # сторінка фільму з TMDB без TMDB
        title = "Нема на Толоці" if tid == 778 else "Фільм із TMDB"
        return {"title": title, "original": title, "year": 2024, "overview": "Опис. " * 20, "poster": None,
                "countries": [], "seasons": None, "episodes": None}, None
    kinonew.tmdb_page_data = tmdb_page_data
    K.via_tailnet = lambda r: True
    K.spawn = lambda coro: coro.close()

    async def _dm(*a, **k):                           # «ЛС» від mon у тесті не шлемо
        return True
    K.send_login_dm = _dm
    GL.update(core=core, K=K)
    ids = seed(W, K, core)
    seed2(W, K, core, ids)

    @W.app.get("/kino/__boom")                      # збій сервера: сторінка помилки для пульта
    async def _boom(request: Request):
        raise RuntimeError("тестовий збій")

    @W.app.get("/__dpad/scrl")                      # тестова сторінка з довгим текстом у блоці прокрутки
    async def _scrl(request: Request):
        user, deny = await K.kgate(request)
        if deny:
            return deny
        txt = "".join(f"<p>Рядок довгого тексту №{i}. Це про що фільм, ким знятий і чому його варто дивитись разом.</p>" for i in range(30))
        body = ('<header class="kn-h"><h1>Тест тексту</h1></header><p><a class="kn-btn kn-pri" href="#a" data-start>Кнопка</a></p>'
                f'<div class="kn-scrl" tabindex="0" aria-label="Довгий текст">{txt}</div>'
                '<p><a class="kn-btn kn-ghost" href="#b">Після блоку</a></p>')
        return K.kpage("Тест", body, user)

    def cookie(uid: int) -> str:
        return itsdangerous.TimestampSigner(W._secret_key()).sign(
            base64.b64encode(json.dumps({"uid": uid}).encode())).decode()

    global COOKIE
    COOKIE = cookie

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(W.app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    t0 = time.time()
    while not server.started and time.time() - t0 < 20:
        time.sleep(0.1)
    base = f"http://127.0.0.1:{port}"

    chrome = os.getenv("CHROME") or next((p for p in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "/usr/bin/google-chrome", "/usr/bin/chromium",
        "/usr/bin/chromium-browser", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome") if os.path.exists(p)),
        shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome"))
    if not chrome:
        raise SystemExit("Chrome не знайдено (змінна CHROME)")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dport = s.getsockname()[1]
    prof = os.path.join(TMP, "profile")
    proc = subprocess.Popen([chrome, "--headless=new", "--mute-audio", f"--remote-debugging-port={dport}", f"--user-data-dir={prof}",
                             "--remote-allow-origins=*", "--no-first-run", "--disable-gpu", "--hide-scrollbars",
                             "--no-default-browser-check", "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
                             f"--window-size={w_},{h_}", "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop(keep: bool = False) -> None:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        server.should_exit = True
        time.sleep(1.0)
        if not keep:
            shutil.rmtree(TMP, ignore_errors=True)
            if not DATA_EXISTED:
                shutil.rmtree(DATA_DIR, ignore_errors=True)

    try:
        for _ in range(100):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{dport}/json/list", timeout=2))
                page = next(t for t in tabs if t["type"] == "page")
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        else:
            raise RuntimeError("Chrome не відповідає")
        cdp = CDP(WS(page["webSocketDebuggerUrl"]))
        for mth in ("Page.enable", "Runtime.enable", "Network.enable"):
            cdp.call(mth)
        cdp.call("Network.setUserAgentOverride", userAgent=TV_UA)
        cdp.call("Emulation.setDeviceMetricsOverride", width=w_, height=h_, deviceScaleFactor=dpr, mobile=False)
        cdp.call("Page.addScriptToEvaluateOnNewDocument", source=STUB)
    except Exception:
        stop()
        raise
    R = Run(cdp, base, (w_, h_), shots)
    return R, ids, cookie, base, stop


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--extra", action="store_true", help="додатково (інформативно) сторінки наступних етапів")
    ap.add_argument("--size", default="960x540", help="розмір вікна, CSS px (DPR 2 для 960x540, інакше 1)")
    ap.add_argument("--shots", default=None, help="тека для знімків")
    ap.add_argument("--keep", action="store_true", help="не видаляти тимчасові файли")
    ap.add_argument("--only", default="", help="лише сторінки/перевірки, у назві яких є цей підрядок")
    args = ap.parse_args()
    w_, h_ = (int(x) for x in args.size.lower().split("x"))
    dpr = 2 if (w_, h_) == (960, 540) else 1
    R, ids, cookie, base, stop = start(w_, h_, args.shots)
    results: list[dict] = []
    fails: list[str] = []
    try:
        R.set_cookie(OWNER)

        # сервер: на ТВ новий вигляд попри вибір «старий»; на комп'ютері той самий власник бачить старий
        def fetch(path, ua, uid=OWNER):
            rq = urllib.request.Request(base + path, headers={"User-Agent": ua, "Cookie": f"vm_session={cookie(uid)}"})
            return urllib.request.urlopen(rq, timeout=20).read().decode()
        srv_p: list[str] = []
        tv_html, de_html = fetch("/kino/history", TV_UA), fetch("/kino/history", DESK_UA)
        if 'class="tv app"' not in tv_html or "kn-rail" not in tv_html or "kn-hrow" not in tv_html:
            srv_p.append("ТВ-запит (власник із вибором «старий») не отримав новий вигляд із класом tv")
        if "kn-rail" not in de_html or 'class="tv app"' in de_html:
            srv_p.append("комп'ютерний запит власника: має бути новий каркас з меню, але без ТВ-розмітки")
        phone = fetch("/kino/history", "Mozilla/5.0 (Linux; Android 12) Chrome/120 KinoTV/1 v15")
        if "kn-hrow" in phone or 'class="tv app"' in phone:
            srv_p.append("телефон у програмі (без «TV» в UA) отримав ТВ-розмітку")
        results.append({"name": "сервер: ТВ завжди новий, ПК/телефон — без змін", "problems": srv_p, "stats": {}})
        if args.only in "сайт структура":
            try:
                results.append({"name": "сайт: структура (Афіша, «Улюблене», редиректи, «Пошук» із Толокою); ТВ без змін",
                                "problems": check_web_structure(base, cookie), "stats": {}})
            except Exception:  # noqa: BLE001
                results.append({"name": "сайт: структура", "problems": ["тест впав:\n" + traceback.format_exc()[-600:]], "stats": {}})

        pages = [
            ("/kino (Афіша)", "/kino", {"rail": "Афіша", "home": True}, OWNER),
            ("/kino/history (Моя)", "/kino/history", {"rail": "Історія", "start": "kn-hrow"}, OWNER),
            ("/kino/history?who=all (Усіх)", "/kino/history?who=all", {"rail": "Історія", "start": "kn-hrow"}, OWNER),
            ("/kino/history (порожньо)", "/kino/history", {"rail": "Історія", "start": "Обрати"}, NEWBIE),
        ]
        sh, mv = ids["Шерлок"], ids["Інтерстеллар"]
        pages2 = [
            ("/kino/catalog", "/kino/catalog", {"rail": "Каталог", "start": "kn-c"}, OWNER),
            ("/kino/catalog?t=series", "/kino/catalog?t=series&s=az", {"rail": "Каталог"}, OWNER),
            ("/kino/seeds", "/kino/seeds", {"rail": "Роздаємо"}, OWNER),
            (f"/kino/{sh} (серіал)", f"/kino/{sh}", {"rail": "Каталог", "start": "kn-pri"}, OWNER),
            (f"/kino/{mv} (фільм)", f"/kino/{mv}", {"rail": "Каталог", "start": "kn-pri"}, OWNER),
            ("/kino/seed/… (роздача)", f"/kino/seed/{SEED_H[0]}", {"rail": "Роздаємо", "start": "kn-pri"}, OWNER),
            ("/kino/seed/… (качається)", f"/kino/seed/{SEED_H[3]}", {"rail": "Роздаємо"}, OWNER),
            ("/kino/find?q=дюна", "/kino/find?q=%D0%B4%D1%8E%D0%BD%D0%B0", {"rail": "Пошук"}, OWNER),
            ("/kino/find (порожньо)", "/kino/find", {"rail": "Пошук", "start": "kn-fld"}, OWNER),   # «Нове в кінозалі» під полем
            ("/kino/manage", "/kino/manage", {"rail": "Додати"}, OWNER),
            ("/kino/fav (Моє)", "/kino/fav", {"rail": "Ще"}, OWNER),
            ("/kino/fav?t=all (Усіх)", "/kino/fav?t=all", {"rail": "Ще"}, OWNER),
            ("/kino/t/movie/777 (з TMDB)", "/kino/t/movie/777", {"rail": "Пошук"}, OWNER),
            ("/kino/rating", "/kino/rating", {"rail": "Ще"}, OWNER),
        ]
        if args.extra:                                      # етап 2: каталог, роздачі, фільм, пошук, Улюблене, Рейтинг
            pages += pages2
        pages = [p_ for p_ in pages if args.only in p_[0]]
        for name, path, expect, uid in pages:
            R.set_cookie(uid)
            R.press_count = 0
            try:
                res = check_page(R, name, path, expect)
            except Exception:  # noqa: BLE001
                res = {"name": name, "problems": ["тест впав:\n" + traceback.format_exc()[-600:]], "stats": {}}
            res["presses"] = R.press_count
            results.append(res)
        R.set_cookie(OWNER)
        if args.extra:
            if args.only in "вхід очікування":
                results.append({"name": "вхід і очікування: клавіатура ніка, код, «Назад»", "problems": check_login(R), "stats": {}})
            if args.only in "стани":
                results += check_states(R, ids)
                results += check_misc_pages(R, ids)
        for name, fn in [c_ for c_ in (("смуга меню зверху (лого, порядок, ▦, тема)", lambda: check_rail(R)),
                         ("OK: пілюлі, ▶-рядки, прибрані, «Ще раз»", lambda: check_history_actions(R, ids)),
                         ("повернення фокуса на той самий рядок", lambda: check_return_focus(R)),
                         ("блок довгого тексту .kn-scrl", lambda: check_scrl(R))) if args.only in c_[0]] + [c_ for c_ in (
                         ("пошук: екранна клавіатура, результати, «Назад»", lambda: check_keyboard(R)),
                         ("фільм: ▶/⋯, вкладки від фокуса, .kn-scrl, сезони, діалог", lambda: check_film_ui(R, ids)),
                         ("роздача: ▶ · Забрати · ⋯, «Деталі», діалог", lambda: check_seed_ui(R)),
                         ("Афіша: Продовжити / друзі → KinoTV.play, повернення", lambda: check_afisha_cards(R)),
                         ("Додати фільм: клавіатура → результати → діалог", lambda: check_manage_flow(R))) if args.extra and args.only in c_[0]]:
            try:
                results.append({"name": name, "problems": fn(), "stats": {}})
            except Exception:  # noqa: BLE001
                results.append({"name": name, "problems": ["тест впав:\n" + traceback.format_exc()[-600:]], "stats": {}})
        if args.extra and args.only in "список пульт":
            try:
                results.append({"name": "ТВ: «Повідомити», «+ мені теж», «Прибрати» пультом", "problems": check_list_tv(R), "stats": {}})
            except Exception:  # noqa: BLE001
                results.append({"name": "ТВ: список пультом", "problems": ["тест впав:\n" + traceback.format_exc()[-800:]], "stats": {}})
        if args.extra and args.only in "сайт список":
            try:
                results.append({"name": "сайт: «Мій список» / «Усіх» — 390 і 1440, «+ мені теж», «Прибрати», рулетка", "problems": check_list_web(R), "stats": {}})
            except Exception:  # noqa: BLE001
                results.append({"name": "сайт: «Мій список» / «Усіх»", "problems": ["тест впав:\n" + traceback.format_exc()[-800:]], "stats": {}})
        if args.only in "сайт пошук find xss":
            try:
                results.append({"name": "ТВ-пошук: історія з розміткою не виконується (XSS)", "problems": check_popup_xss(R), "stats": {}})
            except Exception:  # noqa: BLE001
                results.append({"name": "ТВ-пошук XSS", "problems": ["тест впав:\n" + traceback.format_exc()[-800:]], "stats": {}})
        if args.only in "сайт пошук find":
            try:
                results.append({"name": "сайт: «Пошук» — живі підказки, історія, посилання", "problems": check_find_live(R, args.shots), "stats": {}})
            except Exception:  # noqa: BLE001
                results.append({"name": "сайт: «Пошук» наживо", "problems": ["тест впав:\n" + traceback.format_exc()[-800:]], "stats": {}})
    except Exception:  # noqa: BLE001
        fails.append("падіння прогону:\n" + traceback.format_exc())
    finally:
        stop(args.keep)

    print(f"\nПульт ТВ · вікно {w_}×{h_} @{dpr}x · UA …KinoTV/1 v15 TV\n")
    wide = max(len(r["name"]) for r in results) + 2
    bad = 0
    for r in results:
        ok = not r["problems"]
        bad += not ok
        stats = " · ".join(f"{k}: {v}" for k, v in r["stats"].items())
        print(f"{'OK ' if ok else '✗  '} {r['name']:<{wide}} {stats}")
        for p in r["problems"]:
            print(f"      - {p}")
    for f in fails:
        print("✗", f)
    print("\n" + ("✓ усе гаразд" if not bad and not fails else f"✗ помилок: {bad + len(fails)}"))
    return 1 if bad or fails else 0


if __name__ == "__main__":
    sys.exit(main())
