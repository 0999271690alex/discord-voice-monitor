"""Контроль відтворення з авторизованої сторінки музики."""
import asyncio
import os
import secrets
import time

import httpx
from fastapi.responses import JSONResponse

import musicpersonal

_errors = {
    "not in voice": "Спершу зайди в голосовий канал Discord.",
    "no member": "Спершу зайди в голосовий канал Discord.",
    "trap": "Бот зайнятий. Спробуй за кілька секунд.",
    "not found": "Не вдалося знайти трек.",
    "queue full": "Черга повна.",
    "timeout": "Бот не встиг відповісти. Перевір чергу в Discord.",
    "search failed": "Не вдалося завантажити трек.",
    "connect failed": "Не вдалося під’єднатися до голосового каналу.",
    "forbidden": "Онови сторінку й увійди через Discord.",
    "rate": "Зачекай кілька секунд перед наступним треком.",
    "duplicate": "Запит уже надіслано. Перевір чергу в Діскорді.",
    "invalid": "Онови сторінку й вибери трек ще раз.",
    "offline": "Музичний бот зараз не відповідає.",
}
_last = {}
_recent = {}
_pending = set()


def error(code, status, channel=""):
    text = f"Бот уже грає в #{channel}." if code == "busy" else _errors.get(code, _errors["offline"])
    return JSONResponse({"ok": False, "error": code, "text": text}, status_code=status)


async def play(request, uid, gid, music_q):
    import kinoweb
    if not uid or not kinoweb.same_origin(request):
        return error("forbidden", 403)
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        return error("invalid", 400)
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        return error("invalid", 400)
    token = data.get("csrf") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token or not token.isascii() or not secrets.compare_digest(
            token, request.session.get("kcsrf", "")):
        return error("forbidden", 403)

    now = time.monotonic()
    for cache in (_last, _recent):
        for key in list(cache):
            if now - cache[key] >= 10:
                del cache[key]
    if uid in _pending or uid in _last and now - _last[uid] < 3:
        return error("rate", 429)
    _last[uid] = now
    track = data.get("id")
    if type(track) is int and 0 < track < 2**63:
        rows = music_q("SELECT url FROM plays WHERE guild_id=? AND id=? AND title NOT LIKE '📻 %'", (gid, track))
        url = rows[0]["url"] if rows else None
    elif isinstance(track, str) and 0 < len(track) <= 128:
        url = musicpersonal.resolve(uid, track)
    else:
        return error("invalid", 400)
    if not url:
        return error("invalid", 404)
    key = (uid, url)
    if key in _recent:
        return error("duplicate", 429)

    _pending.add(uid)
    try:
        base = os.getenv("MUSIC_CTL_URL", "http://127.0.0.1:8765").rstrip("/")
        async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
            res = await client.post(base + "/play", json={"guild": gid, "user": uid, "url": url})
        result = res.json()
        if not isinstance(result, dict):
            return error("offline", 502)
        channel = str(result.get("channel") or "")
        if not res.is_success or not result.get("ok"):
            code = result.get("error")
            return error(code if code in _errors or code == "busy" else "offline",
                         res.status_code if res.status_code >= 400 else 502, channel)
        state, pos = result.get("state"), result.get("pos")
        if state not in ("started", "queued"):
            return error("offline", 502)
        _recent[key] = time.monotonic()
        text = f"Запускаю в #{channel}" if state == "started" else f"Додано до черги · № {pos}"
        return {"ok": True, "state": state, "pos": pos, "channel": channel, "text": text}
    except (httpx.TimeoutException, asyncio.TimeoutError):
        _recent[key] = time.monotonic()
        return error("timeout", 504)
    except (httpx.HTTPError, ValueError):
        return error("offline", 502)
    finally:
        _pending.discard(uid)
