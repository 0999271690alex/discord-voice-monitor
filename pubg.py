"""PUBG (офіційний API, https://developer.pubg.com): гравець за ніком, статистика за весь час і рейтинг сезону.

Потрібен ключ PUBG_API_KEY (безкоштовно: developer.pubg.com → Get your own API key). Ліміт — 10 запитів на хвилину,
тому бот опитує гравців рідко й по черзі. Як і з танками, бот запам'ятовує лічильники й рахує різницю за тиждень.
"""
from __future__ import annotations

import calendar
import os
import re
import time

import httpx

KEY = os.getenv("PUBG_API_KEY", "").strip()
SHARD = os.getenv("PUBG_PLATFORM", "steam").strip() or "steam"
API = "https://api.pubg.com"
MODES = ("solo", "solo-fpp", "duo", "duo-fpp", "squad", "squad-fpp")
FIELDS = ("rounds", "wins", "top10", "kills", "damage", "headshots", "assists", "revives", "dbnos", "longest", "survived")

SCHEMA = """
CREATE TABLE IF NOT EXISTS pubg_links(
    guild_id INTEGER, user_id INTEGER, account_id TEXT, name TEXT, linked_by INTEGER, ts INTEGER,
    PRIMARY KEY(guild_id, user_id, account_id));
CREATE TABLE IF NOT EXISTS pubg_snap(
    account_id TEXT, ts INTEGER, rounds INTEGER, wins INTEGER, top10 INTEGER, kills INTEGER, damage REAL,
    headshots INTEGER, assists INTEGER, revives INTEGER, dbnos INTEGER, longest REAL, survived REAL,
    PRIMARY KEY(account_id, ts));
CREATE TABLE IF NOT EXISTS pubg_matches(
    match_id TEXT, account_id TEXT, ts INTEGER, mode TEXT, map TEXT, place INTEGER, teams INTEGER,
    kills INTEGER, damage REAL, survived REAL, mates TEXT,
    PRIMARY KEY(match_id, account_id));
CREATE INDEX IF NOT EXISTS pubg_matches_acc ON pubg_matches(account_id, ts);
CREATE TABLE IF NOT EXISTS pubg_details(
    match_id TEXT, account_id TEXT, roster TEXT, team_rank INTEGER, duration INTEGER,
    team TEXT, revives INTEGER, weapons TEXT, PRIMARY KEY(match_id, account_id));
CREATE TABLE IF NOT EXISTS pubg_health(
    account_id TEXT PRIMARY KEY, attempted INTEGER, last_ok INTEGER, status TEXT, pending INTEGER);
CREATE TABLE IF NOT EXISTS pubg_match_sync(
    match_id TEXT PRIMARY KEY, state TEXT, attempts INTEGER, retry_at INTEGER);
"""

NICK = re.compile(r"^[A-Za-z0-9_-]{3,24}$")


class PubgError(Exception):
    pass


_season: tuple[float, str] | None = None


async def _get(client: httpx.AsyncClient, path: str, **params) -> dict:
    r = await client.get(f"{API}/shards/{SHARD}{path}", params=params, timeout=20,
                         headers={"Authorization": f"Bearer {KEY}", "Accept": "application/vnd.api+json"})
    if r.status_code == 404:
        return {}
    if r.status_code == 401:
        raise PubgError("PUBG не прийняв ключ (PUBG_API_KEY)")
    if r.status_code == 429:
        raise PubgError("забагато запитів до PUBG — спробуй за хвилину")
    r.raise_for_status()
    return r.json()


async def find(name: str, client: httpx.AsyncClient) -> tuple[str, str] | None:
    """Нік (з урахуванням регістру, як у грі) → (account_id, нік)."""
    name = name.strip()
    if not NICK.match(name):
        return None
    data = (await _get(client, "/players", **{"filter[playerNames]": name})).get("data") or []
    return (data[0]["id"], data[0]["attributes"]["name"]) if data else None


async def lifetime(account_id: str, client: httpx.AsyncClient) -> dict | None:
    """Сума по всіх режимах за весь час (longest — максимум)."""
    data = (await _get(client, f"/players/{account_id}/seasons/lifetime")).get("data")
    if not data:
        return None
    out = dict.fromkeys(FIELDS, 0)
    for mode in MODES:
        m = (data["attributes"].get("gameModeStats") or {}).get(mode) or {}
        out["rounds"] += m.get("roundsPlayed", 0)
        out["wins"] += m.get("wins", 0)
        out["top10"] += m.get("top10s", 0)
        out["kills"] += m.get("kills", 0)
        out["damage"] += m.get("damageDealt", 0)
        out["headshots"] += m.get("headshotKills", 0)
        out["assists"] += m.get("assists", 0)
        out["revives"] += m.get("revives", 0)
        out["dbnos"] += m.get("dBNOs", 0)
        out["survived"] += m.get("timeSurvived", 0)
        out["longest"] = max(out["longest"], m.get("longestKill", 0))
    return out


