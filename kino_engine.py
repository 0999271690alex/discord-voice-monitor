"""Кінозал без Discord: посилання → торент → qBittorrent → вибір серій → завантаження.

Спільне для бота (посилання в чаті) і сайту (/kino/manage). Стан — у таблиці kino_items, тож що почав
сайт, те далі веде kino_loop у боті (прогрес, перепакування, «готово», роздача).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import time
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

import kino

MAX_GB = float(os.getenv("KINO_MAX_GB", "250"))   # одна роздача / один вибір серій — не більше
DAY = 86400

RE_MAGNET = re.compile(r"magnet:\?[^\s<>\"'`]+", re.I)
RE_TOLOKA = re.compile(r"https?://(?:www\.)?toloka\.to/(?:t(\d+)|viewtopic\.php\?(?:\S*?&)?t=(\d+))", re.I)
RE_TORRENT_URL = re.compile(r"https?://[^\s<>\"'`]+\.torrent(?:\?[^\s<>\"'`]*)?", re.I)
RE_BTIH = re.compile(r"xt=urn:btih:([0-9a-f]{40}|[a-z2-7]{32})", re.I)

_qbit: kino.Qbit | None = None
log = logging.getLogger(__name__)


# uid → ліміт у ГБ для цієї людини (None — загальний MAX_GB). Ставить сайт (роль 🍿 Кінолох).
limit_for = lambda uid: None  # noqa: E731


def _max_gb(uid) -> float:
    lim = limit_for(uid) if uid else None
    return min(MAX_GB, lim) if lim else MAX_GB


def qbit() -> kino.Qbit:
    """Один клієнт на цикл подій: httpx-з'єднання не переживають чужий (закритий) цикл."""
    global _qbit
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _qbit is None or getattr(_qbit, "_loop", None) is not loop:
        _qbit = kino.Qbit()
        _qbit._loop = loop
    return _qbit


def now() -> int:
    return int(time.time())


# Підказка, коли бот не може сам узяти торент зі сторінки/посилання (сайт за захистом, не віддає файл тощо)
SITE_HINT = ("Бот не зміг відкрити цей сайт. Скачай .torrent у браузері й додай його кнопкою «Додати .torrent файлом» "
             "на сторінці «Пошук» (на телефоні чи комп'ютері).")


class Duplicate(kino.KinoError):
    """Цей торент (hash) уже є в кінозалі — вдруге не додаємо. iid/title — наявний запис."""
    def __init__(self, iid: int, title: str, active: bool = False):
        self.iid, self.title, self.active = iid, title, active
        super().__init__(("Цей торент вже качається: " if active else "Цей торент вже є в кінозалі: ") + title)


# ─── Посилання ──────────────────────────────────────────────────────────────

def find_link(text: str) -> str | None:
    """Перше посилання, яке вміємо взяти: magnet, сторінка Толоки або пряме .torrent."""
    for rx in (RE_MAGNET, RE_TOLOKA, RE_TORRENT_URL):
        m = rx.search(text or "")
        if m:
            return m.group(0)
    return None


def _bdec(b: bytes, i: int, depth: int = 0):
    if depth > 40:
        raise ValueError("bencode: надто глибоко")
    c = b[i:i + 1]
    if c == b"i":
        j = b.index(b"e", i)
        return int(b[i + 1:j]), j + 1
    if c == b"l":
        i += 1
        out = []
        while b[i:i + 1] != b"e":
            v, i = _bdec(b, i, depth + 1)
            out.append(v)
        return out, i + 1
    if c == b"d":
        i += 1
        d = {}
        while b[i:i + 1] != b"e":
            k, i = _bdec(b, i, depth + 1)
            v, i = _bdec(b, i, depth + 1)
            d[k] = v
        return d, i + 1
    j = b.index(b":", i)
    n = int(b[i:j])
    if n < 0:                                      # від'ємна довжина зациклювала розбір на місці
        raise ValueError("bencode: від'ємна довжина")
    return b[j + 1:j + 1 + n], j + 1 + n


def torrent_info(data: bytes) -> dict:
    """{name, size, hash} з .torrent (hash — infohash v1, як у qBittorrent)."""
    d, _ = _bdec(data, 0)
    info = d[b"info"]
    k = data.index(b"4:infod") + 6
    _, end = _bdec(data, k)
    name = (info.get(b"name.utf-8") or info.get(b"name") or b"").decode("utf-8", "replace")
    if b"files" in info:
        size = sum(f.get(b"length", 0) for f in info[b"files"])
    else:
        size = info.get(b"length", 0)
    return {"name": name, "size": int(size), "hash": hashlib.sha1(data[k:end]).hexdigest()}


def torrent_files(data: bytes) -> list[str]:
    """Шляхи файлів усередині .torrent (як їх покаже qBittorrent: «тека/файл»)."""
    d, _ = _bdec(data, 0)
    info = d[b"info"]
    name = (info.get(b"name.utf-8") or info.get(b"name") or b"").decode("utf-8", "replace")
    if b"files" not in info:
        return [name]
    out = []
    for f in info[b"files"]:
        parts = f.get(b"path.utf-8") or f.get(b"path") or []
        out.append("/".join([name] + [x.decode("utf-8", "replace") for x in parts]))
    return out


def group_key(it) -> str:
    """Один серіал з кількох записів: докачані з тієї ж роздачі (той самий hash) або автоскачані нові серії (grp)."""
    keys = it.keys() if hasattr(it, "keys") else it
    return (it["grp"] if "grp" in keys and it["grp"] else None) or it["hash"] or f"id{it['id']}"


def group_items(db, it, states=("ready",)) -> list:
    g = group_key(it)
    marks = ",".join("?" * len(states))
    rows = db.q(f"SELECT * FROM kino_items WHERE guild_id=? AND state IN ({marks}) AND (grp=? OR (grp IS NULL AND hash=?)) "
                "ORDER BY id", (it["guild_id"], *states, g, g))
    return rows or [it]


def magnet_info(m: str) -> dict:
    q = parse_qs(urlsplit(m).query)
    h = RE_BTIH.search(m)
    hx = ""
    if h:
        v = h.group(1)
        hx = v.lower() if len(v) == 40 else base64.b32decode(v.upper()).hex()
    try:
        size = int((q.get("xl") or ["0"])[0])
    except ValueError:
        size = 0
    return {"name": unquote((q.get("dn") or [""])[0]).replace("+", " "), "size": size, "hash": hx}


def _public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for inf in infos:
        a = ipaddress.ip_address(inf[4][0])
        if a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast:
            return False
    return True


async def resolve(link: str, client: httpx.AsyncClient) -> dict:
    """Посилання → {"torrent": bytes|None, "magnet": str|None, "release": назва роздачі}."""
    link = link.strip()
    if link.lower().startswith("magnet:"):
        return {"torrent": None, "magnet": link, "release": magnet_info(link)["name"] or "magnet"}
    m = RE_TOLOKA.match(link)
    if m:
        t = int(m.group(1) or m.group(2))
        for attempt in range(2):
            try:
                d = await kino.worker("POST", "/toloka", client, json={"t": t})
                return {"torrent": base64.b64decode(d["torrent"]), "magnet": None, "release": d["title"],
                        "src": f"https://toloka.to/t{t}", "voices": d.get("voices") or []}
            except kino.KinoError as e:
                if str(e) != "login" or attempt:
                    raise kino.KinoError("Толока: " + ("сесія злетіла — перезайди в Jackett" if str(e) == "login" else str(e)))
                try:
                    await kino.search("кіно", client)       # Jackett перелогіниться на Толоці
                except Exception:  # noqa: BLE001
                    pass
    u = urlsplit(link)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise kino.KinoError("не розумію це посилання (треба magnet, сторінку Толоки або .torrent)")
    if not await asyncio.to_thread(_public_host, u.hostname):
        raise kino.KinoError("це посилання веде у локальну мережу — не беру")
    try:
        r = await client.get(link, timeout=30, follow_redirects=False)
    except httpx.HTTPError:
        raise kino.KinoError(SITE_HINT)
    loc = r.headers.get("location", "")
    if r.status_code in (301, 302, 303, 307, 308) and loc.startswith("magnet:"):
        return {"torrent": None, "magnet": loc, "release": magnet_info(loc)["name"] or "magnet"}
    if r.status_code != 200 or not r.content.startswith(b"d") or len(r.content) > 10_000_000:
        raise kino.KinoError(SITE_HINT)
    return {"torrent": r.content, "magnet": None, "release": torrent_info(r.content)["name"]}


