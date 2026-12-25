"""Кіно: пошук роздач (Jackett → Толока), керування qBittorrent, кіно-воркер і TMDB.

Без Discord — лише клієнти й розбір назв роздач. Команди бота — у bot.py (розділ «Кіно»).
Налаштування з .env: QBIT_URL/QBIT_USER/QBIT_PASS, JACKETT_URL/JACKETT_KEY, KINO_WORKER_URL/KINO_WORKER_TOKEN,
TMDB_TOKEN (необов'язково: постери, опис, пошук з опечатками).
"""
from __future__ import annotations

import asyncio
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

import httpx

QBIT_URL = os.getenv("QBIT_URL", "").rstrip("/")
QBIT_USER = os.getenv("QBIT_USER", "")
QBIT_PASS = os.getenv("QBIT_PASS", "")
JACKETT_URL = os.getenv("JACKETT_URL", "").rstrip("/")
JACKETT_KEY = os.getenv("JACKETT_KEY", "")
WORKER_URL = os.getenv("KINO_WORKER_URL", "").rstrip("/")
WORKER_TOKEN = os.getenv("KINO_WORKER_TOKEN", "")
TMDB_TOKEN = os.getenv("TMDB_TOKEN", "").strip()
INDEXER = os.getenv("JACKETT_INDEXER", "toloka")
LIMIT_GB = float(os.getenv("KINO_LIMIT_GB", "400"))

VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".webm", ".wmv", ".mpg", ".mpeg")
SUB_EXT = (".srt", ".ass", ".ssa", ".vtt")


def configured() -> bool:
    return bool(QBIT_URL and JACKETT_URL and JACKETT_KEY and WORKER_URL and WORKER_TOKEN)


class KinoError(Exception):
    pass


class NoSpace(KinoError):
    """Не вистачає місця під нове. Самі нічого не видаляємо — людина вибирає на /kino/space."""
    def __init__(self, short: int):
        self.short = short
        url = os.getenv("WEB_URL", "").rstrip("/") + "/kino/space"
        super().__init__(f"💾 не вистачає місця — треба звільнити ще ~{gb(short)}. Вибери, що видалити: {url}")


# ─── Розбір назви роздачі ───────────────────────────────────────────────────

RE_4K = re.compile(r"(?<![\d])(2160p|4k|uhd)(?![a-z0-9])", re.I)      # 4K беремо лише з попередженням: важко і тягнути, і зберігати, і грати
RE_2K = re.compile(r"(?<![\d])(1440p|2k)(?![a-z0-9])", re.I)          # 2K можна, але краще в H.265 (удвічі легше)
RE_RES = re.compile(r"(?<!\d)(2160|1440|1080|720|576|480)[pi](?![a-z0-9])", re.I)
RE_HEVC = re.compile(r"\b(h\.?265|hevc|x265)\b", re.I)
RE_AVC = re.compile(r"\b(h\.?264|avc|x264)\b", re.I)
RE_HDR = re.compile(r"\b(hdr10\+?|hdr|dv|dolby ?vision)\b", re.I)
RE_UKR = re.compile(r"(\d)?x?\s*ukr", re.I)
RE_HARDSUB = re.compile(r"(?<![a-z0-9])(?:hc|hardsubs?|hard[\s._-]?coded|hardcoded)(?![a-z0-9])", re.I)   # вшиті субтитри
RE_YEAR = re.compile(r"\((\d{4})(?:[-–]\d{4})?\)")
RE_SEASON = re.compile(r"\(\s*S\s*(\d+)(?:\s*[-–]\s*(\d+))?|\bS(\d{1,2})(?:E\d+)?\b|(\d+)\s*сезон|сезон\w*\s*(\d+)"
                       r"|\bseasons?\s*\d+|\bсері[їя]\s*\d+\s*[-–]", re.I)
RE_EPISODE = re.compile(r"S(\d{1,2})[ ._-]?E(\d{1,3})|(\d{1,2})x(\d{2,3})|[Сс]ерія[ ._-]?(\d{1,3})|\bE(?:p)?(\d{1,3})\b", re.I)


