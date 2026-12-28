"""Знімок активності для огляду сервера. Усі дані читаємо з локальної БД."""
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
import sqlite3


def _memory(c, gid, now, tz):
    today = datetime.fromtimestamp(now, tz).date()
    if today.month == 2 and today.day == 29:
        return None
    day = today.replace(year=today.year - 1)
    lo = int(datetime.combine(day, time.min, tz).timestamp())
    hi = int(datetime.combine(day + timedelta(days=1), time.min, tz).timestamp())
    channels = defaultdict(list)
    for uid, channel, start, end in c.execute(
        "SELECT user_id,channel_id,start,end FROM sessions "
        "WHERE guild_id=? AND start<? AND end>?", (gid, hi, lo)
    ):
        if start < end:
            channels[channel].extend([(max(lo, start), uid, 1), (min(hi, end), uid, -1)])

    # Рахуємо один раз кожну секунду, коли разом були хоча б дві різні людини.
    best = None
    for channel, changes in channels.items():
        active = Counter()
        users = set()
        prev = lo
        seconds = peak = 0
        for ts, uid, delta in sorted(changes):
            if ts > prev and len(active) >= 2:
                users.update(active)
                seconds += ts - prev
                peak = max(peak, len(active))
            active[uid] += delta
            if not active[uid]:
                del active[uid]
            prev = ts
        if seconds and (not best or (seconds, peak) > (best["seconds"], best["peak"])):
            best = dict(date=day, users=sorted(users), channel_id=channel, seconds=seconds, peak=peak)
    return best


def snapshot(c: sqlite3.Connection, gid: int, now: int) -> dict:
    import bot as core

    playing = {}
    for uid, name in c.execute(
        "SELECT l.user_id,g.name FROM steam_live l JOIN games g ON g.id=l.game_id "
        "AND g.guild_id=l.guild_id AND g.user_id=l.user_id WHERE l.guild_id=? "
        "AND l.seen>? AND g.end IS NULL ORDER BY g.start", (gid, now - 270)
    ):
        playing[uid] = name
    online = [
        dict(uid=uid, channel_id=channel, start=start, game=playing.get(uid, ""))
        for uid, channel, start in c.execute(
            "SELECT user_id,channel_id,start FROM sessions WHERE guild_id=? "
            "AND end IS NULL AND start<=? ORDER BY start", (gid, now)
        )
    ]
    events = [
        dict(uid=uid, ts=ts, kind="voice", title="заходить у голосовий канал", detail="", channel_id=channel)
        for uid, channel, ts in c.execute(
            "SELECT user_id,channel_id,ts FROM events WHERE guild_id=? AND kind='join' "
            "AND ts<=? ORDER BY ts DESC,id DESC LIMIT 10", (gid, now)
        )
    ]
    events.extend(
        dict(uid=uid, ts=ts, kind="game", title="запускає", detail=name, appid=appid)
        for uid, appid, name, ts in c.execute(
            "SELECT user_id,appid,name,start FROM games WHERE guild_id=? AND start<=? "
            "ORDER BY start DESC,id DESC LIMIT 10", (gid, now)
        )
    )
    public = {k: a.name for k, a in core.ACH_BY_KEY.items() if not a.secret and not a.kino}
    awards = []
    if public:
        keys = ",".join("?" for _ in public)
        for uid, key, ts in c.execute(
            "SELECT user_id,key,ts FROM achievements WHERE guild_id=? AND fake=0 "
            f"AND ts<=? AND key IN ({keys}) ORDER BY ts DESC LIMIT 10", (gid, now, *public)
        ):
            awards.append(dict(uid=uid, ts=ts, kind="achievement", title="отримує досягнення", detail=public[key]))
    for uid, key, value, ts in c.execute(
        "SELECT user_id,key,value,ts FROM records WHERE guild_id=? AND user_id IS NOT NULL AND ts<=?",
        (gid, now)
    ):
        if key in core.RECORD_INFO:
            name, fmt, threshold = core.RECORD_INFO[key]
            if value >= threshold:
                awards.append(dict(uid=uid, ts=ts, kind="achievement", title="тримає рекорд",
                                   detail=f"{name} · {fmt(int(value))}"))
    events.extend(sorted(awards, key=lambda e: -e["ts"])[:10])
    events.sort(key=lambda e: -e["ts"])
    return dict(events=events, online=online, memory=_memory(c, gid, now, core.TZ))