def guess_title(release: str) -> tuple[str, int | None]:
    """«Менталіст (Сезон 4) / The Mentalist (Season 4) (2011-2012) WEB-DL» → («Менталіст», 2011)."""
    y = re.search(r"(?<!\d)(19[3-9]\d|20[0-4]\d)(?!\d)", release)
    t = re.split(r"\s+/\s+", release)[0]
    t = re.split(r"[(\[]|(?<!\d)(?:19[3-9]\d|20[0-4]\d)(?!\d)|\bS\d{1,2}(?:E\d+)?\b|\bseason\b|\bсезон|"
                 r"\b(?:480|576|720|1080|2160)p\b|\b(?:web|bdrip|hdrip|webrip|dvdrip|bluray|hdtv|remux)", t, flags=re.I)[0]
    t = re.sub(r"[._]+", " ", t).strip(" -–—:")
    return (t or release[:60]), (int(y.group(1)) if y else None)


async def find_tmdb(release: str, client: httpx.AsyncClient) -> dict | None:
    if not kino.TMDB_TOKEN:
        return None
    title, year = guess_title(release)
    try:
        res = await kino.tmdb_search(title, client)
    except (kino.KinoError, httpx.HTTPError):
        return None
    def norm(s: str) -> str:
        return re.sub(r"[^\w]+", " ", (s or "").lower()).strip()

    want = norm(title)
    # лише якщо назва справді схожа — інакше краще без постера, ніж з чужим
    candidates = res
    res = [r for r in candidates if want and len(want) >= 3 and any(
        n and (want in n or n in want) for n in (norm(r.get("title", "")), norm(r.get("original", ""))))]
    if not res and year and len(want) >= 3:
        # Романізовану назву TMDB може знати лише як альтернативну, тоді як
        # основні назви повертаються українською та мовою оригіналу.
        # Потрібні повний збіг назви і рік, щоб не прив'язати чужий фільм.
        async def exact_alternative(r):
            if r.get("year") != year or r.get("kind") not in ("movie", "series"):
                return None
            ident = r.get("id")
            if not isinstance(ident, int) or ident <= 0:
                return None
            kind = "tv" if r["kind"] == "series" else "movie"
            try:
                reply = await client.get(f"https://api.themoviedb.org/3/{kind}/{ident}/alternative_titles",
                                         headers={"Authorization": f"Bearer {kino.TMDB_TOKEN}"}, timeout=5)
                if reply.status_code != 200:
                    return None
                data = reply.json()
                names = data.get("titles") or data.get("results") or []
                if any(isinstance(v, dict) and norm(v.get("title") or "") == want for v in names):
                    return r
            except (httpx.HTTPError, ValueError, TypeError, AttributeError):
                pass
            return None
        try:
            alternatives = await asyncio.wait_for(
                asyncio.gather(*(exact_alternative(r) for r in candidates[:8])), timeout=6)
            res = [r for r in alternatives if r is not None]
        except asyncio.TimeoutError:
            pass
    if year:
        for r in res:
            if r.get("year") and abs(r["year"] - year) <= 1:
                return r
    return res[0] if res else None


# ─── Місце ──────────────────────────────────────────────────────────────────

async def disk() -> dict:
    async with httpx.AsyncClient() as c:
        return await kino.worker("GET", "/disk", c)


ACTIVE = ("meta", "choosing", "downloading", "processing")


def torrent_shared(db, h: str | None, iid: int) -> bool:
    """Цей самий торент зараз потрібен іншому запису (докачування серій з тієї ж роздачі) або роздавачу?"""
    if h and db.meta(f"seedhold:{h}") == "1":
        return True
    return bool(h and db.q(f"SELECT 1 FROM kino_items WHERE hash=? AND id!=? AND (state IN {ACTIVE} OR seeding=1)",
                           (h, iid)))


def present_names(db, h: str, iid: int) -> set[str]:
    """Файли (шлях у торенті), які з цієї роздачі вже є в інших записах. У готового запису — лише те, що справді
    лишилось у кінозалі: після видалення сезону його назви в `files` залишаються (вони тримають роздавання)."""
    have: set[str] = set()
    for r in db.q("SELECT state, files, meta FROM kino_items WHERE hash=? AND id!=? AND state NOT IN ('removed','error')",
                  (h, iid)):
        try:
            names = {f["src"].split("/", 1)[1] for f in json.loads(r["meta"] or "{}").get("files", []) if "/" in f.get("src", "")}
            if r["state"] != "ready" or not names:          # ще качається чи обробляється — рахуємо все вибране
                names |= {f["name"] for f in json.loads(r["files"] or "[]")}
            have |= names
        except (ValueError, KeyError, TypeError):
            continue
    return have


# ─── Версії фільму: однакова тривалість → один перегляд (кімната й прогрес спільні) ───────────────
VERSION_DUR_TOL = 2.0       # с: тривалість версій різниться не більше — це той самий монтаж


def _meta(it) -> dict:
    try:
        return json.loads(it["meta"] or "{}")
    except (ValueError, TypeError):
        return {}