@dataclass
class Release:
    title: str
    link: str               # .torrent через Jackett (або magnet)
    size: int
    seeders: int
    peers: int
    details: str = ""
    category: str = ""
    res: int = 0
    hevc: bool = False
    avc: bool = False
    hdr: bool = False
    ukr: int = 0             # скільки українських доріжок (0 — не вказано)
    year: int | None = None
    series: bool = False
    too_big_res: bool = False
    is2k: bool = False
    is3d: bool = False
    score: float = 0.0
    tags: list[str] = field(default_factory=list)
    voices: list[str] = field(default_factory=list)   # озвучки з опису на Толоці, по порядку доріжок


RE_UKR_SUB = re.compile(r"ukr[\s._-]*subs?\w*", re.I)                         # «UKRsub», «Ukr sub»
RE_SUB_LANGS = re.compile(r"\bsubs?\b[\s._:=-]*(?:[a-z]{3}\s*[/,+&]\s*)*[a-z]{3}\b", re.I)   # «sub Ukr/Eng»


def strip_subs(t: str) -> str:
    """Назва релізу без згадок про СУБТИТРИ: «UKRsub» і «sub Ukr/Eng» — це не українська озвучка."""
    return RE_SUB_LANGS.sub(" ", RE_UKR_SUB.sub(" ", t))


def parse_release(title: str) -> dict:
    t = title
    m = RE_RES.search(t)
    res = int(m.group(1)) if m else 0
    ukr = 0
    for m2 in RE_UKR.finditer(strip_subs(t)):
        ukr = max(ukr, int(m2.group(1) or 1))
    y = RE_YEAR.search(t)
    return {
        "res": res,
        "too_big_res": bool(RE_4K.search(t)) or res > 1440,
        "is2k": bool(RE_2K.search(t)) or res == 1440,
        "hevc": bool(RE_HEVC.search(t)),
        "avc": bool(RE_AVC.search(t)) or (not RE_HEVC.search(t) and "remux" not in t.lower()),
        "hdr": bool(RE_HDR.search(t)),
        "ukr": ukr,
        "year": int(y.group(1)) if y else None,
        "series": bool(RE_SEASON.search(t)),
        "is3d": bool(re.search(r"(^|[\s/\[(])3D\b|side ?by ?side|\bh?sbs\b|over ?under", t, re.I)),
    }


def score(r: Release, want_year: int | None = None) -> float:
    """Чим більше — тим краща роздача для нас (браузер, диск, швидкість)."""
    s = 0.0
    s += {1080: 30, 720: 18, 576: 5, 480: 2}.get(r.res, 10)
    if r.too_big_res:
        s -= 25                               # 4K не ховаємо, але в списку він після 1080p / 2K
    if r.is2k:                                # 2K: у H.265 — гарно; у H.264 — удвічі важче, гальмуватиме на кількох
        s += 22 if r.hevc else -10
    # H.265 більше не штрафуємо: його грають програма кінозалу і Chrome/Edge на ПК з відеокартою ≥ GTX 950 / Intel 7-го пок.
    s += 15 if r.ukr else -20                 # без української — у кінець
    s += min(r.seeders, 50) * 0.6
    gb = r.size / 2**30
    if "remux" in r.title.lower():
        s -= 12                               # ремукси великі, а різниці на екрані майже немає
    if gb > 12:
        s -= 6
    if gb > 30:
        s -= 25
    elif gb > 18:
        s -= 10
    if want_year and r.year and abs(r.year - want_year) > 1:
        s -= 30
    if r.hdr:
        s -= 15
    if re.search(r"xvid|divx|\bavi\b|dvdrip|webdlrip|\bsatrip|\btvrip", r.title, re.I):
        s -= 20                               # старі кодеки (XviD): браузер не грає, сайт мусить перестискати
    if r.seeders == 0:
        s -= 50
    return s


