"""World of Tanks (Wargaming API): гравець за ніком, загальна статистика, статистика по танках.

Потрібен ключ WG_APP_ID (безкоштовно: https://developers.wargaming.net → My Applications → Add application,
тип «Server»). Сервер — WG_REGION: eu (за замовчуванням), na, asia.
Wargaming не каже, чи людина грає зараз, — бот раз на 20 хв запам'ятовує лічильники й рахує різницю.
"""
from __future__ import annotations

import os
import re

import httpx

APP_ID = os.getenv("WG_APP_ID", "").strip()
REGION = os.getenv("WG_REGION", "eu").strip().lower() or "eu"
HOSTS = {"eu": "api.worldoftanks.eu", "na": "api.worldoftanks.com", "com": "api.worldoftanks.com",
         "asia": "api.worldoftanks.asia"}
PROFILE = {"eu": "https://worldoftanks.eu/uk/community/accounts/{id}-{nick}/",
           "na": "https://worldoftanks.com/en/community/accounts/{id}-{nick}/",
           "com": "https://worldoftanks.com/en/community/accounts/{id}-{nick}/",
           "asia": "https://worldoftanks.asia/en/community/accounts/{id}-{nick}/"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS wot_links(
    guild_id INTEGER, user_id INTEGER, account_id INTEGER, nickname TEXT, region TEXT,
    linked_by INTEGER, ts INTEGER, PRIMARY KEY(guild_id, user_id, account_id));
CREATE TABLE IF NOT EXISTS wot_snap(
    account_id INTEGER, ts INTEGER, battles INTEGER, wins INTEGER, damage INTEGER, frags INTEGER,
    survived INTEGER, xp INTEGER, spotted INTEGER, rating INTEGER, last_battle INTEGER,
    PRIMARY KEY(account_id, ts));
CREATE TABLE IF NOT EXISTS wot_tank_snap(
    account_id INTEGER, tank_id INTEGER, ts INTEGER, battles INTEGER, wins INTEGER,
    PRIMARY KEY(account_id, tank_id, ts));
CREATE TABLE IF NOT EXISTS wot_vehicles(tank_id INTEGER PRIMARY KEY, name TEXT, tier INTEGER, type TEXT, icon TEXT);
"""

NICK = re.compile(r"^[A-Za-z0-9_]{3,24}$")
URL_ID = re.compile(r"/accounts/(\d+)")
TYPES = {"heavyTank": "ТТ", "mediumTank": "СТ", "lightTank": "ЛТ", "AT-SPG": "ПТ", "SPG": "САУ"}
ROMAN = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI"]


class WotError(Exception):
    pass


def base() -> str:
    return f"https://{HOSTS.get(REGION, HOSTS['eu'])}/wot"


async def _get(client: httpx.AsyncClient, path: str, **params) -> dict:
    r = await client.get(base() + path, params={"application_id": APP_ID, **params}, timeout=20)
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "ok":
        err = data.get("error", {})
        raise WotError(f"{err.get('message', 'помилка')} ({err.get('field') or ''})")
    return data


async def find(text: str, client: httpx.AsyncClient) -> tuple[int, str] | None:
    """Нік або посилання на профіль → (account_id, нік)."""
    text = text.strip()
    m = URL_ID.search(text)
    if m:
        acc = int(m.group(1))
        data = (await _get(client, "/account/info/", account_id=acc, fields="nickname"))["data"].get(str(acc))
        return (acc, data["nickname"]) if data else None
    if not NICK.match(text):
        return None
    for p in (await _get(client, "/account/list/", search=text, type="exact"))["data"] or []:
        return p["account_id"], p["nickname"]
    return None


async def accounts(ids: list[int], client: httpx.AsyncClient) -> dict[int, dict]:
    """account_id → загальна статистика (лічильники «за весь час»)."""
    out: dict[int, dict] = {}
    fields = ("nickname,global_rating,last_battle_time,statistics.all.battles,statistics.all.wins,"
              "statistics.all.damage_dealt,statistics.all.frags,statistics.all.survived_battles,"
              "statistics.all.xp,statistics.all.spotted")
    for i in range(0, len(ids), 100):
        data = (await _get(client, "/account/info/", account_id=",".join(map(str, ids[i:i + 100])), fields=fields))["data"]
        for k, v in (data or {}).items():
            if not v:
                continue
            a = v["statistics"]["all"]
            out[int(k)] = {"nickname": v["nickname"], "rating": v.get("global_rating") or 0,
                           "last_battle": v.get("last_battle_time") or 0,
                           "battles": a["battles"], "wins": a["wins"], "damage": a["damage_dealt"],
                           "frags": a["frags"], "survived": a["survived_battles"], "xp": a["xp"], "spotted": a["spotted"]}
    return out


async def tanks(acc: int, client: httpx.AsyncClient) -> dict[int, tuple[int, int]]:
    """tank_id → (боїв, перемог) за весь час."""
    data = (await _get(client, "/account/tanks/", account_id=acc, fields="tank_id,statistics"))["data"].get(str(acc)) or []
    return {t["tank_id"]: (t["statistics"]["battles"], t["statistics"]["wins"]) for t in data}


async def vehicles(ids: list[int], client: httpx.AsyncClient) -> dict[int, dict]:
    """tank_id → назва, рівень, тип, іконка (з енциклопедії)."""
    out: dict[int, dict] = {}
    for i in range(0, len(ids), 100):
        data = (await _get(client, "/encyclopedia/vehicles/", tank_id=",".join(map(str, ids[i:i + 100])),
                           fields="name,tier,type,images.small_icon"))["data"]
        for k, v in (data or {}).items():
            if v:
                out[int(k)] = {"name": v["name"], "tier": v["tier"], "type": v["type"],
                               "icon": (v.get("images") or {}).get("small_icon", "")}
    return out


def profile_url(acc: int, nick: str, region: str | None = None) -> str:
    return PROFILE.get(region or REGION, PROFILE["eu"]).format(id=acc, nick=nick)


def tank_label(v: dict | None, tank_id: int) -> str:
    if not v:
        return f"танк #{tank_id}"
    return f"{v['name']} ({ROMAN[v['tier']] if 0 < v['tier'] < len(ROMAN) else v['tier']} · {TYPES.get(v['type'], v['type'])})"