def movie_dur(it) -> float:
    """Тривалість єдиного файлу фільму (с); 0 — невідома або файлів кілька (CD1/CD2): тоді в групу не входить."""
    files = _meta(it).get("files") or []
    if len(files) != 1 or not isinstance(files[0], dict):
        return 0.0
    try:
        d = float(files[0].get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0
    return d if d > 0 else 0.0


def movie_n(it) -> int | None:
    """Номер єдиного файлу фільму (воркер нумерує з 0); None — файлів не один."""
    files = _meta(it).get("files") or []
    if len(files) != 1 or not isinstance(files[0], dict):
        return None
    try:
        return int(files[0].get("n") or 0)
    except (TypeError, ValueError):
        return None


def version_cluster(it, rows) -> list:
    """Версії одного перегляду, до яких належить it, серед rows (той самий фільм і гільдія).
    Тривалості сортуються, і сусідні з різницею ≤ VERSION_DUR_TOL — одна група (ланцюжок, тож primary в усіх
    учасників однаковий). Записи без тривалості в групу не входять. Результат — за id; primary = перший."""
    if not it or it["kind"] != "movie" or not it["tmdb_id"] or it["state"] != "ready" or not movie_dur(it):
        return [it] if it else []
    pool = [(movie_dur(r), r["id"], r) for r in rows
            if r["id"] != it["id"] and movie_dur(r) and movie_n(r) == movie_n(it)]
    pool.append((movie_dur(it), it["id"], it))
    pool.sort(key=lambda x: (x[0], x[1]))
    clusters, cur = [], [pool[0]]
    for x in pool[1:]:
        if x[0] - cur[-1][0] <= VERSION_DUR_TOL:
            cur.append(x)
        else:
            clusters.append(cur)
            cur = [x]
    clusters.append(cur)
    mine = next(c for c in clusters if any(x[1] == it["id"] for x in c))
    return [x[2] for x in sorted(mine, key=lambda x: x[1])]


def version_group(db, it) -> list:
    """Рядки kino_items — версії одного перегляду (мінімум сам it). Серіали, не готові й без тривалості — лише it."""
    if not it or it["kind"] != "movie" or not it["tmdb_id"] or it["state"] != "ready" or not movie_dur(it):
        return [it] if it else []
    rows = db.q("SELECT * FROM kino_items WHERE guild_id=? AND kind='movie' AND tmdb_id=? AND state='ready' "
                "ORDER BY id", (it["guild_id"], it["tmdb_id"]))
    return version_cluster(it, rows)


def watch_done(pos, dur) -> bool:
    """Те саме правило «додивлено», що kinoweb.is_done (≥ 93 % або лишились титри); тест звіряє обидва."""
    pos, dur = pos or 0, dur or 0
    return dur > 0 and (pos >= dur * 0.93 or dur - pos <= min(240, dur * 0.15))


def watch_sync(db, pid: int, ids: list[int], uid: int | None = None, n: int | None = None,
               latest_wins: bool = False) -> None:
    """Звести прогрес групи версій під primary (pid). Рядки під іншими id не чіпаємо (лише копіюємо).
    Для кожної пари (людина, файл) серед рядків ids:
      - є «додивлено» — pid-рядок стає додивленим (pos/dur від найсвіжішого додивленого), якщо ще не такий;
      - нема pid-рядка — створюємо з найсвіжішого;
      - latest_wins (лише при видаленні версії): pid-рядок не додивлений, а десь свіжіша позиція — беремо її;
      - інакше pid-рядок лишається як є.
    seen (біти переглянутих шматків) об'єднується з усіх рядків, ts = найновіший."""
    if len(ids) < 2 and pid in ids:
        return
    allids = list(dict.fromkeys([pid, *ids]))
    sql = "SELECT * FROM kino_watch WHERE item_id IN (%s)" % ",".join("?" * len(allids))
    args: list = list(allids)
    if uid is not None:
        sql += " AND uid=?"
        args.append(uid)
    if n is not None:
        sql += " AND n=?"
        args.append(n)
    by: dict = {}
    for r in db.q(sql + " ORDER BY ts DESC", tuple(args)):
        by.setdefault((r["uid"], r["n"]), []).append(r)
    for (u, k), rows in by.items():
        own = next((r for r in rows if r["item_id"] == pid), None)
        done = next((r for r in rows if watch_done(r["pos"], r["dur"])), None)      # найсвіжіший додивлений
        seen = 0
        for r in rows:
            try:
                seen |= int(r["seen"] or "0", 16)
            except ValueError:
                pass
        seen_s = format(seen, "x") if seen else None
        ts = max(r["ts"] or 0 for r in rows)
        if own is None:
            src = done or rows[0]
            db.x("INSERT OR IGNORE INTO kino_watch(uid, item_id, n, pos, dur, ts, seen) VALUES(?,?,?,?,?,?,?)",
                 (u, pid, k, src["pos"], src["dur"], ts if done else src["ts"], seen_s))
        elif done is not None and not watch_done(own["pos"], own["dur"]):
            db.x("UPDATE kino_watch SET pos=?, dur=?, ts=?, seen=? WHERE uid=? AND item_id=? AND n=?",
                 (done["pos"], done["dur"], ts, seen_s, u, pid, k))
        elif latest_wins and rows[0]["item_id"] != pid and (rows[0]["ts"] or 0) > (own["ts"] or 0):
            db.x("UPDATE kino_watch SET pos=?, dur=?, ts=?, seen=? WHERE uid=? AND item_id=? AND n=?",
                 (rows[0]["pos"], rows[0]["dur"], rows[0]["ts"], seen_s, u, pid, k))
        elif seen_s != (own["seen"] or None) and len(rows) > 1:
            db.x("UPDATE kino_watch SET seen=? WHERE uid=? AND item_id=? AND n=?", (seen_s, u, pid, k))


def watch_handover(db, iid: int) -> None:
    """Перед видаленням версії: її прогрес переходить до нового primary групи (інакше він зникне з читання).
    Немає інших версій — нічого не робимо. Викликати ДО зміни стану на 'removed'. Помилка не блокує видалення."""
    try:
        rows = db.q("SELECT * FROM kino_items WHERE id=?", (iid,))
        if not rows:
            return
        it = rows[0]
        group = version_group(db, it)
        others = [r for r in group if r["id"] != iid]
        if not others:
            return
        rest = version_cluster(others[0], others)           # група без видаленої (ланцюжок міг розірватись)
        ids = [r["id"] for r in rest]
        watch_sync(db, min(ids), ids + [iid], latest_wins=True)
        db.x("UPDATE OR IGNORE kino_rate SET item_id=? WHERE item_id=? AND n=-1", (min(ids), iid))   # оцінки фільму — теж
    except Exception:  # noqa: BLE001
        log.exception("kino: watch_handover %s", iid)


CLEAN_KEY = "kinoclean:"    # meta: файли видаленого запису, які ще треба прибрати (торент і/або тека воркера)
CLEAN_RETRY = 300           # с між спробами


async def remove(db, iid: int, down: set | None = None) -> None:
    """Прибрати з кінозалу одразу; файли — зараз, а якщо qBittorrent чи воркер мовчить, то пізніше (cleanup_pending).
    down — спільний набір, коли видаляють кілька записів поспіль: хто вже не відповів, того вдруге не чекаємо."""
    rows = db.q("SELECT * FROM kino_items WHERE id=?", (iid,))
    if not rows:
        return
    it = rows[0]
    watch_handover(db, iid)                      # прогрес версії переходить до нового primary групи
    todo = {"hash": it["hash"], "torrent": bool(it["hash"]), "worker": True, "at": now(), "next": now() + CLEAN_RETRY}
    db.set_meta(f"{CLEAN_KEY}{iid}", json.dumps(todo))       # спершу запамʼятати: переживе й падіння процесу
    db.x("UPDATE kino_items SET state='removed', seeding=0 WHERE id=?", (iid,))
    await _cleanup(db, iid, todo, down=down)


async def _cleanup(db, iid: int, todo: dict, retry: bool = False, down: set | None = None) -> None:
    """Одна спроба прибрати файли запису iid. down — хто вже не відповів у цьому проході (вдруге не чекаємо)."""
    down = set() if down is None else down
    key = f"{CLEAN_KEY}{iid}"
    rows = db.q("SELECT state, seeding FROM kino_items WHERE id=?", (iid,))
    if not rows or rows[0]["state"] not in ("removed", "error") or (rows[0]["state"] == "error" and rows[0]["seeding"]):
        db.x("DELETE FROM meta WHERE key=?", (key,))         # запис знову живий — нічого його не чіпаємо
        return
    if todo.get("torrent") and "qbit" not in down:
        h = todo["hash"]
        try:
            async with _ADD_LOCK:                            # щоб add() не підхопив торент посеред видалення
                ours = not torrent_shared(db, h, iid)        # докачування, інший запис чи роздавач — не чіпаємо
                if ours and retry:                           # за цей час той самий торент могли додати заново
                    t = next((x for x in await qbit().all() if x.get("hash") == h), None)
                    ours = bool(t and (t.get("added_on") or 0) <= todo["at"] + 60
                                and SEED_TAG not in (t.get("tags") or "").split(", "))
                    ours = ours and not torrent_shared(db, h, iid)   # сайт (інший процес) міг додати його, поки чекали
                if ours:
                    await qbit().delete(h, files=True)
            todo["torrent"] = False
        except (kino.KinoError, httpx.HTTPError, ValueError) as e:
            down.add("qbit")
            log.warning("kino remove %s: qBittorrent: %s", iid, e)
    if todo.get("worker") and "worker" not in down:
        try:
            async with httpx.AsyncClient() as c:
                await kino.worker("POST", "/delete", c, json={"id": f"k{iid}"})
            todo["worker"] = False
        except (httpx.HTTPError, ValueError) as e:           # не відповідає взагалі
            down.add("worker")
            log.warning("kino remove %s: воркер: %s", iid, e)
        except kino.KinoError as e:                          # відповів помилкою (ще зупиняє роботу) — інші пробуємо
            log.warning("kino remove %s: воркер: %s", iid, e)
    if todo.get("torrent") or todo.get("worker"):
        todo["next"] = now() + CLEAN_RETRY
        db.set_meta(key, json.dumps(todo))
    else:
        db.x("DELETE FROM meta WHERE key=?", (key,))


async def cleanup_pending(db) -> None:
    """Повторити прибирання, яке не вдалося. Кличе kino_loop у боті."""
    down: set = set()
    for r in db.q("SELECT key, value FROM meta WHERE substr(key, 1, ?)=?", (len(CLEAN_KEY), CLEAN_KEY)):
        try:
            iid = int(r["key"][len(CLEAN_KEY):])
            todo = json.loads(r["value"])
            due = todo["next"] <= now()
        except (ValueError, KeyError, TypeError):
            db.x("DELETE FROM meta WHERE key=?", (r["key"],))
            continue
        if due:
            await _cleanup(db, iid, todo, retry=True, down=down)


async def free_bytes(db, gid: int) -> int:
    """Скільки ще влазить: ліміт − зайняте на диску − те, що вже качається чи от-от почне."""
    d = await disk()
    reserved = sum(r["size"] or 0 for r in db.q(
        "SELECT size FROM kino_items WHERE guild_id=? AND state IN ('meta','choosing','downloading')", (gid,)))
    return int(kino.LIMIT_GB * 2**30) - d["downloads"] - d["library"] - reserved


async def make_room(db, gid: int, need: int) -> None:
    """Перевірити місце під need байт. Самі нічого не видаляємо (роздаємо завжди) — kino.NoSpace, і людина вибирає,
    що прибрати (/kino/space)."""
    free = await free_bytes(db, gid)
    if free < need:
        raise kino.NoSpace(need - free)


def space_candidates(db, gid: int) -> list:
    """Що можна прибрати, щоб звільнити місце: готові записи, спершу ті, що найдовше ніхто не дивився."""
    return db.q("SELECT * FROM kino_items WHERE guild_id=? AND state='ready' ORDER BY COALESCE(last_watch, ready_ts)", (gid,))


# ─── Додати → (вибір серій) → качати ────────────────────────────────────────

def _err(db, iid: int, msg: str) -> None:
    db.x("UPDATE kino_items SET state='error', error=? WHERE id=?", (msg[:300], iid))


_ADD_LOCK = asyncio.Lock()           # перевірка дубля й INSERT розділені await-ами: два однакових додавання разом не пройдуть


async def add(db, gid: int, uid: int, src: dict, tmdb: dict | None = None) -> int:
    async with _ADD_LOCK:
        return await _add(db, gid, uid, src, tmdb)


async def _add(db, gid: int, uid: int, src: dict, tmdb: dict | None = None) -> int:
    """Створити запис і віддати торент qBittorrent (на паузі). Список файлів дочекається finish()."""
    info = torrent_info(src["torrent"]) if src.get("torrent") else magnet_info(src["magnet"])
    release = src.get("release") or info["name"] or "роздача"
    size = info["size"]
    p = kino.parse_release(release)
    pack = p["series"]                       # серіал: ліміт рахуємо по вибраних серіях, не по всій роздачі
    reuse_path = None
    dups = db.q("SELECT * FROM kino_items WHERE hash=? AND state NOT IN ('removed','error')",
                (info["hash"],)) if info["hash"] else []
    if any(d["kind"] == "series" for d in dups):
        pack = True
    lim = _max_gb(uid)
    if size > lim * 2**30 and not pack:
        raise kino.KinoError(f"роздача {kino.gb(size)} — забагато (максимум {lim:g} ГБ)")
    if p["is3d"]:
        raise kino.KinoError("це 3D-версія — шукай звичайну")
    if dups:
        d0 = next((d for d in dups if d["state"] in ACTIVE), dups[0])
        dt = (d0["title"] or d0["release"] or "роздача") + (f" ({d0['year']})" if d0["year"] else "")
        if d0["state"] in ACTIVE:
            raise Duplicate(d0["id"], dt, active=True)
        if not pack:
            raise Duplicate(d0["id"], dt)
        # Усе відео з цієї роздачі вже скачане — докачувати нема чого. Без цієї перевірки старий торент зняли б, новий
        # лишився б на паузі («усі серії вже є»), і роздавання мовчки припинилось би.
        if src.get("torrent"):
            videos = {n for n in torrent_files(src["torrent"]) if kino.is_video(n)}
            if videos and videos <= present_names(db, info["hash"], 0):
                raise Duplicate(d0["id"], dt)
        # серіал: докачуємо інші серії новим записом. qBittorrent не прийме ту саму роздачу двічі, тому старий
        # торент знімаємо, АЛЕ БЕЗ ФАЙЛІВ: новий кладемо в ту саму теку — він перевірить уже скачані серії
        # і роздаватиме їх далі разом з новими (раніше оригінали стирались і роздача зникала).
        # Мітка: поки торента в qBittorrent нема, цикл бота не має зняти зі старого запису «роздається» — інакше
        # скасування вибору чи видалення потім стерло б файли всіх сезонів.
        db.set_meta(f"readd:{info['hash']}", str(int(time.time())))
        try:
            by_hash = {t.get("hash"): t for t in await qbit().all()}
        except (kino.KinoError, httpx.HTTPError):
            by_hash = {}
        for d in dups:
            if d["seeding"]:
                old = by_hash.get(d["hash"])
                if old and old.get("save_path") and not reuse_path:
                    reuse_path = old["save_path"].rstrip("/")
                try:
                    await qbit().delete(d["hash"], files=False)
                except (kino.KinoError, httpx.HTTPError):
                    pass
                await asyncio.sleep(2)
    await make_room(db, gid, 0 if pack else size)
    if pack:
        size = 0
    if tmdb is None:
        async with httpx.AsyncClient() as c:
            tmdb = await find_tmdb(release, c)
        if not tmdb:
            tmdb = await find_by_page(db, src.get("src"), release)
    title, year = guess_title(release)
    if tmdb:
        title, year = tmdb["title"], tmdb.get("year") or year
    kind = "series" if (tmdb or {}).get("kind") == "series" or p["series"] else "movie"
    iid = db.x("INSERT INTO kino_items(guild_id, title, year, kind, tmdb_id, poster, overview, release, size, added_by,"
               " ts, state, hash, src, voices, grp) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (gid, title, year, kind, (tmdb or {}).get("id"), (tmdb or {}).get("poster"), (tmdb or {}).get("overview"),
                release, size, uid, now(), "meta", info["hash"] or None, src.get("src"),
                json.dumps(src["voices"], ensure_ascii=False) if src.get("voices") else None, src.get("grp")))
    if p["too_big_res"]:                             # 4K — свідомо, з попередженням на сторінці (без цього воркер його не візьме)
        db.set_meta(f"allow4k:{iid}", "1")
    try:
        # Торент міг лишитися в qBittorrent після зупиненої спроби (kino_abandon): той самий hash вдруге не додається,
        # тож чіпляємо новий тег до наявного, а файли лишаються на місці.
        if not (info["hash"] and await _retag_existing(db, info["hash"], iid)):
            await qbit().add(torrent=src.get("torrent"), url=src.get("magnet"), tag=f"k{iid}", paused=True, savepath=reuse_path)
    except (kino.KinoError, httpx.HTTPError) as e:
        _err(db, iid, str(e))
        raise
    if info["hash"]:                                 # покинуті спроби з цим торентом більше його не тримають
        db.x("UPDATE kino_items SET seeding=0 WHERE hash=? AND state='error' AND seeding=1 AND id!=?", (info["hash"], iid))
    return iid