def warn_2k(release: str) -> str:
    """Попередження для 2K не в H.265 (або порожньо)."""
    p = parse_release(release or "")
    if p["too_big_res"]:
        return ("⚠️ Це 4K: тягнеться довго, займає багато місця і в браузері чи на слабкому телевізорі може гальмувати "
                "або не піти зовсім. Найкраще дивитись у VLC на компі або на 4K-телевізорі.")
    if p["is2k"] and not p["hevc"]:
        return ("⚠️ Це 2K не в H.265 — потік удвічі важчий, на 3–4 глядачів може гальмувати. "
                "Наступного разу шукай 2K з позначкою H.265 / HEVC / x265.")
    return ""


def tags_for(r: Release) -> list[str]:
    out = ["4K" if r.too_big_res else "2K" if r.is2k else f"{r.res}p" if r.res else "?p"]
    out.append("H.265" if r.hevc else "H.264")
    if r.too_big_res:
        out.append("⚠️ може гальмувати")
    elif r.is2k and not r.hevc:
        out.append("⚠️ 2K краще в H.265")
    if r.ukr:
        out.append(f"{r.ukr}×UA" if r.ukr > 1 else "UA")
    if r.hdr:
        out.append("HDR")
    if not r.ukr and not r.voices:           # у назві укр. нема, а в описі (Толока) озвучок теж не знайдено
        out.append("⚠️ в назві нема укр. озвучки")
    if RE_HARDSUB.search(r.title or ""):
        out.append("⚠️ вшиті субтитри")
    return out


# ─── Jackett (Torznab) ──────────────────────────────────────────────────────

NS = {"torznab": "http://torznab.com/schemas/2015/feed"}


async def search(query: str, client: httpx.AsyncClient, want_year: int | None = None) -> list[Release]:
    if not (JACKETT_URL and JACKETT_KEY):
        raise KinoError("Jackett не налаштований")
    r = await client.get(f"{JACKETT_URL}/api/v2.0/indexers/{INDEXER}/results/torznab/api",
                         params={"apikey": JACKETT_KEY, "t": "search", "q": query}, timeout=60)
    if r.status_code != 200:
        raise KinoError(f"Jackett відповів {r.status_code}")
    root = ET.fromstring(r.text)
    err = root.find(".//error")
    if err is not None:
        raise KinoError("Толока: " + (err.get("description") or "помилка"))
    out = []
    for it in root.findall(".//item"):
        a = {x.get("name"): x.get("value") for x in it.findall("torznab:attr", NS)}
        title = it.findtext("title") or ""
        rel = Release(title=title, link=it.findtext("link") or a.get("magneturl") or "",
                      size=int(it.findtext("size") or 0), seeders=int(a.get("seeders") or 0),
                      peers=int(a.get("peers") or 0), details=it.findtext("comments") or it.findtext("guid") or "",
                      category=it.findtext("category") or "", **parse_release(title))
        if not rel.link:
            continue
        rel.score = score(rel, want_year)
        rel.tags = tags_for(rel)
        out.append(rel)
    return out


# ─── qBittorrent ────────────────────────────────────────────────────────────

