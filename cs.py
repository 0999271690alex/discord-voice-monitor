"""Counter-Strike 2: статистика зі Steam (ключ той самий, STEAM_API_KEY) і FACEIT (FACEIT_API_KEY).

Steam: вбивства, смерті, хедшоти, матчі й перемоги за весь час — якщо в профілі відкрита «Інформація про ігри».
FACEIT: ELO, рівень, матчі, вінрейт, K/D, HS% — акаунт знаходиться сам за прив'язаним Steam.
Ключ FACEIT — безкоштовно: https://developers.faceit.com → App Studio → створити застосунок → API Keys → Server side.
"""
from __future__ import annotations

import os

import httpx

import steam

APPID = 730
FACEIT_KEY = os.getenv("FACEIT_API_KEY", "").strip()
FACEIT_API = "https://open.faceit.com/data/v4"

SCHEMA = """
CREATE TABLE IF NOT EXISTS cs_snap(
    steam_id TEXT, ts INTEGER, kills INTEGER, deaths INTEGER, headshots INTEGER, matches INTEGER, matches_won INTEGER,
    rounds INTEGER, rounds_won INTEGER, mvps INTEGER, damage INTEGER, PRIMARY KEY(steam_id, ts));
CREATE TABLE IF NOT EXISTS faceit_snap(
    steam_id TEXT, ts INTEGER, player_id TEXT, nickname TEXT, elo INTEGER, level INTEGER, matches INTEGER,
    wins INTEGER, kd REAL, hs INTEGER, PRIMARY KEY(steam_id, ts));
"""
STEAM_FIELDS = ("kills", "deaths", "headshots", "matches", "matches_won", "rounds", "rounds_won", "mvps", "damage")


class CsError(Exception):
    pass


async def steam_stats(steam_id: str, client: httpx.AsyncClient) -> dict | None:
    """Лічильники CS за весь час. None — профіль закритий або CS немає."""
    r = await client.get(f"{steam.API}/ISteamUserStats/GetUserStatsForGame/v2/",
                         params={"key": steam.KEY, "steamid": steam_id, "appid": APPID}, timeout=20)
    if r.status_code in (400, 403, 500):
        return None
    r.raise_for_status()
    st = {s["name"]: s["value"] for s in (r.json().get("playerstats") or {}).get("stats") or []}
    if not st:
        return None
    return {"kills": st.get("total_kills", 0), "deaths": st.get("total_deaths", 0),
            "headshots": st.get("total_kills_headshot", 0), "matches": st.get("total_matches_played", 0),
            "matches_won": st.get("total_matches_won", 0), "rounds": st.get("total_rounds_played", 0),
            "rounds_won": st.get("total_wins", 0), "mvps": st.get("total_mvps", 0), "damage": st.get("total_damage_done", 0)}


async def _faceit(client: httpx.AsyncClient, path: str, **params) -> dict | None:
    r = await client.get(FACEIT_API + path, params=params, timeout=20, headers={"Authorization": f"Bearer {FACEIT_KEY}"})
    if r.status_code == 404:
        return None
    if r.status_code in (401, 403):
        raise CsError("FACEIT не прийняв ключ (FACEIT_API_KEY)")
    r.raise_for_status()
    return r.json()


def _num(v, cast=float):
    try:
        return cast(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return cast(0)


async def faceit(steam_id: str, client: httpx.AsyncClient) -> dict | None:
    """FACEIT-акаунт за SteamID: ELO, рівень і статистика CS2 за весь час. None — акаунта немає."""
    p = await _faceit(client, "/players", game="cs2", game_player_id=steam_id)
    if not p or "cs2" not in (p.get("games") or {}):
        return None
    g = p["games"]["cs2"]
    life = ((await _faceit(client, f"/players/{p['player_id']}/stats/cs2")) or {}).get("lifetime") or {}
    return {"player_id": p["player_id"], "nickname": p.get("nickname", ""), "elo": _num(g.get("faceit_elo"), int),
            "level": _num(g.get("skill_level"), int), "matches": _num(life.get("Matches"), int),
            "wins": _num(life.get("Wins"), int), "kd": _num(life.get("Average K/D Ratio")),
            "hs": _num(life.get("Average Headshots %"), int)}


def faceit_url(nickname: str) -> str:
    return f"https://www.faceit.com/uk/players/{nickname}"


LEVEL_EMOJI = {1: "⚪", 2: "🟢", 3: "🟢", 4: "🟡", 5: "🟡", 6: "🟡", 7: "🟡", 8: "🟠", 9: "🟠", 10: "🔴"}
