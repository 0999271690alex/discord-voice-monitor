"""Steam Web API: прив'язані акаунти, що зараз грає людина, бібліотека з годинами.

Потрібен ключ STEAM_API_KEY (безкоштовно: https://steamcommunity.com/dev/apikey).
У профілі Steam людини «Інформація про ігри» має бути відкрита — інакше Steam не каже, у що вона грає.
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager

import httpx
import rustdata

KEY = os.getenv("STEAM_API_KEY", "").strip()
API = "https://api.steampowered.com"

SCHEMA = """
CREATE TABLE IF NOT EXISTS game_votes(guild_id INTEGER PRIMARY KEY, ts INTEGER);
CREATE TABLE IF NOT EXISTS steam_live(
    guild_id INTEGER, user_id INTEGER, steam_id TEXT, game_id INTEGER UNIQUE, seen INTEGER,
    PRIMARY KEY(guild_id,user_id,steam_id));
CREATE TABLE IF NOT EXISTS steam_links(
    guild_id INTEGER, user_id INTEGER, steam_id TEXT, linked_by INTEGER, ts INTEGER,
    persona TEXT, avatar TEXT, public INTEGER, library_ts INTEGER DEFAULT 0,
    PRIMARY KEY(guild_id, user_id, steam_id));
CREATE TABLE IF NOT EXISTS games(
    id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, appid INTEGER, name TEXT, start INTEGER, end INTEGER);
CREATE INDEX IF NOT EXISTS games_time ON games(guild_id, start);
CREATE INDEX IF NOT EXISTS games_user ON games(guild_id, user_id, start);
CREATE TABLE IF NOT EXISTS rust_servers(
    game_id INTEGER NOT NULL, start INTEGER NOT NULL, server TEXT NOT NULL, seen INTEGER NOT NULL,
    end INTEGER, PRIMARY KEY(game_id,start));