async def _retag_existing(db, h: str, iid: int) -> bool:
    """Торент уже є в qBittorrent (лишився після покинутої спроби) → дати йому тег нового запису. → знайшли?"""
    q = qbit()
    t = next((t for t in await q.all() if t.get("hash") == h), None)
    if t is None:
        return False
    if SEED_TAG in [x.strip() for x in str(t.get("tags") or "").split(",")]:
        db.set_meta(f"seedhold:{h}", "1")            # роздача роздавача: видалення фільму її файлів не чіпає
    await q.call("POST", "/torrents/addTags", data={"hashes": h, "tags": f"k{iid}"})
    return True


async def finish(db, iid: int, announce: bool = True) -> dict:
    """Дочекатись списку файлів → фільм одразу качати, серіал — state=choosing і список серій у pick."""
    tag = f"k{iid}"
    try:
        t = None
        for _ in range(90):                          # magnet: до 3 хв на список файлів
            t = await qbit().by_tag(tag)
            if t and t.get("hash") and await qbit().metadata_ready(t["hash"]):
                break
            await asyncio.sleep(2)
        else:
            raise kino.KinoError("торент не дав списку файлів (немає сідів?)")
        db.x("UPDATE kino_items SET hash=? WHERE id=?", (t["hash"], iid))
        files = await qbit().files(t["hash"])
        lay = kino.layout(files)
        if not lay["videos"]:
            raise kino.KinoError("у роздачі немає відео")
        if any(kino.RE_4K.search(v["name"]) for v in lay["videos"]):
            db.set_meta(f"allow4k:{iid}", "1")       # у назві роздачі не було, а файли — 4K: теж дозволяємо, з попередженням
    except (kino.KinoError, httpx.HTTPError) as e:
        await remove(db, iid)
        _err(db, iid, str(e))
        return {"state": "error", "error": str(e)}
    have = present_names(db, t["hash"], iid)
    if have:                                         # докачування: уже скачані серії не пропонуємо
        lay["videos"] = [v for v in lay["videos"] if v["name"] not in have]
        lay["series"] = True
        if not lay["videos"]:
            await remove(db, iid)
            _err(db, iid, "усі серії з цієї роздачі вже є в кінозалі")
            return {"state": "error", "error": "усі серії з цієї роздачі вже є в кінозалі"}
    if lay["series"]:
        pick = [{"index": v["index"], "name": v["name"], "size": v["size"], "season": v.get("season"),
                 "episode": v.get("episode")} for v in lay["videos"]]
        db.x("UPDATE kino_items SET state='choosing', kind='series', pick=? WHERE id=?",
             (json.dumps(pick, ensure_ascii=False), iid))
        return {"state": "choosing", "count": len(pick)}
    vids = sorted(lay["videos"], key=lambda v: -v["size"])
    chosen = [v["index"] for v in vids if v["size"] >= vids[0]["size"] * 0.35][:4]   # CD1/CD2
    try:
        await start(db, iid, chosen, announce)
    except kino.KinoError as e:           # не влазить на диск або більший за ліміт людини: прибираємо
        await remove(db, iid)
        _err(db, iid, str(e))
        return {"state": "error", "error": str(e)}
    return {"state": "downloading"}