class Qbit:
    """Мінімальний клієнт WebUI API (v2). Сесія (cookie) живе в httpx-клієнті."""

    def __init__(self):
        self.c = httpx.AsyncClient(base_url=QBIT_URL, timeout=30, headers={"Referer": QBIT_URL})
        self.ok = False

    async def login(self) -> None:
        r = await self.c.post("/api/v2/auth/login", data={"username": QBIT_USER, "password": QBIT_PASS})
        if r.text.strip() != "Ok.":
            raise KinoError("qBittorrent не пустив (логін)")
        self.ok = True

    async def call(self, method: str, path: str, **kw) -> httpx.Response:
        if not self.ok:
            await self.login()
        r = await self.c.request(method, "/api/v2" + path, **kw)
        if r.status_code == 403:
            await self.login()
            r = await self.c.request(method, "/api/v2" + path, **kw)
        if r.status_code >= 400:
            raise KinoError(f"qBittorrent {path}: {r.status_code} {r.text[:200]}")
        return r

    async def add(self, *, torrent: bytes | None = None, url: str | None = None, tag: str, paused: bool = True,
                  savepath: str | None = None) -> None:
        """savepath — тека з уже скачаними файлами цієї ж роздачі (докачування серій): їх qBittorrent перевірить і роздаватиме."""
        data = {"tags": tag, "paused": "true" if paused else "false", "stopped": "true" if paused else "false",
                "savepath": savepath or "/srv/kino/downloads/" + tag, "sequentialDownload": "false",
                "contentLayout": "Original"}
        files = None
        if torrent:
            files = {"torrents": ("t.torrent", torrent, "application/x-bittorrent")}
        else:
            # magnet на паузі не тягне список файлів — запускаємо зі зупинкою одразу після метаданих
            data["urls"] = url
            data.update(paused="false", stopped="false", stopCondition="MetadataReceived")
        await self.call("POST", "/torrents/add", data=data, files=files)

    async def by_tag(self, tag: str) -> dict | None:
        r = await self.call("GET", "/torrents/info", params={"tag": tag})
        lst = r.json()
        return lst[0] if lst else None

    async def all(self) -> list[dict]:
        return (await self.call("GET", "/torrents/info")).json()

    async def files(self, h: str) -> list[dict]:
        return (await self.call("GET", "/torrents/files", params={"hash": h})).json()

    async def set_prio(self, h: str, ids: list[int], prio: int) -> None:
        if ids:
            await self.call("POST", "/torrents/filePrio", data={"hash": h, "id": "|".join(map(str, ids)), "priority": prio})

    async def resume(self, h: str) -> None:
        try:
            await self.call("POST", "/torrents/resume", data={"hashes": h})
        except KinoError:
            await self.call("POST", "/torrents/start", data={"hashes": h})   # qBittorrent 5

    async def pause_many(self, hashes: list[str]) -> None:
        if hashes:
            h = "|".join(hashes)
            try:
                await self.call("POST", "/torrents/pause", data={"hashes": h})
            except KinoError:
                await self.call("POST", "/torrents/stop", data={"hashes": h})     # qBittorrent 5

    async def resume_many(self, hashes: list[str]) -> None:
        if hashes:
            h = "|".join(hashes)
            try:
                await self.call("POST", "/torrents/resume", data={"hashes": h})
            except KinoError:
                await self.call("POST", "/torrents/start", data={"hashes": h})

    async def delete(self, h: str, files: bool = True) -> None:
        await self.call("POST", "/torrents/delete", data={"hashes": h, "deleteFiles": "true" if files else "false"})

    async def metadata_ready(self, h: str) -> bool:
        return bool(await self.files(h))


# ─── Кіно-воркер (CT 102) ───────────────────────────────────────────────────

async def worker(method: str, path: str, client: httpx.AsyncClient, **kw) -> dict:
    r = await client.request(method, WORKER_URL + path, headers={"Authorization": f"Bearer {WORKER_TOKEN}"},
                             timeout=60, **kw)
    d = r.json()
    if r.status_code >= 400:
        raise KinoError(d.get("error") or f"воркер {r.status_code}")
    return d


RE_TOLOKA_T = re.compile(r"toloka\.to/(?:t(\d+)|viewtopic\.php\?(?:\S*?&)?t=(\d+))", re.I)


def toloka_id(url: str | None) -> int | None:
    m = RE_TOLOKA_T.search(url or "")
    return int(m.group(1) or m.group(2)) if m else None


def voices_text(voices: list[str] | None) -> str:
    """«Цікава Ідея, Новий» — лише озвучки (оригінал не пишемо)."""
    return ", ".join(v for v in (voices or []) if v)


async def fetch_voices(rels: list[Release], client: httpx.AsyncClient, n: int = 12) -> None:
    """Озвучки для перших n роздач (сторінки Толоки, паралельно по 4). Не вийшло — просто без них."""
    sem = asyncio.Semaphore(4)

    async def one(r: Release) -> None:
        t = toloka_id(r.details)
        if not t:
            return
        async with sem:
            try:
                d = await worker("POST", "/toloka_info", client, json={"t": t})
                r.voices = [str(v) for v in d.get("voices") or []]
            except (KinoError, httpx.HTTPError, ValueError):
                pass

    await asyncio.gather(*(one(r) for r in rels[:n]))


# ─── Файли торента: фільм / серіал ──────────────────────────────────────────

