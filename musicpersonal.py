"""Приватна полиця YouTube Music для одного Discord-акаунта."""
import asyncio
from functools import partial
import os
import re
import secrets
import time


_cache = None
_refresh = None
_unavailable = "Не вдалося отримати добірки YouTube Music. Спробуй за хвилину."


def personal_enabled(uid: int) -> bool:
    return (type(uid) is int and uid > 0 and str(uid) == os.getenv("YTM_OWNER_ID")
            and all(os.getenv(k, "").strip() for k in
                    ("YTM_OAUTH_FILE", "YTM_CLIENT_ID", "YTM_CLIENT_SECRET")))


def _collect(client):
    sections, links, playlists = [], {}, {}

    def add(title, items):
        tracks, seen = [], set()
        for item in items:
            if not isinstance(item, dict) or item.get("isAvailable") is False:
                continue
            vid = item.get("videoId")
            if not isinstance(vid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{11}", vid):
                continue
            if vid in seen or not item.get("title"):
                continue
            seen.add(vid)
            key = secrets.token_urlsafe(18)
            links[key] = "https://www.youtube.com/watch?v=" + vid
            artist = ", ".join(str(a["name"]) for a in (item.get("artists") or [])
                               if isinstance(a, dict) and a.get("name"))
            tracks.append({"id": key, "title": str(item["title"])[:200], "artist": artist[:160]})
            if len(tracks) == 12:
                break
        if tracks:
            sections.append({"title": str(title or "Для тебе")[:100], "tracks": tracks})

    for row in client.get_home(limit=6):
        items = row.get("contents")
        if not isinstance(items, list):
            continue
        add(row.get("title"), items)
        if len(sections) == 4:
            break
        for item in items:
            if isinstance(item, dict) and not item.get("videoId"):
                pid = item.get("playlistId")
                if isinstance(pid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pid):
                    playlists[pid] = item.get("title")
    for pid, title in list(playlists.items())[:3]:
        if len(sections) == 4:
            break
        try:
            playlist = client.get_playlist(pid, limit=12)
        except Exception:
            continue  # Недоступний мікс не має приховати інші добірки.
        add(title or playlist.get("title"), playlist.get("tracks") or [])
    return sections, links


def _load():
    import requests
    from ytmusicapi import OAuthCredentials, YTMusic
    from ytmusicapi.auth.types import AuthType

    with requests.Session() as session:
        session.request = partial(session.request, timeout=(3, 5))
        credentials = OAuthCredentials(os.environ["YTM_CLIENT_ID"], os.environ["YTM_CLIENT_SECRET"],
                                       session=session)
        client = YTMusic(os.environ["YTM_OAUTH_FILE"], oauth_credentials=credentials,
                         requests_session=session, location="UA")
        if client.auth_type != AuthType.OAUTH_CUSTOM_CLIENT:
            raise ValueError("Потрібен OAuth")
        return _collect(client)


async def _update(uid):
    global _cache
    try:
        sections, links = await asyncio.to_thread(_load)
    except Exception:
        # Винятки стороннього клієнта можуть містити приватні дані.
        sections, links = [], {}
    _cache = uid, time.monotonic() + (1800 if sections else 60), sections, links


async def recommendations(uid: int) -> dict:
    global _refresh
    if not personal_enabled(uid):
        return {"sections": []}
    if not _cache or _cache[0] != uid or time.monotonic() >= _cache[1]:
        if _refresh is None or _refresh.done():
            _refresh = asyncio.create_task(_update(uid))
        try:
            await asyncio.wait_for(asyncio.shield(_refresh), 15)
        except asyncio.TimeoutError:
            return {"sections": [], "text": _unavailable}
    if _cache and uid == _cache[0] and _cache[2]:
        return {"sections": _cache[2]}
    return {"sections": [], "text": _unavailable}


def resolve(uid: int, token: str) -> str | None:
    if (personal_enabled(uid) and isinstance(token, str) and _cache
            and uid == _cache[0] and time.monotonic() < _cache[1]):
        return _cache[3].get(token)
    return None