async def start(db, iid: int, chosen: list[int], announce: bool = True, auto: bool | None = None) -> int:
    """Качати вибрані відео (і субтитри поруч), решту пропустити. → розмір у байтах.
    auto — докачувати нові серії самим (None: так, якщо серіал зі сторінки Толоки)."""
    it = db.q("SELECT * FROM kino_items WHERE id=?", (iid,))[0]
    if auto is None:
        auto = bool(it["src"]) and it["kind"] == "series"
    files = await qbit().files(it["hash"])
    by_idx = {f.get("index", i): f for i, f in enumerate(files)}
    vids = [by_idx[i] for i in chosen if i in by_idx and kino.is_video(by_idx[i]["name"])]
    if not vids:
        raise kino.KinoError("нічого не вибрано")
    keep = {f.get("index", i) for i, f in enumerate(files) if f in vids}
    dirs = {v["name"].rsplit("/", 1)[0] if "/" in v["name"] else "" for v in vids}
    for i, f in enumerate(files):
        if f["name"].lower().endswith(kino.SUB_EXT) and any(f["name"].startswith(d) for d in dirs):
            keep.add(f.get("index", i))
    new_keep = set(keep)
    t = await qbit().by_tag(f"k{iid}")
    if t and os.path.basename((t.get("save_path") or "").rstrip("/")) != f"k{iid}":
        # тека попереднього запису: серії, що вже лежать там, теж лишаємо — щоб роздавались
        # лише записи, що роздавались (їхні оригінали справді лежать у цій теці) — інакше qBittorrent
        # почав би перекачувати давно стерті серії
        have: set[str] = set()
        for r in db.q("SELECT files FROM kino_items WHERE hash=? AND id!=? AND seeding=1", (it["hash"], iid)):
            try:
                have |= {f["name"] for f in json.loads(r["files"] or "[]")}
            except (ValueError, KeyError, TypeError):
                continue
        keep |= {f.get("index", i) for i, f in enumerate(files) if f["name"] in have}
    skip = [f.get("index", i) for i, f in enumerate(files) if f.get("index", i) not in keep]
    size = sum(f["size"] for i, f in enumerate(files) if f.get("index", i) in new_keep)
    lim = _max_gb(it["added_by"])
    if size > lim * 2**30:
        raise kino.KinoError(f"вибрано {kino.gb(size)} — максимум {lim:g} ГБ за раз, вибери менше серій")
    db.x("UPDATE kino_items SET size=0 WHERE id=?", (iid,))
    await make_room(db, it["guild_id"], size)
    if db.meta(f"seedhold:{it['hash']}") != "1":     # роздача роздавача — роздає всі файли далі
        await qbit().set_prio(it["hash"], skip, 0)
    await qbit().resume(it["hash"])
    order = []
    for v in vids:
        s, e = kino.episode_of(v["name"])
        order.append({"name": v["name"], "season": s, "episode": e})
    order.sort(key=lambda v: (v["season"] or 0, v["episode"] or 0, v["name"]))
    # channel_id=-1 — «бот, опублікуй у кінозалі» (коли почали з сайту, а не з Discord)
    db.x("UPDATE kino_items SET state='downloading', size=?, files=?, pick=NULL, auto_new=?"
         + (", channel_id=-1" if announce else "") + " WHERE id=?",
         (size, json.dumps(order, ensure_ascii=False), 1 if auto and it["src"] else 0, iid))
    return size


# ─── Автороздача: качаємо популярне з Толоки і просто роздаємо (рейтинг акаунта) ────

SEED_TAG = "autoseed"
SEED_ON = os.getenv("AUTOSEED", "1") == "1"
SEED_MAX_GB = float(os.getenv("AUTOSEED_GB", "20"))         # одна роздача — не більше
SEED_TOTAL_GB = float(os.getenv("AUTOSEED_TOTAL_GB", "100")) # усі автороздачі разом — не більше
SEED_COUNT = int(os.getenv("AUTOSEED_COUNT", "6"))           # одночасно
SEED_KEEP_FREE_GB = 40                                       # кінозалу лишаємо щонайменше стільки
SEED_DAYS = 10                                               # звичайний строк
SEED_MAX_DAYS = int(os.getenv("AUTOSEED_MAX_DAYS", "0"))     # добре роздається — тримаємо до стільки (0 — поки віддає)
SEED_GOOD_GB_DAY = float(os.getenv("AUTOSEED_GOOD_GB", "2")) # «добре» = за останню добу віддали стільки ГБ
SEED_WARN_H = 12                                             # за скільки годин до прибирання бот питає, що робити
_seed_action_lock = asyncio.Lock()                           # кнопка продовження та автоматичне прибирання


def seed_deadline(db, h: str, added: int) -> int:
    """Коли роздачу приберуть за строком: звичайні SEED_DAYS від додавання або, якщо людина продовжила кнопкою, — пізніше."""
    try:
        keep = int(db.meta(f"seedkeep:{h}") or 0)
    except ValueError:
        keep = 0
    return max(int(added) + SEED_DAYS * DAY, keep)


def seed_keep(db, h: str, days: int) -> int:
    """Лишити роздачу ще на `days` днів від зараз (бот питає за 12 год до прибирання). → новий строк."""
    until = int(time.time()) + days * DAY
    db.set_meta(f"seedkeep:{h}", str(until))
    db.x("DELETE FROM meta WHERE key=?", (f"seednotice:{h}",))
    return until


def seed_due_reason(t: dict, rate: float, at: float) -> str:
    """Причина автоматичного прибирання на заданий час, без урахування продовження."""
    age = at - (t.get("added_on") or at)
    done = (t.get("progress") or 0) >= 1
    quiet = done and at - (t.get("completion_on") or at) > 2 * DAY and (t.get("num_incomplete") or 0) < 2
    stuck = not done and age > 2 * DAY
    expired = ((SEED_MAX_DAYS and age > SEED_MAX_DAYS * DAY)
               or (age > SEED_DAYS * DAY and rate < SEED_GOOD_GB_DAY))
    return "наближається кінець строку роздачі" if expired else "роздачу майже ніхто не качає" if quiet else "роздача довго не завантажується" if stuck else ""


def seed_notice_deadline(db, h: str, added: int) -> int:
    try:
        record = json.loads(db.meta(f"seednotice:{h}") or "{}")
        return int(record["until"]) if added > 0 and int(record["added"]) == added else 0
    except (TypeError, ValueError, KeyError, AttributeError):
        return 0


async def seed_pending(db) -> list[dict]:
    """Лише реально надіслані попередження для поточних автороздач.

    until — найраніший час можливого прибирання; наступна перевірка може бути пізніше
    або роздачу залишать, якщо причина зникне.
    """
    out = []
    for t in await qbit().all():
        if SEED_TAG not in (t.get("tags") or "").split(", "):
            continue
        h = t.get("hash")
        if not h:
            continue
        added = int(t.get("added_on") or 0)
        until = seed_notice_deadline(db, h, added)
        if not until:
            continue
        try:
            record = json.loads(db.meta(f"seednotice:{h}") or "{}")
            reason = record.get("reason") or seed_due_reason(t, SEED_GOOD_GB_DAY if seed_good(db, h) else 0, time.time())
        except (TypeError, ValueError, AttributeError):
            reason = ""
        tid = seed_tid(t)
        out.append({"hash": h, "title": (db.meta(f"autoseed:{tid}") if tid else None) or t.get("name") or "?",
                    "reason": reason or "завершення строку роздачі", "until": until,
                    "kept": bool(adopted_iid(db, h)), "manual_confirmation": True})
    return sorted(out, key=lambda entry: entry["until"])


async def seed_warnings(db) -> list[dict]:
    """Кандидати на автоматичне прибирання. Дванадцять годин рахуються лише після успішного повідомлення."""
    out = []
    now_ = time.time()
    for t in await qbit().all():
        if SEED_TAG not in (t.get("tags") or "").split(", "):
            continue
        h = t["hash"]
        added = int(t.get("added_on") or 0)
        if added <= 0 or seed_notice_deadline(db, h, added):
            continue
        future = now_ + SEED_WARN_H * 3600
        held_until = int(db.meta(f"seedkeep:{h}") or 0)
        rate = SEED_GOOD_GB_DAY if seed_good(db, h) else 0
        reason = seed_due_reason(t, rate, future)
        if held_until > future or not reason:
            continue
        tid = seed_tid(t)
        out.append({"hash": h, "added": added, "tid": tid,
                    "title": (db.meta(f"autoseed:{tid}") if tid else None) or t.get("name") or "?",
                    "reason": reason, "uploaded": t.get("uploaded") or 0, "kept": bool(adopted_iid(db, h))})
    return out


def seed_rate(db, t: dict) -> float:
    """Скільки ГБ роздача віддала за останню добу. Знімки «віддано» пишемо раз на прохід роздавача (кожні 3 год)."""
    key = f"seedup:{t['hash']}"
    try:
        pts = json.loads(db.meta(key) or "[]")
    except ValueError:
        pts = []
    now_, up = time.time(), t.get("uploaded") or 0
    pts = [p for p in pts if now_ - p[0] < 2 * DAY] + [[int(now_), up]]
    db.set_meta(key, json.dumps(pts[-20:]))
    old = next((p for p in pts if now_ - p[0] <= DAY + 3 * 3600), pts[0])
    hours = max(1.0, (now_ - old[0]) / 3600)
    return (up - old[1]) / 2**30 * (24 / hours) if hours >= 6 else 0.0


