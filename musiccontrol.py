"""Контроль відтворення з авторизованої сторінки музики."""
import asyncio
import os
import re
import secrets
import time
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from fastapi.responses import JSONResponse

import ytm_public

_errors = {
    "not in voice": "Спершу зайди в голосовий канал у Діскорді 🎧",
    "no member": "Бот тебе не бачить на сервері. Зайди в голосовий канал і онови сторінку.",
    "trap": "Бот зараз зайнятий. Спробуй ще раз за хвилинку.",
    "not found": "Бот не знайшов цей трек. Перевір, що посилання відкривається без входу.",
    "queue full": "Черга повна (до 100 треків). Спробуй, коли щось доіграє.",
    "timeout": "Бот довго не відповідав. Перевір чергу в Діскорді: якщо треку там нема, натисни ще раз.",
    "search failed": "Бот не зміг відкрити це посилання. Спробуй інше або повтори за хвилину.",
    "connect failed": "Бот не зміг зайти в голосовий канал. Спробуй ще раз за хвилинку.",
    "forbidden": "Сесія завершилась. Онови сторінку й увійди через Діскорд знову.",
    "rate": "Зачекай кілька секунд перед наступним треком.",
    "duplicate": "Запит вже надіслано. Перевір чергу в Діскорді.",
    "invalid": "Онови сторінку й вибери трек ще раз.",
    "bad url": "Це не схоже на посилання на музику. Підійде YouTube, SoundCloud або Spotify.",
    "offline": "Музичний бот зараз не відповідає. Спробуй за кілька хвилин.",
    "bad request": "Бот не прийняв цей плейлист: у ньому є трек, який не вдалося відкрити. Прибери його й спробуй ще раз.",
}
# Хости, які вміє музичний бот (див. search_tracks у music-bot/bot.py). Усе інше відкидаємо ще на сайті.
ADD_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
                       "soundcloud.com", "open.spotify.com"})
NOW_TTL = 3
_now_cache = {}
_now_lock = asyncio.Lock()
_last = {}
_recent = {}
_pending = set()


def error_text(code, channel=""):
    """Код помилки → текст для людини (сайт і чат у Діскорді говорять однаково)."""
    if code == "busy":
        return (f"Бот вже грає в #{channel}. Зайди туди або дочекайся, поки він звільниться." if channel
                else "Бот вже грає в іншому каналі.")
    return _errors.get(code, _errors["offline"])


def error(code, status, channel=""):
    return JSONResponse({"ok": False, "error": code, "text": error_text(code, channel)}, status_code=status)


def _fail(code, status, channel=""):
    return {"ok": False, "error": code, "text": error_text(code, channel), "status": status, "channel": channel}


def _tracks_word(n):
    if n % 10 == 1 and n % 100 != 11:
        return "трек"
    return "треки" if n % 10 in (2, 3, 4) and n % 100 // 10 != 1 else "треків"


def is_playlist(url):
    """Чисте посилання на плейлист/альбом → true. Посилання на трек (навіть із list=) → лише цей трек."""
    parts = urlsplit(url)
    host, path, query = parts.hostname.lower(), parts.path, parse_qs(parts.query)
    if host == "youtu.be":
        return False
    if host.endswith("youtube.com"):
        return bool(query.get("list")) and not query.get("v") and path.rstrip("/") in ("/playlist", "/watch")
    if host == "soundcloud.com":
        return "/sets/" in path
    if host == "open.spotify.com":
        return bool(re.match(r"/(intl-[\w-]+/)?(playlist|album)/", path))
    return False


