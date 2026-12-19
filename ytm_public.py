"""Публічні добірки YouTube Music для сторінки «Музика»: без входу, без акаунтів і ключів.

Дані неофіційні й можуть змінитися, тому кожну добірку беремо окремо: збій однієї не ламає інші,
а при збої всього запиту лишається попередній кеш. Кеш у памʼяті процесу (як і musiccontrol,
працює з одним воркером uvicorn).
"""
import asyncio
import re
import time
from functools import partial
import threading
from urllib.parse import parse_qs, urlsplit

CACHE_TTL = 1800          # с: скільки добірки вважаємо свіжими
PARTIAL_TTL = 180        # с: коли добірок менше за очікувані — добираємо швидше
RETRY_TTL = 60            # с: коли все не вдалося — не довбемо YouTube частіше
WAIT_LIMIT = 8            # с: скільки сторінка чекає оновлення; решта доробляється у фоні
TRACKS_PER_PICK = 15
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{2,80}")
IMPORT_MAX = 200          # скільки треків беремо з чужого плейлиста
IMPORT_TIMEOUT = 30       # с на весь імпорт (окремі запити до YouTube мають ще й свої 3+5 с)
IMPORT_HOSTS = frozenset({"youtube.com", "www.youtube.com", "music.youtube.com", "youtu.be"})
LINK_MAX = 300

# Назви добірок англійською перекладаємо вручну: ключ → що показуємо.
CHART_TITLES = {"Trending 20 Ukraine": "Тренди України"}
# Добірки за настроєм і жанром: (ключ, назва на сайті, що шукати серед добірок самого YouTube Music).
SEARCHES = (
    ("hits", "Українські хіти", "Ukrainian hits"),
    ("calm", "Спокійна музика", "Relax calm"),
    ("focus", "Для роботи й фокусу", "Focus work concentration"),
    ("workout", "Для тренування", "Workout"),
    ("party", "Вечірка", "Party hits"),
    ("rock", "Рок", "Rock hits"),
    ("hiphop", "Хіп-хоп", "Hip hop hits"),
    ("pop", "Поп", "Pop hits"),
    ("electro", "Електроніка", "Electronic dance"),
    ("indie", "Інді та альтернатива", "Indie alternative"),
    ("retro", "Хіти 90-х і 2000-х", "90s 2000s hits"),
    ("drive", "У дорогу", "Road trip driving"),
    ("sleep", "Для сну", "Sleep"),
)
TOTAL = 1 + len(SEARCHES)    # стільки добірок, коли знайшлося все
SUBTITLE_ARTISTS = 4      # скільки виконавців показати в підписі під обкладинкою

_sections: dict[str, dict] = {}      # ключ → остання вдала добірка (лишається, якщо оновлення не вдалося)
_known: set[str] = set()             # videoId з показаних добірок (з них дозволено запускати ▶)
_known_prev: set[str] = set()        # попереднє покоління: відкрита вкладка не ламається після оновлення
_expires = 0.0
_refresh: asyncio.Task | None = None
_unavailable = "Добірки від YouTube Music не завантажились. Спробуй оновити сторінку за хвилину."


def safe_img(url) -> str:
    """Обкладинка лише з хостів, дозволених CSP img-src; інакше порожньо (сайт покаже заглушку)."""
    if not isinstance(url, str) or len(url) > 400 or not url.isascii() or any(c.isspace() for c in url):
        return ""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.username or parts.password or port:
        return ""
    if host == "i.ytimg.com" or host.endswith((".googleusercontent.com", ".sndcdn.com")):
        return url
    return ""


def _cover(thumbs) -> str:
    """Обкладинка зі списку thumbnails: найбільша не ширша за 600 px (інакше найменша з дозволених)."""
    if not isinstance(thumbs, list):
        return ""
    best, key = "", None
    for item in thumbs:
        if isinstance(item, dict):
            url = safe_img(item.get("url"))
            width = item.get("width")
            width = width if type(width) is int and width > 0 else 0
            rank = (0, -width) if width <= 600 else (1, width)
            if url and (key is None or rank < key):
                best, key = url, rank
    return best


def _client():
    import requests
    from ytmusicapi import YTMusic

    session = requests.Session()
    session.request = partial(session.request, timeout=(3, 5))
    return YTMusic(requests_session=session, location="UA")


def _parse_tracks(data, limit):
    """Відповідь get_playlist → (обкладинка, треки): без недоступних, без відео без id, без повторів."""
    cover, tracks, seen = _cover(data.get("thumbnails")), [], set()
    for item in data.get("tracks") or []:
        if not isinstance(item, dict) or item.get("isAvailable") is False:
            continue
        vid, title = item.get("videoId"), item.get("title")
        if not isinstance(vid, str) or not _VIDEO_ID.fullmatch(vid) or vid in seen or not title:
            continue
        seen.add(vid)
        artist = ", ".join(str(a["name"]) for a in (item.get("artists") or [])
                           if isinstance(a, dict) and a.get("name"))
        tracks.append({"id": vid, "title": str(title)[:200], "artist": artist[:160],
                       "cover": _cover(item.get("thumbnails"))})
        if len(tracks) == limit:
            break
    return cover, tracks