CREATE UNIQUE INDEX IF NOT EXISTS rust_open ON rust_servers(game_id) WHERE end IS NULL;
CREATE TABLE IF NOT EXISTS rust_labels(game_id INTEGER PRIMARY KEY, server TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rust_names(server TEXT PRIMARY KEY, name TEXT, checked INTEGER,
    map_name TEXT, online INTEGER, capacity INTEGER);
CREATE TRIGGER IF NOT EXISTS rust_finish AFTER UPDATE OF end ON games
WHEN NEW.appid=252490 AND NEW.end IS NOT NULL
BEGIN
    UPDATE rust_servers SET end=MAX(start,MIN(NEW.end,seen+180))
    WHERE game_id=NEW.id AND end IS NULL;
END;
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


@contextmanager
def _write(c):
    # Обидва процеси працюють у режимі autocommit. Не тримати замок під час HTTP.
    c.execute("SAVEPOINT steam_write")
    try:
        yield
    except BaseException:
        c.execute("ROLLBACK TO steam_write")
        raise
    finally:
        c.execute("RELEASE steam_write")


_ACCOUNT = "guild_id=? AND user_id=? AND steam_id=?"


def _close(c, key, now):
    c.execute("UPDATE games SET end=MAX(start,?) WHERE end IS NULL AND id IN "
              "(SELECT game_id FROM steam_live WHERE " + _ACCOUNT + ")", (now, *key))
    c.execute("DELETE FROM steam_live WHERE " + _ACCOUNT, key)


def unlink(c, key, now):
    with _write(c):
        c.execute("DELETE FROM steam_links WHERE " + _ACCOUNT, key)
        c.execute("DELETE FROM steam_library WHERE " + _ACCOUNT, key)
        _close(c, key, now)
        if not c.execute("SELECT 1 FROM steam_links WHERE guild_id=? AND user_id=?", key[:2]).fetchone():
            # Відкриті до переходу на steam_live сесії не мали Steam ID.
            c.execute("UPDATE games SET end=MAX(start,?) WHERE guild_id=? AND user_id=? AND end IS NULL",
                      (now, *key[:2]))


def save_library(c, key, linked, now, games):
    with _write(c):
        if not c.execute("UPDATE steam_links SET library_ts=? WHERE " + _ACCOUNT + " AND ts=?",
                         (now, *key, linked)).rowcount:
            return  # профіль відв’язали, поки тривав запит
        c.execute("DELETE FROM steam_library WHERE " + _ACCOUNT, key)
        c.executemany("INSERT INTO steam_library(guild_id,user_id,steam_id,appid,name,forever,two_weeks)"
                      " VALUES(?,?,?,?,?,?,?)",
                      [(*key, g["appid"], g["name"], g["forever"], g["two_weeks"]) for g in games or []])


def sync_games(c, links, info, now, boot_last, resume):
    """Спільний стан для бота і сайту. За трьох пропущених опитувань час зупиняється."""
    with _write(c):
        c.execute("UPDATE games SET end=MAX(start,?) WHERE end IS NULL AND id NOT IN "
                  "(SELECT game_id FROM steam_live)", (boot_last,))
        for gid, uid, sid, _, linked in links:
            key = gid, uid, sid
            p = info.get(sid)
            last = c.execute("SELECT g.appid,l.seen,g.id FROM steam_live l JOIN games g ON g.id=l.game_id "
                             "WHERE l.guild_id=? AND l.user_id=? AND l.steam_id=?", key).fetchone()
            if last and (now - last[1] > resume or (not p and now - last[1] >= 270)):
                _close(c, key, last[1])
                last = None
            if not p:
                continue
            if not c.execute("UPDATE steam_links SET persona=?,avatar=?,public=? WHERE " + _ACCOUNT + " AND ts=?",
                             (p["persona"], p["avatar"], int(p["public"]), *key, linked)).rowcount:
                continue
            app = p["appid"] if p["game"] else None
            if last and last[0] != app:
                _close(c, key, min(now, last[1] + 90))
                c.execute("UPDATE steam_ach SET forever=-1 WHERE steam_id=? AND appid=?", (sid, last[0]))
                last = None
            if app and not last:
                rid = c.execute("INSERT INTO games(guild_id,user_id,appid,name,start) VALUES(?,?,?,?,?)",
                                (gid, uid, app, p["game"], now)).lastrowid
                c.execute("INSERT INTO steam_live VALUES(?,?,?,?,?)", (*key, rid, now))
            elif app:
                c.execute("UPDATE steam_live SET seen=? WHERE " + _ACCOUNT, (now, *key))
            if app == rustdata.APPID:
                rustdata.observe(c, last[2] if last else rid, now, p.get("gameserverip"))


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
    """SteamID → {persona, avatar, public, appid, game, gameserverip} (до 100 за запит)."""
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
                "gameserverip": p.get("gameserverip") if str(appid) == str(rustdata.APPID) else None,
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


class RateLimited(Exception):
    pass


# Мітки магазину Steam (categories), що стосуються гри разом
CAT_MULTI, CAT_COOP, CAT_ONLINE_COOP, CAT_ONLINE_PVP, CAT_PVP, CAT_MMO, CAT_REMOTE = 1, 9, 38, 36, 49, 20, 44
CAT_LAN_COOP, CAT_LAN_PVP, CAT_SPLIT, CAT_SPLIT_PVP, CAT_SPLIT_COOP, CAT_CROSS = 48, 47, 24, 37, 39, 27


async def categories(appid: int, client: httpx.AsyncClient) -> list[int] | None:
    """Мітки гри з магазину Steam (без ключа). None — гри немає в магазині (знята з продажу, інструмент тощо).
    Магазин пускає ~200 запитів за 5 хв; на 429 — RateLimited."""
    r = await client.get("https://store.steampowered.com/api/appdetails",
                         params={"appids": appid, "filters": "categories"}, timeout=20)
    if r.status_code in (429, 403):
        raise RateLimited()
    r.raise_for_status()
    d = (r.json() or {}).get(str(appid)) or {}
    if not d.get("success"):
        return None
    data = d.get("data")
    if not isinstance(data, dict):   # гра без міток: Steam повертає порожній список замість об'єкта
        return []
    return [int(c["id"]) for c in data.get("categories") or [] if "id" in c]


def together_kind(cats: list[int]) -> str | None:
    """'coop' | 'pvp' | 'multi' | None (одиночна): як можна грати компанією по мережі."""
    s = set(cats)
    if s & {CAT_ONLINE_COOP, CAT_MMO}:
        return "coop"
    if CAT_ONLINE_PVP in s:
        return "pvp"
    local_only = s & {CAT_SPLIT, CAT_SPLIT_PVP, CAT_SPLIT_COOP} and not s & {CAT_CROSS, CAT_LAN_COOP, CAT_LAN_PVP}
    if s & {CAT_MULTI, CAT_COOP, CAT_PVP} and not local_only:
        return "coop" if CAT_COOP in s and CAT_PVP not in s else ("pvp" if CAT_PVP in s and CAT_COOP not in s else "multi")
    return None


def remote_together(cats: list[int]) -> bool:
    """Remote Play Together, і гра справді на кількох (а не одиночна з випадковою міткою)."""
    s = set(cats)
    return CAT_REMOTE in s and bool(s & {CAT_MULTI, CAT_COOP, CAT_PVP, CAT_SPLIT, CAT_SPLIT_COOP, CAT_SPLIT_PVP})


def capsule(appid: int) -> str | None:
    """Маленька обкладинка гри зі Steam CDN (лише для справжніх appid)."""
    return f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/capsule_184x69.jpg" if 0 < appid < 1 << 31 else None


def profile_url(steam_id: str) -> str:
    return f"https://steamcommunity.com/profiles/{steam_id}"