def rated(db, ts: list) -> list:
    """Що рахуємо в «Статистиці роздач»: роздачі самого сервера й усе, що додали в кінозал, — воно теж роздається."""
    ours = {r["hash"] for r in db.q("SELECT DISTINCT hash FROM kino_items WHERE hash IS NOT NULL")}
    return [t for t in ts if t.get("hash") in ours or SEED_TAG in (t.get("tags") or "").split(", ")]


def seed_row(t: dict, row: dict) -> dict:
    """Рядок журналу роздач із живого торента. auto — роздачу брав сам сервер; own — її додали в кінозал люди;
    page — є тег автороздачі, тож є й сторінка /kino/seed. up — віддано за весь час: коли роздачу додають знову,
    лічильник qBittorrent починається з нуля, тож попереднє тримаємо в carry. Додане людьми почали рахувати
    не одразу: up0 — скільки вже було віддано на той момент t0 (за які дні — невідомо, у «тиждень» це не йде)."""
    added = int(t.get("added_on") or row.get("added") or 0)
    carry = row.get("carry") or 0
    # «Додали знову» впізнаємо за новим added_on, а не за меншим лічильником: після збою qBittorrent може
    # трохи відкотити лічильник, і тоді все віддане порахувалось би двічі
    if added > (row.get("added") or added) + 60:
        carry = row.get("up") or 0
    up = carry + (t.get("uploaded") or 0)
    tagged = SEED_TAG in (t.get("tags") or "").split(", ")
    if row and not row.get("own"):
        row["auto"] = 1                                   # досі в журнал потрапляли лише роздачі самого сервера
    if tagged:
        row["auto"] = 1
    else:
        if not row.get("own"):
            row["up0"], row["t0"] = up, int(time.time())
        row["own"] = 1
    # tid лишаємо старий, коли теги вже зняті (роздачу забрали в кінозал): за ним знаходиться опис із TMDB
    row.update({"name": t.get("name") or row.get("name") or "?", "tid": seed_tid(t) or row.get("tid"),
                "size": t.get("size") or 0, "added": added, "carry": carry, "up": up, "page": int(tagged),
                "gone": 0})
    return row


def _seedlog_row(db, key: str) -> dict:
    try:
        return json.loads(db.meta(key) or "{}")
    except ValueError:
        return {}


def snap_uploads(db, ts: list, st: dict) -> None:
    """Для «Рейтингу роздач»: раз на прохід (3 год) — знімок за сьогодні (усього роздано/скачано qBittorrent і кожна
    роздача з `rated`) і журнал роздач, який лишається й після того, як роздачу прибрали. `ts` — усі торенти."""
    ups = {}
    for t in rated(db, ts):
        key = f"seedlog:{t['hash']}"
        row = seed_row(t, _seedlog_row(db, key))
        db.set_meta(key, json.dumps(row))
        ups[t["hash"]] = row["up"]
    day = time.strftime("%Y-%m-%d")
    snap = {"ul": st.get("alltime_ul") or 0, "dl": st.get("alltime_dl") or 0, "t": ups}
    db.set_meta(f"upday:{day}", json.dumps(snap))
    old = time.strftime("%Y-%m-%d", time.localtime(time.time() - 400 * DAY))
    db.x("DELETE FROM meta WHERE key LIKE 'upday:%' AND key < ?", (f"upday:{old}",))
    if not ts:                                            # порожня відповідь — нічого не позначаємо прибраним
        return
    alive = {t.get("hash") for t in ts}
    for r in db.q("SELECT key, value FROM meta WHERE key LIKE 'seedlog:%'"):
        if r["key"][8:] in alive:
            continue
        try:
            row = json.loads(r["value"])
        except ValueError:
            continue
        if row.get("own") and not row.get("gone"):        # прибрали з кінозалу (автороздачі позначає seedlog_gone)
            row["gone"] = int(time.time())
            db.set_meta(r["key"], json.dumps(row))


def seedlog_gone(db, t: dict) -> None:
    key = f"seedlog:{t['hash']}"
    row = seed_row(t, _seedlog_row(db, key))
    row["gone"] = int(time.time())
    db.set_meta(key, json.dumps(row))


def seed_good(db, h: str) -> bool:
    """Роздача зараз «добре дає» (за останніми знімками) — без нового знімка."""
    try:
        pts = json.loads(db.meta(f"seedup:{h}") or "[]")
    except ValueError:
        return False
    if len(pts) < 2 or pts[-1][0] - pts[0][0] < 6 * 3600:
        return False
    old = next((p for p in pts if pts[-1][0] - p[0] <= DAY + 3 * 3600), pts[0])
    hours = max(1.0, (pts[-1][0] - old[0]) / 3600)
    return (pts[-1][1] - old[1]) / 2**30 * (24 / hours) >= SEED_GOOD_GB_DAY


def _film_key(name: str) -> str:
    return re.sub(r"[^\w]+", " ", (guess_title(name)[0] or "").lower()).strip()


def seed_pick(rels: list, have_names: set[str], have_ids: set[str], room: float) -> list:
    """Кандидати: відео, 0,3–20 ГБ, є з кого качати, і лічерів помітно більше, ніж сідів.
    Один фільм — одна роздача (не беремо той самий фільм у 1080p і 4K разом)."""
    out = []
    films = {_film_key(n) for n in have_names if n}
    for r in rels:
        leech = max(0, (r.peers or 0) - (r.seeders or 0))
        tid = kino.toloka_id(r.details)
        if not (r.category or "")[:1] in ("2", "5"):          # 2xxx фільми, 5xxx серіали
            continue
        if not 0.3 * 2**30 <= r.size <= min(SEED_MAX_GB * 2**30, room):
            continue
        if r.seeders < 2 or leech < 4 or not tid or str(tid) in have_ids or r.title in have_names:
            continue
        if r.is3d:                                            # 3D глянути нема як; 4K — можна, з попередженням
            continue
        out.append((leech / (r.seeders + 1), leech, r))
    out.sort(key=lambda x: (-x[0], -x[1]))
    picked = []
    for _, _, r in out:
        k = _film_key(r.title)
        if k and k in films:
            continue
        films.add(k)
        picked.append(r)
    return picked


async def autoseed(db, gid: int) -> list[str]:
    """Раз на кілька годин: прибрати відроздане, додати нове. Повертає рядки для журналу."""
    if not SEED_ON or not kino.configured():
        return []
    q = qbit()
    log: list[str] = []
    now_ = time.time()
    ts = await q.all()
    mine = [t for t in ts if SEED_TAG in (t.get("tags") or "").split(", ")]
    try:
        st = (await q.call("GET", "/sync/maindata")).json().get("server_state", {})
    except (kino.KinoError, httpx.HTTPError, ValueError):
        st = {}
    snap_uploads(db, ts, st)
    keep = []
    for t in mine:
        rate = seed_rate(db, t)
        h = t["hash"]
        held = now_ < int(db.meta(f"seedkeep:{h}") or 0)
        reason = seed_due_reason(t, rate, now_)
        added = int(t.get("added_on") or 0)
        notice = seed_notice_deadline(db, h, added)
        if not held and not seed_due_reason(t, rate, now_ + SEED_WARN_H * 3600) and notice:
            db.x("DELETE FROM meta WHERE key=?", (f"seednotice:{h}",))
            notice = 0
        removed = False
        if not held and reason and notice and now_ >= notice:
            async with _seed_action_lock:
                # Людина могла продовжити строк, поки цикл очікував блокування.
                held = time.time() < int(db.meta(f"seedkeep:{h}") or 0)
                notice = seed_notice_deadline(db, h, added)
                current = next((x for x in await q.all() if x.get("hash") == h
                                and int(x.get("added_on") or 0) == added
                                and SEED_TAG in (x.get("tags") or "").split(", ")), None)
                current_reason = seed_due_reason(current, rate, time.time()) if current else ""
                if not held and notice and time.time() >= notice and current_reason:
                    # Файли видаляє лише _unseed і лише якщо hash не забрав кінозал (перевірка в базі, не в пам'яті).
                    kept = await _unseed(db, current)
                    db.x("DELETE FROM meta WHERE key=?", (f"seedup:{h}",))
                    log.append(f"🌱 прибрав {current.get('name', '?')[:60]} ({current_reason}, роздали {kino.gb(current.get('uploaded') or 0)})"
                               + (" — у кінозалі лишається" if kept else ""))
                    removed = True
        if not removed:
            keep.append(t)
    if len(keep) >= SEED_COUNT or db.meta("seed_hold") == "1":     # зупинено вручну — нових не беремо
        return log
    used = sum(t.get("size") or 0 for t in keep)
    free = await free_bytes(db, gid)
    room = min(SEED_TOTAL_GB * 2**30 - used, free - SEED_KEEP_FREE_GB * 2**30)
    if room < 0.3 * 2**30:
        return log
    have_names = {t.get("name") or "" for t in ts} | {r["release"] or "" for r in db.q(
        "SELECT release FROM kino_items WHERE state NOT IN ('removed','error')")}
    have_ids = {tag[2:] for t in mine for tag in (t.get("tags") or "").split(", ") if tag.startswith("tl")}
    async with httpx.AsyncClient() as c:
        rels = await kino.search("", c)
        for r in seed_pick(rels, have_names, have_ids, room)[:SEED_COUNT - len(keep)]:
            if r.size > room:
                continue
            tid = kino.toloka_id(r.details)
            try:
                data = (await c.get(r.link, timeout=60, follow_redirects=True)).content
                if not data.startswith(b"d"):
                    raise kino.KinoError("не torrent-файл")
                await q.add(torrent=data, tag=f"{SEED_TAG},tl{tid}", paused=False,
                            savepath=f"/srv/kino/downloads/seed-tl{tid}")
                db.set_meta(f"autoseed:{tid}", r.title)
                await seed_meta(db, str(tid), r.title)
            except (kino.KinoError, httpx.HTTPError) as e:
                log.append(f"🌱 не вдалося додати {r.title[:60]}: {e}")
                continue
            room -= r.size
            log.append(f"🌱 роздаю {r.title[:70]} — {kino.gb(r.size)}, сідів {r.seeders}, лічерів {r.peers - r.seeders}")
    return log