def is_video(name: str) -> bool:
    n = name.lower()
    return n.endswith(VIDEO_EXT) and "sample" not in os.path.basename(n)


def episode_of(path: str) -> tuple[int | None, int | None]:
    """(сезон, серія) з шляху файлу; сезон може прийти з назви теки."""
    base = os.path.basename(path)
    m = RE_EPISODE.search(base)
    season = ep = None
    if m:
        g = m.groups()
        if g[0]:
            season, ep = int(g[0]), int(g[1])
        elif g[2]:
            season, ep = int(g[2]), int(g[3])
        else:
            ep = int(g[4] or g[5])
    if season is None:
        for part in reversed(path.replace("\\", "/").split("/")[:-1]):
            m2 = re.search(r"(?:S|Season|Сезон)[ ._-]*(\d{1,2})|(\d{1,2})[ ._-]*(?:сезон|season)", part, re.I)
            if m2:
                season = int(m2.group(1) or m2.group(2))
                break
    if ep is None:
        m3 = re.search(r"(?<!\d)(\d{1,3})(?!\d)", os.path.splitext(base)[0][-8:])
        if m3:
            ep = int(m3.group(1))
    return season, ep


def layout(files: list[dict]) -> dict:
    """Що в торенті: {"videos": [...], "seasons": {N: [file,...]}, "series": bool}.
    file — {"index", "name", "size", "season", "episode"} (index — номер у qBittorrent)."""
    vids = []
    for i, f in enumerate(files):
        if is_video(f["name"]):
            s, e = episode_of(f["name"])
            vids.append({"index": f.get("index", i), "name": f["name"], "size": f["size"], "season": s, "episode": e})
    series = len(vids) > 2
    seasons: dict[int, list[dict]] = {}
    if series:
        for v in vids:
            seasons.setdefault(v["season"] or 1, []).append(v)
        for lst in seasons.values():
            lst.sort(key=lambda v: (v["episode"] is None, v["episode"] or 0, v["name"]))
    return {"videos": sorted(vids, key=lambda v: v["name"]), "seasons": dict(sorted(seasons.items())), "series": series}


def parse_ranges(text: str, maximum: int) -> list[int]:
    """«1-5, 8, 10» → [1,2,3,4,5,8,10] (у межах 1..maximum)."""
    out: set[int] = set()
    for part in re.split(r"[,\s;]+", text.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part)
        if m:
            a, b = sorted((int(m.group(1)), int(m.group(2))))
            out.update(range(max(a, 1), min(b, maximum) + 1))
        elif part.isdigit() and 1 <= int(part) <= maximum:
            out.add(int(part))
    return sorted(out)


# ─── TMDB і пошук з опечатками ──────────────────────────────────────────────

EN = "qwertyuiop[]asdfghjkl;'zxcvbnm,.`"
UA = "йцукенгшщзхїфівапролджєячсмитьбюʼ"
TO_UA = str.maketrans(EN + EN.upper(), UA + UA.upper())
TO_EN = str.maketrans(UA + UA.upper(), EN + EN.upper())
TRANSLIT = [("shch", "щ"), ("zh", "ж"), ("kh", "х"), ("ts", "ц"), ("ch", "ч"), ("sh", "ш"), ("yu", "ю"), ("ya", "я"),
            ("ye", "є"), ("yi", "ї"), ("a", "а"), ("b", "б"), ("v", "в"), ("h", "г"), ("g", "г"), ("d", "д"),
            ("e", "е"), ("z", "з"), ("y", "и"), ("i", "і"), ("j", "й"), ("k", "к"), ("l", "л"), ("m", "м"),
            ("n", "н"), ("o", "о"), ("p", "п"), ("r", "р"), ("s", "с"), ("t", "т"), ("u", "у"), ("f", "ф"),
            ("c", "к"), ("w", "в"), ("x", "кс"), ("q", "к")]