async def current_season(client: httpx.AsyncClient) -> str | None:
    global _season
    if _season and time.time() - _season[0] < 6 * 3600:
        return _season[1]
    for s in (await _get(client, "/seasons")).get("data") or []:
        if s["attributes"].get("isCurrentSeason"):
            _season = (time.time(), s["id"])
            return s["id"]
    return None


async def ranked(account_id: str, client: httpx.AsyncClient) -> dict | None:
    """Рейтинг поточного сезону (squad / squad-fpp): ранг, очки, матчі, KDA."""
    season = await current_season(client)
    if not season:
        return None
    data = (await _get(client, f"/players/{account_id}/seasons/{season}/ranked")).get("data")
    stats = ((data or {}).get("attributes") or {}).get("rankedGameModeStats") or {}
    best = max(stats.values(), key=lambda m: m.get("roundsPlayed", 0), default=None)
    if not best or not best.get("roundsPlayed"):
        return None
    tier = best.get("currentTier") or {}
    return {"tier": f"{tier.get('tier', '')} {tier.get('subTier', '')}".strip(), "points": best.get("currentRankPoint", 0),
            "rounds": best.get("roundsPlayed", 0), "wins": best.get("wins", 0), "kda": best.get("kda", 0)}


def profile_url(name: str) -> str:
    return f"https://pubg.op.gg/user/{name}"


async def recent_match_ids(account_ids: list[str], client: httpx.AsyncClient) -> dict[str, list[str]]:
    """Останні матчі гравців (за 14 днів, найновіші першими) — до 10 акаунтів одним запитом."""
    out: dict[str, list[str]] = {}
    for i in range(0, len(account_ids), 10):
        data = (await _get(client, "/players", **{"filter[playerIds]": ",".join(account_ids[i:i + 10])})).get("data") or []
        for p in data:
            matches = ((p.get("relationships") or {}).get("matches") or {}).get("data")
            if isinstance(matches, list):
                out[p["id"]] = [m["id"] for m in matches]
    return out


async def match(match_id: str, client: httpx.AsyncClient) -> dict | None:
    """Матч (ендпоінт без ключа й без ліміту) → {ts, mode, map, teams, players: {account_id: {...}}}.
    None — не звичайна гра (кастомка, TDM, тренування), такі не рахуємо."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", match_id):
        raise PubgError("Невідомий формат матчу")
    r = await client.get(f"{API}/shards/{SHARD}/matches/{match_id}", timeout=30,
                         headers={"Accept": "application/vnd.api+json"})
    r.raise_for_status()
    j = r.json()
    at = j["data"]["attributes"]
    if at.get("isCustomMatch") or at["matchType"] not in ("official", "competitive") or at["gameMode"] not in MODES:
        return None
    inc = j.get("included") or []
    parts = {x["id"]: x["attributes"]["stats"] for x in inc if x["type"] == "participant"}
    rosters = [x for x in inc if x["type"] == "roster"]
    assets = {a["id"] for a in j["data"].get("relationships", {}).get("assets", {}).get("data", [])}
    telemetry = next((x["attributes"].get("URL") for x in inc
                      if x["type"] == "asset" and x["id"] in assets and x["attributes"].get("name") == "telemetry"), None)
    players = {}
    for ro in rosters:
        team = [parts[p["id"]] for p in ro["relationships"]["participants"]["data"]]
        public = [{"name": m["name"], "place": m.get("winPlace") or 0, "kills": m.get("kills", 0),
                   "damage": m.get("damageDealt", 0), "survived": m.get("timeSurvived", 0),
                   "revives": m.get("revives")} for m in team]
        for st in team:
            players[st["playerId"]] = {
                "place": st.get("winPlace") or 0, "roster": ro["id"], "team": public,
                "team_rank": ro["attributes"]["stats"].get("rank") or None, "revives": st.get("revives"),
                "kills": st.get("kills", 0), "damage": st.get("damageDealt", 0), "survived": st.get("timeSurvived", 0),
                "mates": [m["name"] for m in team if m["playerId"] != st["playerId"]]}
    ts = calendar.timegm(time.strptime(at["createdAt"], "%Y-%m-%dT%H:%M:%SZ"))
    return {"ts": ts, "mode": at["gameMode"], "map": at.get("mapName", ""), "teams": len(rosters),
            "players": players, "duration": at.get("duration"), "telemetry": telemetry}
