"""Загальні лічильники Rust зі Steam. Прив’язувати їх до окремого сервера не можна."""
from collections import defaultdict
import logging

import httpx

import steam
from rustdata import APPID

log = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS rust_snap(
    steam_id TEXT NOT NULL, ts INTEGER NOT NULL, ok INTEGER NOT NULL,
    kills INTEGER, deaths INTEGER, headshots INTEGER, shots INTEGER, hits INTEGER,
    wood INTEGER, stones INTEGER, metal INTEGER, scientists INTEGER, cloth INTEGER,
    leather INTEGER, scrap INTEGER, animals INTEGER,
    PRIMARY KEY(steam_id, ts));
CREATE INDEX IF NOT EXISTS rust_snap_time ON rust_snap(ts);
"""
SOURCE = dict(kills="kill_player", deaths="deaths", headshots="headshot",
              shots="bullet_fired", hits="bullet_hit_player", wood="harvested_wood",
              stones="harvested_stones", metal="acquired_metal.ore", scientists="kill_scientist",
              cloth="harvested_cloth", leather="harvested_leather", scrap="acquired_scrap")
ANIMALS = ("kill_bear", "kill_boar", "kill_stag", "kill_wolf")
FIELDS = (*SOURCE, "animals")
COLUMNS = ",".join(FIELDS)
MARKS = ",".join("?" for _ in FIELDS)
POLL = 1800


def _links(c, gid=None):
    # В історії запусків немає Steam ID. Не вгадуємо його для людей з кількома профілями.
    return c.execute("""
        SELECT l.guild_id,l.user_id,l.steam_id,l.ts FROM steam_links l
        WHERE (? IS NULL OR l.guild_id=?) AND (
          EXISTS (SELECT 1 FROM steam_library b WHERE b.guild_id=l.guild_id AND b.user_id=l.user_id
                  AND b.steam_id=l.steam_id AND b.appid=?)
          OR EXISTS (SELECT 1 FROM steam_live v JOIN games g ON g.id=v.game_id
                     WHERE v.guild_id=l.guild_id AND v.user_id=l.user_id AND v.steam_id=l.steam_id
                     AND g.appid=?)
          OR EXISTS (SELECT 1 FROM rust_snap s WHERE s.steam_id=l.steam_id AND s.ts>=l.ts AND s.ok=1)
          OR ((SELECT COUNT(*) FROM steam_links x WHERE x.guild_id=l.guild_id AND x.user_id=l.user_id)=1
              AND EXISTS (SELECT 1 FROM games g WHERE g.guild_id=l.guild_id AND g.user_id=l.user_id
                          AND g.start>=l.ts AND g.appid=?)))
        ORDER BY l.user_id,l.steam_id""", (gid, gid, APPID, APPID, APPID)).fetchall()


def _parse(data):
    stats = {}
    for row in data["playerstats"]["stats"]:
        value = row.get("value")
        if type(value) is int and 0 <= value < 2**32:
            stats[row["name"]] = value
    values = [stats.get(key) for key in SOURCE.values()]
    values.append(sum(stats[key] for key in ANIMALS) if all(key in stats for key in ANIMALS) else None)
    return tuple(values) if any(v is not None for v in values) else None


async def sync(c, client, now):
    c.execute("DELETE FROM rust_snap WHERE ts<?", (now - 32 * 86400,))
    owners = defaultdict(list)
    for gid, uid, sid, linked in _links(c):
        owners[sid].append((gid, uid, sid, linked))
    for sid, links in owners.items():
        try:
            data = await steam._get(client, "/ISteamUserStats/GetUserStatsForGame/v2/",
                                    steamid=sid, appid=APPID)
            values = _parse(data)
        except (steam.SteamError, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as e:
            log.warning("Rust: статистика Steam недоступна (%s)", type(e).__name__)
            values = None
        # Поки чекали на Steam, користувач міг відв’язати профіль.
        for key in links:
            saved = c.execute(f"""INSERT OR REPLACE INTO rust_snap(steam_id,ts,ok,{COLUMNS})
                SELECT steam_id,?,?,{MARKS} FROM steam_links
                WHERE guild_id=? AND user_id=? AND steam_id=? AND ts=?""",
                              (now, int(bool(values)), *(values or (None,) * len(FIELDS)), *key))
            if saved.rowcount:
                break


def _sample(c, sid, linked, since, now):
    data = c.execute(f"""SELECT steam_id,ts,ok,{COLUMNS} FROM rust_snap WHERE steam_id=? AND ts BETWEEN ? AND ?
                        ORDER BY ts DESC""", (sid, max(linked, since), now))
    first = last = None
    stale = False
    for row in data:
        if not row[2]:
            if last is None:
                stale = True
            continue
        if last is None:
            first = last = row
            if not since:
                break
        # При скиданні лічильників починаємо новий період з першого відомого значення.
        if any(a > b for a, b in zip(row[3:], first[3:]) if a is not None and b is not None):
            break
        first = row
    if last is None:
        return None, None, stale, (None,) * len(FIELDS)
    stale |= now - last[1] > 75 * 60
    if not since:
        return None, last[1], stale, last[3:]
    delta = tuple(b-a if first[1] < last[1] and a is not None and b is not None and b >= a else None
                  for a, b in zip(first[3:], last[3:]))
    return first[1], last[1], stale, delta


def rows(c, gid, since, now):
    players = defaultdict(list)
    for _, uid, sid, linked in _links(c, gid):
        players[uid].append(_sample(c, sid, linked, since, now))
    result = []
    for uid, accounts in players.items():
        start = min((a for a, _, _, _ in accounts if a is not None), default=None)
        updated = max((b for _, b, _, _ in accounts if b is not None), default=None)
        stale = any(s for _, _, s, _ in accounts)
        partial = any(b is None or (since and (a == b or a > since + POLL))
                      or None in values for a, b, _, values in accounts)
        totals = {}
        for field, group in zip(FIELDS, zip(*(v for _, _, _, v in accounts))):
            totals[field] = sum(group) if None not in group else None
        result.append(dict(user_id=uid, values=totals, start=start, updated=updated,
                           partial=partial, stale=stale))
    return result