def _tracks(client, playlist_id):
    return _parse_tracks(client.get_playlist(playlist_id, limit=TRACKS_PER_PICK), TRACKS_PER_PICK)


def _subtitle(tracks) -> str:
    """Підпис картки: перші виконавці з добірки без повторів («Гурт, Співак та ін.»)."""
    names = []
    for item in tracks:
        for name in item["artist"].split(", "):
            if name and name not in names:
                names.append(name)
    shown = ", ".join(names[:SUBTITLE_ARTISTS])
    return shown + (" та ін." if len(names) > SUBTITLE_ARTISTS else "")


def _pick(key, title, cover, tracks):
    return {"key": key, "title": title, "cover": cover or next((t["cover"] for t in tracks if t["cover"]), ""),
            "subtitle": _subtitle(tracks), "tracks": tracks}


def _collect(client, emit=None) -> dict[str, dict]:
    """Усе, що вдалося отримати: ключ → добірка. Помилка однієї добірки не заважає іншим.
    emit(pick) викликається одразу після кожної вдалої добірки, щоб сторінка не чекала на решту."""
    found = {}
    try:
        charts = client.get_charts("UA")
        lists = charts.get("videos") if isinstance(charts, dict) else None
        for item in lists if isinstance(lists, list) else []:
            title = item.get("title") if isinstance(item, dict) else None
            pid = item.get("playlistId") if isinstance(item, dict) else None
            if title not in CHART_TITLES or not isinstance(pid, str) or not _PLAYLIST_ID.fullmatch(pid):
                continue
            try:
                cover, tracks = _tracks(client, pid)
            except Exception:
                continue
            if tracks:
                found["trending"] = _pick("trending", CHART_TITLES[title],
                                          cover or _cover(item.get("thumbnails")), tracks)
                if emit:
                    emit(found["trending"])
                break
    except Exception:
        pass
    for key, title, query in SEARCHES:
        try:
            results = client.search(query, filter="featured_playlists", limit=6)
            official = [r for r in results if isinstance(r, dict) and r.get("author") == "YouTube Music"]
            for result in (official or [r for r in results if isinstance(r, dict)])[:2]:
                browse = result.get("browseId")
                if not isinstance(browse, str):
                    continue
                pid = browse[2:] if browse.startswith("VL") else browse
                if not _PLAYLIST_ID.fullmatch(pid):
                    continue
                try:
                    cover, tracks = _tracks(client, pid)
                except Exception:
                    continue
                if tracks:
                    found[key] = _pick(key, title, cover or _cover(result.get("thumbnails")), tracks)
                    if emit:
                        emit(found[key])
                    break
        except Exception:
            continue
    return found


def _merge(pick):
    """Викликається з потоку: нова добірка одразу видима сторінці, її треки одразу дозволено запускати."""
    global _sections, _known
    _sections = {**_sections, pick["key"]: pick}
    _known = _known | {t["id"] for t in pick["tracks"]}


def _load():
    return _collect(_client(), _merge)


async def _update():
    global _known, _known_prev, _expires
    before = len(_sections)
    _known_prev = _known                    # попереднє покоління лишається дозволеним
    try:
        found = await asyncio.to_thread(_load)
    except Exception:
        found = {}                          # текст винятку не показуємо й не логуємо: у ньому може бути чужий вміст
    if found:                               # що не вдалося цього разу, лишається з минулого (_merge вже все вклав)
        _known = {t["id"] for s in _sections.values() for t in s["tracks"]}
        # Швидкий добір лише поки добірок побільшало: якщо якась не знаходиться стабільно, не довбемо YouTube частіше.
        grew = len(_sections) > before and len(_sections) < TOTAL
        _expires = time.monotonic() + (PARTIAL_TTL if grew else CACHE_TTL)
    else:
        _expires = time.monotonic() + RETRY_TTL


def _snapshot() -> list[dict]:
    order = ["trending"] + [key for key, _, _ in SEARCHES]
    return [_sections[key] for key in order if key in _sections]


async def picks() -> dict:
    """{"sections": [...]} — із кешу; оновлює один запит, решта чекає його ж. Не кидає винятків."""
    global _refresh
    if time.monotonic() >= _expires and (_refresh is None or _refresh.done()):
        _refresh = asyncio.create_task(_update())
    if not _sections and _refresh is not None:
        # Кешу ще нема: чекаємо оновлення, але не довше за WAIT_LIMIT. Із застарілим кешем не чекаємо взагалі.
        try:
            await asyncio.wait_for(asyncio.shield(_refresh), WAIT_LIMIT)
        except asyncio.TimeoutError:
            pass
    sections = _snapshot()
    if not sections:
        return {"sections": [], "total": TOTAL, "text": _unavailable, "partial": True}
    result = {"sections": sections, "total": TOTAL}
    if len(sections) < TOTAL or (_refresh is not None and not _refresh.done()):
        result["partial"] = True            # сторінка перепитає пізніше
    return result