def single_track(url):
    """Посилання на один трек, скопійоване з плейлиста (watch?v=X&list=…&index=N): прибираємо list/index, інакше бот
    розгорне весь плейлист і візьме не той трек. Для посилань не з YouTube повертає без змін."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not (host == "youtu.be" or host.endswith("youtube.com")):
        return url
    keep = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("list", "index", "start_radio", "pp")]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(keep), ""))


_BAD_PATHS = ("/@", "/channel/", "/c/", "/user/", "/results", "/feed", "/hashtag/", "/shorts/")


def clean_url(raw):
    """Посилання від людини → безпечна адреса з білого списку або None. Лише https, без логіна й порту."""
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not 12 <= len(url) <= 500 or not url.isascii() or any(c.isspace() or c < " " or c == "\\" for c in url):
        return None
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return None
    # Хост має збігатися з netloc повністю: так відсікаються user:pass@, порти й підстановки на кшталт youtube.com@evil.com.
    if (parts.scheme != "https" or host not in ADD_HOSTS or port is not None
            or parts.netloc.lower() != host or (parts.path in ("", "/") and not parts.query)):
        return None
    path = parts.path.lower()
    if host != "soundcloud.com" and host != "open.spotify.com" and path.startswith(_BAD_PATHS):
        return None                                  # канал, пошук, стрічка — не трек і не плейлист (бот розгорнув би їх)
    if host == "soundcloud.com" and len([x for x in path.split("/") if x]) < 2:
        return None                                  # профіль виконавця soundcloud.com/імʼя
    return url


async def _guard(request, uid):
    """Спільні перевірки POST із сторінки: сесія, походження, JSON, CSRF → (data, None) або (None, відповідь)."""
    import kinoweb
    if not uid or not kinoweb.same_origin(request):
        return None, error("forbidden", 403)
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        return None, error("invalid", 400)
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        return None, error("invalid", 400)
    token = data.get("csrf") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token or not token.isascii() or not secrets.compare_digest(
            token, request.session.get("kcsrf", "")):
        return None, error("forbidden", 403)
    return data, None


def _too_soon(uid):
    """Не частіше одного запиту за 3 с і не два одночасно. Той самий облік для ▶, вставленого посилання й чату."""
    now = time.monotonic()
    for cache in (_last, _recent):
        for key in list(cache):
            if now - cache[key] >= 10:
                del cache[key]
    if uid in _pending or uid in _last and now - _last[uid] < 3:
        return True
    _last[uid] = now
    return False


def _throttle(uid):
    return error("rate", 429) if _too_soon(uid) else None


async def _send(uid, gid, url, key, whole=False, items=None):
    """Обгортка для сайту: те саме, що _request, але помилка — JSONResponse зі статусом."""
    result = await _request(uid, gid, url, key, whole, items)
    if result["ok"]:
        return result
    return error(result["error"], result["status"], result.get("channel", ""))


async def _request(uid, gid, url, key, whole=False, items=None):
    """Передати посилання боту (він сам вибирає канал за станом учасника) і розібрати відповідь → dict.
    Успіх: {"ok": True, state, pos, channel, count, text}; помилка: {"ok": False, error, text, status, channel}.
    items — готовий список треків власного плейлиста (до 100): бот ставить їх по порядку без пошуку."""
    _pending.add(uid)
    try:
        base = os.getenv("MUSIC_CTL_URL", "http://127.0.0.1:8765").rstrip("/")
        body = {"guild": gid, "user": uid, "url": url}
        if items is not None:
            body = {"guild": gid, "user": uid, "items": items}
        elif whole:
            body["all"] = True
        async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
            res = await client.post(base + "/play", json=body)
        result = res.json()
        if not isinstance(result, dict):
            return _fail("offline", 502)
        channel = str(result.get("channel") or "")
        if not res.is_success or not result.get("ok"):
            code = result.get("error")
            return _fail(code if code in _errors or code == "busy" else "offline",
                         res.status_code if res.status_code >= 400 else 502, channel)
        state, pos = result.get("state"), result.get("pos")
        if state not in ("started", "queued"):
            return _fail("offline", 502)
        _recent[key] = time.monotonic()
        count = result.get("count") if type(result.get("count")) is int and result["count"] > 0 else 1
        title = " ".join(str(result.get("title") or "").split())[:80]
        if count > 1:
            text = (f"Увімкнено в #{channel}: {count} {_tracks_word(count)}" if state == "started"
                    else f"Додано в чергу: {count} {_tracks_word(count)}")
        elif state == "started":
            text = f"Увімкнено в #{channel}: {title}" if title else f"Увімкнено в #{channel}"
        else:
            text = f"Додано в чергу: {title} · {pos}-й у черзі" if title else f"Додано в чергу · {pos}-й"
        return {"ok": True, "state": state, "pos": pos, "channel": channel, "count": count, "text": text}
    except (httpx.TimeoutException, asyncio.TimeoutError):
        _recent[key] = time.monotonic()
        return _fail("timeout", 504)
    except (httpx.HTTPError, ValueError):
        return _fail("offline", 502)
    finally:
        _pending.discard(uid)


async def play(request, uid, gid, music_q):
    data, denied = await _guard(request, uid)
    if denied:
        return denied
    if limited := _throttle(uid):
        return limited
    track = data.get("id")
    if type(track) is int and 0 < track < 2**63:
        rows = music_q("SELECT url FROM plays WHERE guild_id=? AND id=? AND title NOT LIKE '📻 %'", (gid, track))
        url = rows[0]["url"] if rows else None
    elif isinstance(track, str) and 0 < len(track) <= 128:
        url = ytm_public.resolve(track)
    else:
        return error("invalid", 400)
    if not url:
        return error("invalid", 404)
    key = (uid, url)
    if key in _recent:
        return error("duplicate", 429)
    return await _send(uid, gid, url, key)


async def add(request, uid, gid):
    """Посилання від людини, як /play у Діскорді: лише білий список хостів, трек чи плейлист вирішує бот."""
    data, denied = await _guard(request, uid)
    if denied:
        return denied
    url = clean_url(data.get("url"))
    if not url:
        return error("bad url", 400)
    if limited := _throttle(uid):
        return limited
    key = (uid, url)
    if key in _recent:
        return error("duplicate", 429)
    whole = is_playlist(url)
    return await _send(uid, gid, url if whole else single_track(url), key, whole=whole)


def chat_link(content):
    """Повідомлення в музичному чаті = рівно одне посилання (можна в <…>, щоб Діскорд не робив превʼю) → чиста
    адреса або None. Текст навколо посилання не підходить: людина просто розмовляє."""
    if not isinstance(content, str):
        return None
    text = content.strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1]
    return None if "<" in text or ">" in text else clean_url(text)    # «url>» без пари — це не посилання


async def play_from_chat(uid, gid, content):
    """Те саме, що add() для сайту, але з чату Діскорду → dict {"ok", "text", ...} (без сесії й CSRF: автора вже
    підтвердив Діскорд). Ті самі ліміти rate/duplicate, що й на сайті."""
    url = chat_link(content)
    if not url:
        return _fail("bad url", 400)
    if _too_soon(uid):
        return _fail("rate", 429)
    key = (uid, url)
    if key in _recent:
        return _fail("duplicate", 429)
    whole = is_playlist(url)
    return await _request(uid, gid, url if whole else single_track(url), key, whole=whole)


def _text(value, limit):
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _int(value, top=10**7):
    return value if type(value) is int and 0 <= value <= top else 0


def clean_now(raw):
    """Відповідь бота /now → лише відомі поля потрібного вигляду (бот не довіряється наосліп)."""
    if not isinstance(raw, dict) or raw.get("playing") is not True:
        return {"playing": False}
    queue = []
    for item in (raw.get("queue") if isinstance(raw.get("queue"), list) else [])[:5]:
        if isinstance(item, dict) and _text(item.get("title"), 120):
            queue.append({"title": _text(item.get("title"), 120)})
    requester = raw.get("requester_id")
    return {"playing": True, "paused": raw.get("paused") is True,
            "title": _text(raw.get("title"), 200) or "Без назви", "artist": _text(raw.get("artist"), 120),
            "thumb": ytm_public.safe_img(raw.get("thumb")),
            "requester_id": requester if type(requester) is int and requester > 0 else 0,
            "elapsed": _int(raw.get("elapsed")), "duration": _int(raw.get("duration")),
            "channel": _text(raw.get("channel"), 100), "listeners": _int(raw.get("listeners"), 10**4),
            "queue": queue, "queue_total": _int(raw.get("queue_total"), 10**4) or len(queue)}


class Snapshot(list):
    """Список треків; partial=True, якщо бот віддав не всю чергу (старий бот без full=1)."""
    partial = False
    radio_now = False


async def queue_snapshot(gid):
    """Поточний трек і вся черга (бот: /now?full=1) → [{title, url, artist, cover}] лише з дозволених адрес.
    Нічого не грає → []; бот не відповідає → None. Старий бот без full=1 віддасть до 5 треків черги."""
    base = os.getenv("MUSIC_CTL_URL", "http://127.0.0.1:8765").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            res = await client.get(base + "/now", params={"guild": gid, "full": 1})
        raw = res.json() if res.is_success else None
    except (httpx.HTTPError, ValueError, asyncio.TimeoutError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("playing") is not True:
        return []
    entries = [raw] + [q for q in (raw.get("queue") if isinstance(raw.get("queue"), list) else [])[:100]]
    out = Snapshot()
    out.radio_now = raw.get("radio") is True or str(raw.get("title") or "").startswith("📻 ")
    total = raw.get("queue_total")
    out.partial = type(total) is int and total > len(entries) - 1
    for item in entries:
        if not isinstance(item, dict) or item.get("radio") is True:
            continue
        title = _text(item.get("title"), 200)
        url = clean_url(item.get("url"))
        url = url and clean_url(single_track(url))
        if not title or not url or title.startswith("📻 ") or is_playlist(url):
            continue
        out.append({"title": title, "url": url, "artist": _text(item.get("artist"), 120),
                    "cover": ytm_public.safe_img(item.get("thumb"))})
    return out


async def now(gid):
    """Що грає зараз. Кеш 3 с, один запит до бота за раз; бот лежить → {playing:false, down:true}."""
    hit = _now_cache.get(gid)
    if hit and time.monotonic() < hit[0]:
        return hit[1]
    async with _now_lock:
        hit = _now_cache.get(gid)
        if hit and time.monotonic() < hit[0]:
            return hit[1]
        base = os.getenv("MUSIC_CTL_URL", "http://127.0.0.1:8765").rstrip("/")
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                res = await client.get(base + "/now", params={"guild": gid})
            if not res.is_success:
                raise ValueError("status")
            payload = clean_now(res.json())
        except (httpx.HTTPError, ValueError, asyncio.TimeoutError, RecursionError):
            payload = {"playing": False, "down": True}
        _now_cache[gid] = (time.monotonic() + NOW_TTL, payload)
        return payload