def adopted_iid(db, h: str) -> int | None:
    """Запис кінозалу, перенесений з цієї роздачі (живий)."""
    r = db.q("SELECT id FROM kino_items WHERE hash=? AND "
             "(state NOT IN ('removed','error') OR (state='error' AND stage='failed_processing' AND seeding=1)) "
             "ORDER BY id DESC LIMIT 1", (h,))
    return r[0]["id"] if r else None


ADOPT_FRESH = 600                                    # скільки секунд мітка «переношу» / «прибираю» вважається живою


def _marker_fresh(db, key: str) -> bool:
    try:
        return time.time() - int(db.meta(key) or 0) < ADOPT_FRESH
    except ValueError:
        return False


def being_readded(db, h: str | None) -> bool:
    """Цю роздачу саме передодають для докачування: те, що її зараз нема в qBittorrent, нічого не означає."""
    return bool(h and _marker_fresh(db, f"readd:{h}"))


def seed_claimed(db, h: str) -> bool:
    """Файли роздачі можуть знадобитися кінозалу: є живий запис (або збережена після помилки спроба з торентом)
    чи прямо зараз триває перенесення (seedadopting — свіжа мітка, її ставить adopt_seed до будь-якого очікування).
    Застарілий seedhold сюди не входить: після видалення фільму з кінозалу він нічого не тримає."""
    return bool(adopted_iid(db, h) or _marker_fresh(db, f"seedadopting:{h}")
                or db.q("SELECT 1 FROM kino_items WHERE hash=? AND state!='removed' "
                        "AND NOT (state='error' AND seeding=0) LIMIT 1", (h,)))


async def _unseed(db, t: dict) -> bool:
    """Зняти з роздавача. Якщо його забрали в кінозал — лише прибрати теги (файли потрібні кінозалу). → лишився в кінозалі?"""
    q = qbit()
    h = t["hash"]
    tid = seed_tid(t)
    # Двобічне рукостискання через базу (її бачать і бот, і сайт): спершу кажемо «прибираю», потім дивимось, чи не
    # переносять; adopt_seed робить навпаки — тож хтось із двох обов'язково побачить іншого.
    db.set_meta(f"seeddel:{h}", str(int(time.time())))
    try:
        kept = seed_claimed(db, h)
        if kept:
            await q.call("POST", "/torrents/removeTags", data={"hashes": h, "tags": SEED_TAG + (f",tl{tid}" if tid else "")})
        else:
            await q.delete(h, files=True)
    finally:
        db.x("DELETE FROM meta WHERE key=?", (f"seeddel:{h}",))
    seedlog_gone(db, t)
    db.x("DELETE FROM meta WHERE key=?", (f"seedhold:{h}",))
    for k in ("seedkeep", "seedwarn", "seednotice"):
        db.x("DELETE FROM meta WHERE key=?", (f"{k}:{h}",))
    # Постер роздачі можуть використовувати й інші записи кінозалу.
    poster_used = tid and db.q("SELECT 1 FROM kino_items WHERE poster=? AND state!='removed' LIMIT 1",
                               (f"/kino/seed/poster/{tid}",))
    if tid and not poster_used:
        for ext in (".img", ".type"):
            try:
                os.remove(os.path.join(SEED_POSTERS, f"{tid}{ext}"))
            except OSError:
                pass
    return kept


async def drop_seed(db, h: str) -> bool:
    """Прибрати з роздачі вручну (кнопка на сторінці роздачі). Кінозал не чіпає."""
    async with _seed_action_lock:
        t = next((x for x in await qbit().all() if x.get("hash") == h and SEED_TAG in (x.get("tags") or "").split(", ")), None)
        if not t:
            raise kino.KinoError("цієї роздачі вже немає")
        return await _unseed(db, t)


def allow_4k(db, iid: int) -> bool:
    """4K у кінозалі дозволено з попередженням: так позначаємо записи, де є 4K (роздача, файли чи автороздача)."""
    return db.meta(f"allow4k:{iid}") == "1"


def is_4k(name: str) -> bool:
    return kino.parse_release(name or "")["too_big_res"]


def seed_tid(t: dict) -> str | None:
    return next((x[2:] for x in (t.get("tags") or "").split(", ") if x.startswith("tl") and x[2:].isdigit()), None)