def variants(q: str) -> list[str]:
    """Варіанти запиту: як є, з іншою розкладкою, транслітерація латиниці в кирилицю."""
    out = [q.strip()]
    lat = sum(ch.isascii() and ch.isalpha() for ch in q)
    cyr = sum("а" <= ch.lower() <= "я" or ch.lower() in "єіїґ" for ch in q)
    if lat > cyr:
        out.append(q.translate(TO_UA))
        t = q.lower()
        for a, b in TRANSLIT:
            t = t.replace(a, b)
        out.append(t)
    elif cyr:
        out.append(q.translate(TO_EN))
    seen, res = set(), []
    for v in out:
        if v and v.lower() not in seen:
            seen.add(v.lower())
            res.append(v)
    return res


TMDB_IMG = "https://image.tmdb.org/t/p/w342"


async def tmdb_search(q: str, client: httpx.AsyncClient) -> list[dict]:
    """[{id, kind, title, original, year, poster, overview}] — фільми й серіали, найпопулярніші спершу."""
    if not TMDB_TOKEN:
        return []
    found: dict[tuple, dict] = {}
    for v in variants(q):
        r = await client.get("https://api.themoviedb.org/3/search/multi",
                             params={"query": v, "language": "uk-UA", "include_adult": "false"},
                             headers={"Authorization": f"Bearer {TMDB_TOKEN}"}, timeout=15)
        if r.status_code != 200:
            continue
        for x in r.json().get("results", []):
            if x.get("media_type") not in ("movie", "tv"):
                continue
            key = (x["media_type"], x["id"])
            if key in found:
                continue
            date = x.get("release_date") or x.get("first_air_date") or ""
            found[key] = {"id": x["id"], "kind": "series" if x["media_type"] == "tv" else "movie",
                          "title": x.get("title") or x.get("name") or "",
                          "original": x.get("original_title") or x.get("original_name") or "",
                          "year": int(date[:4]) if date[:4].isdigit() else None,
                          "poster": TMDB_IMG + x["poster_path"] if x.get("poster_path") else None,
                          "overview": (x.get("overview") or "")[:600], "pop": x.get("popularity") or 0}
        if len(found) >= 3:
            break
    return sorted(found.values(), key=lambda x: -x["pop"])[:8]


async def tmdb_by_imdb(imdb: str, client: httpx.AsyncClient) -> dict | None:
    """Точний пошук за кодом IMDb (зі сторінки Толоки) — у тому ж вигляді, що й tmdb_search."""
    if not TMDB_TOKEN or not re.fullmatch(r"tt\d{6,10}", imdb or ""):
        return None
    r = await client.get(f"https://api.themoviedb.org/3/find/{imdb}",
                         params={"external_source": "imdb_id", "language": "uk-UA"},
                         headers={"Authorization": f"Bearer {TMDB_TOKEN}"}, timeout=15)
    if r.status_code != 200:
        return None
    j = r.json()
    for kind, key in (("movie", "movie_results"), ("series", "tv_results")):
        for x in j.get(key) or []:
            date = x.get("release_date") or x.get("first_air_date") or ""
            return {"id": x["id"], "kind": kind, "title": x.get("title") or x.get("name") or "",
                    "original": x.get("original_title") or x.get("original_name") or "",
                    "year": int(date[:4]) if date[:4].isdigit() else None,
                    "poster": TMDB_IMG + x["poster_path"] if x.get("poster_path") else None,
                    "overview": (x.get("overview") or "")[:600], "pop": x.get("popularity") or 0}
    return None


def gb(n: float) -> str:
    return f"{n / 2**30:.1f} ГБ".replace(".", ",")


# Пауза закачки: вид → (коротко в рядку, повне пояснення). Єдине джерело для сайту (kinoweb) і картки Діскорду (bot.py).
PAUSE_TEXT = {
    "auto": ("чекає, поки диск встигне",
             "Зупинено автоматично: на сервері зараз велике навантаження. Продовжиться сама, щойно ніхто не дивитиметься. "
             "Бот напише в Діскорді, коли буде готово."),
    "hold": ("зупинено вручну",
             "Закачку зупинили вручну. Сама вона не продовжиться. Її вмикає адмін: сторінка «Статистика роздач» → «Технічні деталі» → «Роздають»."),
    "qbit": ("зупинено на сервері",
             "Закачку зупинили на сервері, не через сайт. Сама вона не продовжиться. Напиши тому, хто стежить за сервером."),
}