def resolve(token) -> str | None:
    """Токен із показаної добірки → адреса. Довільний рядок від браузера не пройде."""
    if isinstance(token, str) and _VIDEO_ID.fullmatch(token) and (token in _known or token in _known_prev):
        return "https://www.youtube.com/watch?v=" + token
    return None


# ─── Імпорт плейлиста за посиланням ─────────────────────────────────────────

class PlaylistError(Exception):
    """code: "closed" — закритий або не знайдений; "empty" — нема треків, які можна додати;
    "down" — YouTube не відповів чи відповів помилкою сервера; "busy" — вже йдуть два імпорти."""
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def parse_playlist_link(raw) -> str | None:
    """Посилання від людини → id плейлиста або None. Лише https, 4 хости YouTube, без логіна й порту, обовʼязково один list=.
    Саму адресу далі ніхто не відкриває: з неї береться тільки id для ytmusicapi."""
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    # Адреса без https:// (youtube.com/playlist?list=…) — дописуємо схему ДО розбору, і лише для наших хостів
    if url.lower().startswith(tuple(h + "/" for h in IMPORT_HOSTS)):
        url = "https://" + url
    if not 20 <= len(url) <= LINK_MAX or not url.isascii() or any(c.isspace() or c < " " or c == "\\" for c in url):
        return None
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or host not in IMPORT_HOSTS or port is not None or parts.netloc.lower() != host:
        return None
    ids = parse_qs(parts.query).get("list") or []
    if len(ids) != 1 or not _PLAYLIST_ID.fullmatch(ids[0]):
        return None
    return ids[0]


_STATUS = re.compile(r"HTTP (\d{3})")


def _closed_or_down(exc) -> str:
    """Помилка get_playlist → "down" (мережа, 429, 5xx, нема бібліотеки) чи "closed" (404/403/400, не знайдено, збій розбору)."""
    import requests
    if isinstance(exc, (requests.RequestException, ImportError, TimeoutError, OSError)):
        return "down"
    match = _STATUS.search(str(exc)[:200]) if type(exc).__name__ == "YTMusicServerError" else None
    if match and (match.group(1) == "429" or match.group(1).startswith("5")):
        return "down"
    return "closed"


def _fetch(playlist_id):
    """У потоці: get_playlist без входу. Закритий/нема → PlaylistError("closed"), мережа/5xx/429 → "down", нема треків → "empty"."""
    try:
        data = _client().get_playlist(playlist_id, limit=IMPORT_MAX)
    except Exception as exc:                # текст винятку не показуємо й не логуємо: у ньому може бути чужий вміст
        raise PlaylistError(_closed_or_down(exc)) from None
    if not isinstance(data, dict) or not isinstance(data.get("tracks"), list):
        raise PlaylistError("closed")
    _, tracks = _parse_tracks(data, IMPORT_MAX)
    if not tracks:
        raise PlaylistError("empty")
    count = data.get("trackCount")
    count = count if type(count) is int and count > 0 else len(data.get("tracks") or [])
    return {"title": str(data.get("title") or ""), "total": max(count, len(tracks)), "tracks": tracks}


IMPORT_THREADS = 2
_live = 0                          # потоки _fetch, що ще працюють (після таймауту потік доживає сам)
_live_lock = threading.Lock()


def _fetch_counted(playlist_id):
    global _live
    try:
        return _fetch(playlist_id)
    finally:
        with _live_lock:
            _live -= 1


async def load_playlist(playlist_id) -> dict:
    """{"title", "total", "tracks": [{id, title, artist, cover}]}, не більше IMPORT_MAX треків. Не блокує event loop.
    Поки живі IMPORT_THREADS потоки (разом із тими, що лишились після таймауту), нові імпорти → PlaylistError("busy")."""
    global _live
    with _live_lock:
        if _live >= IMPORT_THREADS:
            raise PlaylistError("busy")
        _live += 1
    try:
        future = asyncio.get_running_loop().run_in_executor(None, _fetch_counted, playlist_id)
    except BaseException:
        with _live_lock:
            _live -= 1
        raise
    future.add_done_callback(lambda f: f.cancelled() or f.exception())     # щоб запізнілий збій не лишив попередження
    try:
        # shield: після таймауту чи відключення клієнта потік доробляє сам і сам зменшує лічильник
        return await asyncio.wait_for(asyncio.shield(future), IMPORT_TIMEOUT)
    except asyncio.TimeoutError:
        raise PlaylistError("down") from None
