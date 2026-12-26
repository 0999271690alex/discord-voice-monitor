"""Сервери Rust. Один запуск гри може містити кілька підключень і паузи."""
import ipaddress
from itertools import groupby
import re
import unicodedata

APPID = 252490
MAX_GAP = 180  # два опитування Steam


def endpoint(raw):
    """Лише зовнішні адреси з портом. Приватні адреси не зберігаємо."""
    if not isinstance(raw, str) or len(raw) > 64:
        return ""
    m = re.fullmatch(r"([0-9.]+|\[[0-9a-fA-F:]+\]):([0-9]{1,5})", raw)
    if not m or not 0 < int(m[2]) <= 65535:
        return ""
    try:
        ip = ipaddress.ip_address(m[1].strip("[]"))
    except ValueError:
        return ""
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        return ""
    host = str(ip) if ip.version == 4 else f"[{ip}]"
    return f"{host}:{int(m[2])}"


def observe(c, game_id, now, raw):
    """У межах транзакції steam.sync_games. Не переносимо сервер через збій Steam."""
    server = endpoint(raw)
    prev = c.execute("SELECT server,seen FROM rust_servers WHERE game_id=? AND end IS NULL",
                     (game_id,)).fetchone()
    if prev:
        if now < prev[1]:
            return
        if prev[0] == server and now - prev[1] <= MAX_GAP:
            c.execute("UPDATE rust_servers SET seen=? WHERE game_id=? AND end IS NULL", (now, game_id))
            return
        c.execute("UPDATE rust_servers SET end=? WHERE game_id=? AND end IS NULL",
                  (min(now, prev[1] + MAX_GAP), game_id))
        c.execute("DELETE FROM rust_servers WHERE game_id=? AND start=? AND end=?", (game_id, now, now))
    if server:
        c.execute("INSERT INTO rust_servers(game_id,start,server,seen) VALUES(?,?,?,?)",
                  (game_id, now, server, now))


def assign(c, gid, uid, game_id, label):
    """Позначити власний завершений запуск без даних Steam. Порожня назва знімає позначку."""
    if not isinstance(label, str) or not isinstance(game_id, int) or not 0 < game_id < 2**63:
        return False
    label = label.strip()
    if len(label) > 80 or any(ch in "<>" or unicodedata.category(ch)[0] == "C" for ch in label):
        return False
    # Перевірка прав і запис одним запитом, без окремого читання перед зміною.
    own = """SELECT id FROM games WHERE id=? AND guild_id=? AND user_id=? AND appid=?
             AND end IS NOT NULL AND NOT EXISTS(SELECT 1 FROM rust_servers WHERE game_id=games.id)"""
    key = (game_id, gid, uid, APPID)
    if not label:
        return bool(c.execute("DELETE FROM rust_labels WHERE game_id IN (" + own + ")", key).rowcount)
    return bool(c.execute("INSERT OR REPLACE INTO rust_labels(game_id,server) SELECT id,? FROM (" + own + ")",
                          (label, *key)).rowcount)


def rows(c, gid, since, now):
    """Поділити запуск на відрізки без дублів. Прогалини не приписуємо відомому серверу."""
    data = c.execute("""
        SELECT g.id,g.user_id,g.start,g.end,m.server,l.seen,s.start,s.end,s.server,s.seen
        FROM games g LEFT JOIN rust_labels m ON m.game_id=g.id
        LEFT JOIN steam_live l ON l.game_id=g.id
        LEFT JOIN rust_servers s ON s.game_id=g.id
        WHERE g.guild_id=? AND g.appid=? AND g.start<=? AND (g.end IS NULL OR g.end>?)
        ORDER BY g.id DESC,s.start""", (gid, APPID, now, since))
    result = []
    for game_id, group in groupby(data, key=lambda r: r[0]):
        spans = list(group)
        _, uid, start, end, label, seen = spans[0][:6]
        assignable = end is not None and spans[0][6] is None
        live = end is None and seen is not None and now - seen <= MAX_GAP
        base = dict(game_id=game_id, user_id=uid, game_start=start, game_end=end,
                    manual=bool(label), assignable=assignable)
        cursor = max(since, start)
        stop = min(end, now) if end is not None else now
        for row in spans:
            a, b, server, last = row[6:]
            if a is None:
                break
            if cursor < min(a, stop):
                result.append(dict(base, start=cursor, end=min(a, stop), server="", live=False))
            cursor = max(a, cursor)
            until = min(stop, b if b is not None else last + MAX_GAP)
            on = live and b is None and until == now
            if until > cursor or (on and until == cursor):
                result.append(dict(base, start=cursor, end=until, server=server, live=on))
            cursor = max(cursor, until)
        if cursor < stop or (live and spans[-1][7] is not None) or (live and spans[0][6] is None):
            result.append(dict(base, start=cursor, end=stop, server=label or "", live=live))
    return result
