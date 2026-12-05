"""Steam Web API: прив'язані акаунти, що зараз грає людина, бібліотека з годинами.

Потрібен ключ STEAM_API_KEY (безкоштовно: https://steamcommunity.com/dev/apikey).
У профілі Steam людини «Інформація про ігри» має бути відкрита — інакше Steam не каже, у що вона грає.
"""
from __future__ import annotations

import os
import re

import httpx

KEY = os.getenv("STEAM_API_KEY", "").strip()
API = "https://api.steampowered.com"

SCHEMA = """
CREATE TABLE IF NOT EXISTS steam_links(
    guild_id INTEGER, user_id INTEGER, steam_id TEXT, linked_by INTEGER, ts INTEGER,
    persona TEXT, avatar TEXT, public INTEGER, library_ts INTEGER DEFAULT 0,
    PRIMARY KEY(guild_id, user_id, steam_id));
CREATE TABLE IF NOT EXISTS games(
    id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, appid INTEGER, name TEXT, start INTEGER, end INTEGER);
CREATE INDEX IF NOT EXISTS games_time ON games(guild_id, start);
CREATE INDEX IF NOT EXISTS games_user ON games(guild_id, user_id, start);
CREATE TABLE IF NOT EXISTS steam_library(
    guild_id INTEGER, user_id INTEGER, steam_id TEXT, appid INTEGER, name TEXT, forever INTEGER, two_weeks INTEGER,
    PRIMARY KEY(guild_id, user_id, steam_id, appid));
"""


def migrate(c) -> None:
    """Створити таблиці; старі бази (один акаунт на людину) перевести на кілька акаунтів."""
    pk = [r[1] for r in c.execute("PRAGMA table_info(steam_links)").fetchall() if r[5]]
    if pk and "steam_id" not in pk:
        c.executescript("""
            ALTER TABLE steam_links RENAME TO steam_links_old;
            CREATE TABLE steam_links(
                guild_id INTEGER, user_id INTEGER, steam_id TEXT, linked_by INTEGER, ts INTEGER,
                persona TEXT, avatar TEXT, public INTEGER, library_ts INTEGER DEFAULT 0,
                PRIMARY KEY(guild_id, user_id, steam_id));
            INSERT INTO steam_links SELECT guild_id, user_id, steam_id, linked_by, ts, persona, avatar, public, 0
                FROM steam_links_old;
            DROP TABLE steam_links_old;
        """)
    cols = [r[1] for r in c.execute("PRAGMA table_info(steam_library)").fetchall()]
    if cols and "steam_id" not in cols:
        c.execute("DROP TABLE steam_library")   # це лише кеш — бот завантажить бібліотеки заново
        c.execute("UPDATE steam_links SET library_ts=0")
    c.executescript(SCHEMA)

ID64 = re.compile(r"(?<!\d)(7656\d{13})(?!\d)")
VANITY = re.compile(r"steamcommunity\.com/id/([A-Za-z0-9_-]{2,32})")
BARE = re.compile(r"^[A-Za-z0-9_-]{2,32}$")


class SteamError(Exception):
    pass


async def _get(client: httpx.AsyncClient, path: str, **params) -> dict:
    r = await client.get(f"{API}{path}", params={"key": KEY, "format": "json", **params}, timeout=15)
    if r.status_code in (401, 403):
        raise SteamError("Steam не прийняв ключ (STEAM_API_KEY).")
    r.raise_for_status()
    return r.json()


async def resolve(text: str, client: httpx.AsyncClient | None = None) -> str | None:
    """Посилання на профіль / SteamID64 / нік з посилання → SteamID64 (або None)."""
    text = text.strip()
    m = ID64.search(text)
    if m:
        return m.group(1)
    m = VANITY.search(text)
    name = m.group(1) if m else (text if BARE.match(text) else None)
    if not name:
        return None
    own = client is None
    client = client or httpx.AsyncClient()
    try:
        data = (await _get(client, "/ISteamUser/ResolveVanityURL/v1/", vanityurl=name)).get("response", {})
        return data.get("steamid") if data.get("success") == 1 else None
    finally:
        if own:
            await client.aclose()


async def summaries(ids: list[str], client: httpx.AsyncClient) -> dict[str, dict]:
    """SteamID → {persona, avatar, public, appid, game} (до 100 за запит)."""
    out: dict[str, dict] = {}
    for i in range(0, len(ids), 100):
        data = await _get(client, "/ISteamUser/GetPlayerSummaries/v2/", steamids=",".join(ids[i:i + 100]))
        for p in data.get("response", {}).get("players", []):
            appid = p.get("gameid")
            out[p["steamid"]] = {
                "persona": p.get("personaname", ""),
                "avatar": p.get("avatarmedium", ""),
                "public": p.get("communityvisibilitystate") == 3,
                "appid": int(appid) if appid and str(appid).isdigit() else None,
                "game": p.get("gameextrainfo") or None,
            }
    return out


async def library(steam_id: str, client: httpx.AsyncClient) -> list[dict] | None:
    """Ігри з годинами (хвилини: forever, two_weeks). None — якщо бібліотека прихована."""
    data = await _get(client, "/IPlayerService/GetOwnedGames/v1/", steamid=steam_id,
                      include_appinfo=1, include_played_free_games=1)
    games = data.get("response", {}).get("games")
    if games is None:
        return None
    return [{"appid": g["appid"], "name": g.get("name", str(g["appid"])),
             "forever": g.get("playtime_forever", 0), "two_weeks": g.get("playtime_2weeks", 0)} for g in games]


async def achievements(steam_id: str, appid: int, client: httpx.AsyncClient) -> list[dict] | None:
    """Досягнення людини в грі: [{api, done, at, name}] (назви українською, якщо є). [] — у гри їх немає,
    None — профіль закритий або Steam не віддав."""
    r = await client.get(f"{API}/ISteamUserStats/GetPlayerAchievements/v1/",
                         params={"key": KEY, "steamid": steam_id, "appid": appid, "l": "ukrainian"}, timeout=20)
    if r.status_code == 400:
        return []           # «Requested app has no stats»
    if r.status_code != 200:
        return None
    ps = r.json().get("playerstats") or {}
    if not ps.get("success", True):
        return None
    return [{"api": a["apiname"], "done": bool(a.get("achieved")), "at": int(a.get("unlocktime") or 0),
             "name": a.get("name") or a["apiname"]} for a in ps.get("achievements") or []]


async def global_pct(appid: int, client: httpx.AsyncClient) -> dict[str, float]:
    """Яка частка гравців має кожне досягнення (%), без ключа."""
    r = await client.get(f"{API}/ISteamUserStats/GetGlobalAchievementPercentagesForApp/v2/",
                         params={"gameid": appid}, timeout=20)
    if r.status_code != 200:
        return {}
    items = (r.json().get("achievementpercentages") or {}).get("achievements") or []
    out = {}
    for a in items:
        try:
            out[a["name"]] = float(a["percent"])
        except (KeyError, TypeError, ValueError):
            pass
    return out


def capsule(appid: int) -> str | None:
    """Маленька обкладинка гри зі Steam CDN (лише для справжніх appid)."""
    return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/capsule_184x69.jpg" if 0 < appid < 1 << 31 else None


def profile_url(steam_id: str) -> str:
    return f"https://steamcommunity.com/profiles/{steam_id}"