SEED_POSTERS = os.path.join(os.path.dirname(os.path.abspath(
    os.getenv("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "voice.db"))), "seedposters")
POSTER_HOSTS = ("toloka.to", "img.hurtom.com", "hurtom.com", "thumb.hurtom.com")
SEED_META_RETRY = 6 * 3600   # скільки чекати, перш ніж знову питати воркер/Толоку про метадані без постера


def poster_src(url) -> str:
    """Постер, який справді можна показати: TMDB — як є; наш /kino/seed/poster/<tid> — лише поки файл є
    (_unseed прибирає його разом із роздачею). Інакше "" — сторінка покаже заглушку, а не 404."""
    if not isinstance(url, str):
        return ""
    if url.startswith("https://image.tmdb.org/"):
        return url
    m = re.fullmatch(r"/kino/seed/poster/(\d{1,9})", url)
    if m and all(os.path.isfile(os.path.join(SEED_POSTERS, f"{m[1]}{ext}")) for ext in (".img", ".type")):
        return url
    return ""


def _seed_meta_stale(d: dict) -> bool:
    """Кеш seed_meta треба оновити: настав час повтору або постер Толоки зник з диска."""
    try:
        if d.get("retry_at") and time.time() >= float(d["retry_at"]):
            return True
    except (TypeError, ValueError):
        return True
    p = (d.get("toloka") or {}).get("poster")
    return bool(p) and not poster_src(p)


async def _save_poster(c: httpx.AsyncClient, url: str | None, tid: str) -> str | None:
    """Постер зі сторінки Толоки — до себе (сайт пускає картинки лише з TMDB і власні)."""
    if not url or (urlsplit(url).hostname or "") not in POSTER_HOSTS or urlsplit(url).scheme != "https":
        return None
    try:
        r = await c.get(url, timeout=20, follow_redirects=False)
        if r.status_code != 200 or not r.headers.get("content-type", "").startswith("image/") or len(r.content) > 6_000_000:
            return None
        os.makedirs(SEED_POSTERS, exist_ok=True)
        with open(os.path.join(SEED_POSTERS, f"{tid}.img"), "wb") as f:
            f.write(r.content)
        with open(os.path.join(SEED_POSTERS, f"{tid}.type"), "w") as f:
            f.write(r.headers["content-type"].split(";")[0])
        return f"/kino/seed/poster/{tid}"
    except (httpx.HTTPError, OSError):
        return None


async def seed_meta(db, tid: str | None, title: str) -> dict:
    """Що це за фільм. По черзі: TMDB за кодом IMDb зі сторінки Толоки (точно) → TMDB за назвою →
    постер, сюжет і трейлер прямо зі сторінки Толоки. Плюс озвучки. Кеш назавжди."""
    if not tid:
        return {}
    key = f"autoseed_tmdb3:{tid}"
    old: dict = {}
    raw = db.meta(key)
    if raw:
        try:
            old = json.loads(raw)
        except ValueError:
            old = {}
        if not isinstance(old, dict):
            old = {}
        if old and not _seed_meta_stale(old):
            return old
    voices: list = []
    card: dict = {}
    tm = None
    worker_ok = False
    async with httpx.AsyncClient() as c:
        try:
            info = await kino.worker("POST", "/toloka_info", c, json={"t": int(tid)})
            voices, card = info.get("voices") or [], info.get("card") or {}
            worker_ok = True
        except (kino.KinoError, httpx.HTTPError, ValueError):
            pass
        try:
            if card.get("imdb"):
                tm = await kino.tmdb_by_imdb(card["imdb"], c)
        except httpx.HTTPError:
            tm = None
        if not tm:
            tm = await find_tmdb(title, c)
        if not tm:
            tm = old.get("tmdb")                      # не затирати вже знайдене, якщо TMDB зараз мовчить
        if worker_ok:
            toloka = {"title": card.get("title") or "", "overview": card.get("plot") or "",
                      "trailer": card.get("youtube"), "imdb": card.get("imdb"), "poster": None,
                      **{k: card.get(k) or "" for k in ("genre", "country", "director", "cast", "runtime")}}
        elif old.get("toloka"):
            toloka = {**old["toloka"], "poster": None}
            voices = old.get("voices") or []
        else:
            toloka = {"title": "", "overview": "", "trailer": None, "imdb": None, "poster": None,
                      **{k: "" for k in ("genre", "country", "director", "cast", "runtime")}}
        tm_poster = bool(tm and tm.get("poster"))
        if worker_ok and not tm_poster:
            toloka["poster"] = await _save_poster(c, card.get("poster"), tid)
    d = {"tmdb": tm, "voices": voices, "toloka": toloka}
    # Воркер не відповів, або постер Толоки був, та не зберігся (а TMDB-постера нема) — спробуємо пізніше.
    lost = (not worker_ok) or (bool(card.get("poster")) and not toloka.get("poster"))
    if not tm_poster and lost:
        d["retry_at"] = time.time() + SEED_META_RETRY
    db.set_meta(key, json.dumps(d, ensure_ascii=False))
    return d


async def find_by_page(db, src: str | None, release: str) -> dict | None:
    """TMDB за сторінкою Толоки (код IMDb) — коли пошук за назвою нічого не дав: у Толоки своя назва, а рік — цього сезону.
    Назву й рік лишаємо з роздачі: інакше новий сезон не стане в одну картку зі старими (вони групуються за назвою)."""
    tid = kino.toloka_id(src)
    if not tid:
        return None
    try:
        tm = (await asyncio.wait_for(seed_meta(db, str(tid), release), 20)).get("tmdb")
    except Exception as e:  # noqa: BLE001 — без картки TMDB запис усе одно додаємо
        log.warning("kino: TMDB за сторінкою t%s: %s", tid, e or type(e).__name__)
        return None
    if not tm or not tm.get("id") or (tm.get("kind") != "series" and kino.parse_release(release)["series"]):
        return None
    title, year = guess_title(release)
    return {**tm, "title": title, "year": year}


def seed_film(meta: dict | None, tid: str | None, release: str) -> dict:
    """Картка фільму для попередження про прибирання роздачі: {title, year, url, poster}.
    url — сторінка TMDB, інакше Толоки; постер — лише з TMDB (постер Толоки за паролем, Діскорд його не покаже)."""
    meta = meta or {}
    tm = meta.get("tmdb") or {}
    tol = meta.get("toloka") or {}
    title = tm.get("title") or tol.get("title") or ""
    year = tm.get("year")
    if not title:
        title, g_year = guess_title(release or "")
        year = year or g_year
    url = ""
    if isinstance(tm.get("id"), int) and tm["id"] > 0 and tm.get("kind") in ("movie", "series"):
        url = f"https://www.themoviedb.org/{'movie' if tm['kind'] == 'movie' else 'tv'}/{tm['id']}"
    elif tid and str(tid).isdigit():
        url = f"https://toloka.to/t{tid}"
    poster = tm.get("poster") if str(tm.get("poster") or "").startswith("https://image.tmdb.org/") else ""
    return {"title": title or "", "year": year, "url": url, "poster": poster}


async def seed_list(db) -> list[dict]:
    """Автороздачі для полиці «Роздаємо — можна глянути»."""
    out = []
    for t in await qbit().all():
        if SEED_TAG not in (t.get("tags") or "").split(", "):
            continue
        tid = seed_tid(t)
        name = (tid and db.meta(f"autoseed:{tid}")) or t.get("name") or "?"
        out.append({"hash": t["hash"], "name": name,
                    "size": t.get("size") or 0, "progress": t.get("progress") or 0, "tid": tid,
                    "seeds": t.get("num_complete") or 0, "leech": t.get("num_incomplete") or 0,
                    "uploaded": t.get("uploaded") or 0, "added": t.get("added_on") or 0,
                    "upspeed": t.get("upspeed") or 0, "meta": await seed_meta(db, tid, name),
                    "iid": adopted_iid(db, t["hash"]), "save_path": t.get("save_path") or ""})
    out.sort(key=lambda x: -x["added"])
    return out


async def adopt_seed(db, gid: int, uid: int, h: str) -> int:
    """Автороздачу — в кінозал: той самий торент (вже скачаний) отримує тег запису, далі звичайний шлях
    (finish → вибір серій / качати → воркер готує до перегляду). Нічого заново не качаємо."""
    q = qbit()
    t = next((x for x in await q.all() if x.get("hash") == h and SEED_TAG in (x.get("tags") or "").split(", ")), None)
    if not t:
        raise kino.KinoError("цієї роздачі вже немає — бот міг її прибрати")
    if adopted_iid(db, h):
        raise kino.KinoError("це вже перенесено в кінозал")
    if _marker_fresh(db, f"seedadopting:{h}"):
        raise kino.KinoError("цю роздачу вже переносять у кінозал")
    # Мітка — у базу одразу, до будь-якого await: ручне «Прибрати зараз» і автоприбирання (інший процес)
    # читають її перед видаленням файлів.
    db.set_meta(f"seedadopting:{h}", str(int(time.time())))
    try:
        if _marker_fresh(db, f"seeddel:{h}"):
            raise kino.KinoError("цю роздачу саме прибирають")
        return await _adopt_seed(db, gid, uid, h, t, q)
    finally:
        db.x("DELETE FROM meta WHERE key=?", (f"seedadopting:{h}",))


async def _adopt_seed(db, gid: int, uid: int, h: str, t: dict, q) -> int:
    tid = seed_tid(t)
    release = (tid and db.meta(f"autoseed:{tid}")) or t.get("name") or "роздача"
    p = kino.parse_release(release)
    size = t.get("size") or 0
    lim = _max_gb(uid)
    if not p["series"] and size > lim * 2**30:
        raise kino.KinoError(f"роздача {kino.gb(size)} — забагато (максимум {lim:g} ГБ)")
    # роздавач уже знайшов, що це (TMDB за кодом IMDb зі сторінки Толоки — точніше, ніж пошук за назвою релізу)
    sm = await seed_meta(db, tid, release) if tid else {}
    tmdb = sm.get("tmdb")
    if not tmdb:
        async with httpx.AsyncClient() as c:
            tmdb = await find_tmdb(release, c)
    tl = sm.get("toloka") or {}
    if not tmdb and (tl.get("poster") or tl.get("overview")):
        tmdb = {"title": tl.get("title") or None, "poster": tl.get("poster"), "overview": tl.get("overview")}
    title, year = guess_title(release)
    if tmdb and tmdb.get("title"):
        title, year = tmdb["title"], tmdb.get("year") or year
    kind = "series" if (tmdb or {}).get("kind") == "series" or p["series"] else "movie"
    iid = db.x("INSERT INTO kino_items(guild_id, title, year, kind, tmdb_id, poster, overview, release, size, added_by,"
               " ts, state, hash, src) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (gid, title, year, kind, (tmdb or {}).get("id"), (tmdb or {}).get("poster"), (tmdb or {}).get("overview"),
                release, 0 if p["series"] else size, uid, now(), "meta", h,
                f"https://toloka.to/t{tid}" if tid else None))
    if p["too_big_res"]:
        db.set_meta(f"allow4k:{iid}", "1")
    # роздача лишається роздачею (своя сторінка, свій строк) — торент просто має ще й тег запису
    db.set_meta(f"seedhold:{h}", "1")
    await q.call("POST", "/torrents/addTags", data={"hashes": h, "tags": f"k{iid}"})
    if not any(x.get("hash") == h for x in await q.all()):
        _err(db, iid, "роздачу прибрали, поки її переносили в кінозал")
        raise kino.KinoError("роздачу прибрали, поки її переносили в кінозал")
    return iid
