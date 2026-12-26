"""Публічний каталог Steam. Не підключаємося до адрес ігрових серверів."""
import httpx

import rustdata
import steam


def display(c, server):
    row = c.execute("SELECT name FROM rust_names WHERE server=?", (server,)).fetchone()
    return row[0] if row and row[0] else server


def status(c, server, now):
    row = c.execute("SELECT map_name,online,capacity FROM rust_names WHERE server=? AND checked>=?",
                    (server, now - 600)).fetchone()
    if not row:
        return ""
    world, online, capacity = row
    parts = [f"Карта · {world}"] if world else []
    if online is not None and capacity:
        parts.append(f"Онлайн на сервері {online}/{capacity}")
    return " · ".join(parts)


async def lookup(client, server):
    data = await steam._get(client, "/IGameServersService/GetServerList/v1/",
                            filter=rf"\appid\252490\gameaddr\{server}", limit=5)
    for item in data["response"].get("servers") or ():
        host = item["addr"].rsplit(":", 1)[0]
        if item["appid"] != rustdata.APPID or f"{host}:{item['gameport']}" != server:
            continue
        name = " ".join((item.get("name") or "").split())[:120]
        world = " ".join((item.get("map") or "").split())[:60]
        online, capacity = item.get("players"), item.get("max_players")
        if not (isinstance(online, int) and isinstance(capacity, int) and 0 <= online <= capacity):
            online = capacity = None
        return name, world, online, capacity
    return "", "", None, None


async def refresh(c, client, now):
    pending = c.execute("""SELECT DISTINCT s.server FROM rust_servers s LEFT JOIN rust_names n USING(server)
                           WHERE s.end IS NULL AND s.seen>=? AND (n.checked IS NULL OR n.checked<=?)
                           ORDER BY n.checked LIMIT 3""", (now - 180, now - 300)).fetchall()
    for (server,) in pending:
        if not rustdata.endpoint(server):
            continue
        try:
            name, world, online, capacity = await lookup(client, server)
        except (httpx.HTTPError, steam.SteamError, ValueError, KeyError, TypeError, AttributeError):
            name, world, online, capacity = "", "", None, None
        c.execute("""INSERT INTO rust_names(server,name,checked,map_name,online,capacity) VALUES(?,?,?,?,?,?)
                     ON CONFLICT(server) DO UPDATE SET name=COALESCE(NULLIF(excluded.name,''),name),
                     checked=excluded.checked,map_name=excluded.map_name,online=excluded.online,
                     capacity=excluded.capacity""", (server, name, now, world, online, capacity))
