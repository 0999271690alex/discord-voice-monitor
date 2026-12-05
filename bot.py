"""Voice monitor: журнал і статистика голосових каналів Discord.

Пише кожну подію (вхід, вихід, перехід, мікрофон, звук, стрім, камера, дії модераторів)
у лог-канал і в SQLite, а з бази рахує статистику: хто скільки сидить, коли, де.
Хто кого заглушив / викинув / перекинув — бот дізнається з журналу аудиту сервера.
"""

import asyncio
import datetime as dt
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

log = logging.getLogger("voicemon")
BASE = os.path.dirname(os.path.abspath(__file__))


# ─── Налаштування ────────────────────────────────────────────────────────────

def _load_env(path: str) -> None:
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env(os.path.join(BASE, ".env"))

TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE, "data", "voice.db"))
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Kyiv"))
SUMMARY_HOUR = int(os.getenv("SUMMARY_HOUR", "10"))   # понеділок о цій годині — тижневий підсумок
LOG_FLUSH = 2                                          # с: події за цей час летять одним повідомленням
ACCENT = 0x5865F2

PERIODS = [
    app_commands.Choice(name="сьогодні (24 год)", value=1),
    app_commands.Choice(name="тиждень", value=7),
    app_commands.Choice(name="місяць", value=30),
    app_commands.Choice(name="весь час", value=0),
]
PERIOD_NAME = {1: "за 24 години", 7: "за тиждень", 30: "за місяць", 0: "за весь час"}
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
MOD_KINDS = ("kick", "move", "server_mute", "server_deaf")
# Події, які пишуться в базу (статистика, /history), але не в лог-канал. LOG_MIC=1 — писати й їх.
QUIET_KINDS = () if os.getenv("LOG_MIC") == "1" else ("self_mute", "self_unmute")


# ─── Утиліти ────────────────────────────────────────────────────────────────

def now_ts() -> int:
    return int(time.time())


def fmt_dur(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec} с"
    m = sec // 60
    if m < 60:
        return f"{m} хв"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h} год {m} хв" if m else f"{h} год"
    d, h = divmod(h, 24)
    return f"{d} д {h} год" if h else f"{d} д"


def plural(n: int, one: str, few: str, many: str) -> str:
    """1 раз, 2 рази, 5 разів."""
    n = int(n)
    if n % 10 == 1 and n % 100 != 11:
        w = one
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        w = few
    else:
        w = many
    return f"{n} {w}"


def since_for(days: int, now: int) -> int:
    return now - days * 86400 if days else 0


def bar(value: float, peak: float, width: int = 18) -> str:
    n = round(value / peak * width) if peak else 0
    return "█" * n + "░" * (width - n)


def describe(kind: str, user: int, actor: int | None, ch: int | None, other: int | None, dur: int | None) -> str:
    """Подія → рядок. Теперішній час, щоб не вгадувати рід."""
    u = f"<@{user}>"
    a = f"<@{actor}>" if actor else "хтось"
    c = f"<#{ch}>" if ch else "?"
    o = f"<#{other}>" if other else "?"
    d = f" · в каналі {fmt_dur(dur)}" if dur else ""
    return {
        "join": f"🟢 {u} заходить у {c}",
        "leave": f"🔴 {u} виходить з {c}{d}",
        "kick": f"👢 {a} **викидає** {u} з {c}{d}",
        "switch": f"🔀 {u} переходить {o} → {c}",
        "move": f"↪️ {a} **перекидає** {u} {o} → {c}",
        "self_mute": f"🔇 {u} вимикає мікрофон",
        "self_unmute": f"🎙️ {u} вмикає мікрофон",
        "self_deaf": f"🙉 {u} вимикає звук",
        "self_undeaf": f"🔊 {u} вмикає звук",
        "server_mute": f"🔇 {a} **глушить** {u} (серверний мут)",
        "server_unmute": f"🎙️ {a} знімає серверний мут з {u}",
        "server_deaf": f"🙉 {a} **вимикає звук** для {u} (серверно)",
        "server_undeaf": f"🔊 {a} повертає звук {u}",
        "stream_on": f"📺 {u} починає стрім у {c}",
        "stream_off": f"📺 {u} завершує стрім",
        "video_on": f"📷 {u} вмикає камеру",
        "video_off": f"📷 {u} вимикає камеру",
    }.get(kind, f"• {kind} {u}")


# ─── База ───────────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(
    guild_id INTEGER PRIMARY KEY, log_channel INTEGER, summary_channel INTEGER, last_summary INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS access_roles(guild_id INTEGER, role_id INTEGER, PRIMARY KEY(guild_id, role_id));
CREATE TABLE IF NOT EXISTS sessions(
    id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, channel_id INTEGER,
    start INTEGER, end INTEGER, muted INTEGER DEFAULT 0, deafened INTEGER DEFAULT 0, streaming INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(guild_id, user_id, start);
CREATE INDEX IF NOT EXISTS sessions_time ON sessions(guild_id, start);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY, guild_id INTEGER, ts INTEGER, kind TEXT, user_id INTEGER,
    actor_id INTEGER, channel_id INTEGER, other_channel_id INTEGER, duration INTEGER);
CREATE INDEX IF NOT EXISTS events_user ON events(guild_id, user_id, ts);
CREATE INDEX IF NOT EXISTS events_time ON events(guild_id, ts);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS presence(id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, start INTEGER, end INTEGER);
CREATE INDEX IF NOT EXISTS presence_time ON presence(guild_id, start);
CREATE TABLE IF NOT EXISTS auto_roles(guild_id INTEGER, key TEXT, role_id INTEGER, PRIMARY KEY(guild_id, key));
CREATE TABLE IF NOT EXISTS role_optout(guild_id INTEGER, user_id INTEGER, PRIMARY KEY(guild_id, user_id));
"""


class DB:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.c = sqlite3.connect(path, isolation_level=None)
        self.c.row_factory = sqlite3.Row
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.executescript(SCHEMA)
        # міграції для баз, створених старішою версією
        for table, col in (("sessions", "best_talk INTEGER DEFAULT 0"),
                           ("settings", "roles_enabled INTEGER DEFAULT 0"),
                           ("settings", "last_roles INTEGER DEFAULT 0")):
            try:
                self.c.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass  # колонка вже є

    def q(self, sql: str, params=()) -> list[sqlite3.Row]:
        return self.c.execute(sql, params).fetchall()

    def x(self, sql: str, params=()) -> int:
        return self.c.execute(sql, params).lastrowid

    # налаштування
    def settings(self, gid: int) -> sqlite3.Row | None:
        rows = self.q("SELECT * FROM settings WHERE guild_id=?", (gid,))
        return rows[0] if rows else None

    def set_setting(self, gid: int, key: str, value) -> None:
        self.x("INSERT OR IGNORE INTO settings(guild_id) VALUES(?)", (gid,))
        self.x(f"UPDATE settings SET {key}=? WHERE guild_id=?", (value, gid))

    def roles(self, gid: int) -> set[int]:
        return {r["role_id"] for r in self.q("SELECT role_id FROM access_roles WHERE guild_id=?", (gid,))}

    def meta(self, key: str) -> str | None:
        rows = self.q("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def set_meta(self, key: str, value) -> None:
        self.x("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, str(value)))


db = DB(DB_PATH)


# ─── Хто зараз у голосових: відкриті сесії ──────────────────────────────────

@dataclass
class Seg:
    row: int
    channel_id: int
    start: int
    since: dict = field(default_factory=dict)    # прапорець → коли увімкнувся
    total: dict = field(default_factory=lambda: {"muted": 0, "deafened": 0, "streaming": 0})
    talk_since: int | None = None                # з якого моменту без муту й без вимкненого звуку
    best_talk: int = 0                           # найдовший такий відрізок у цій сесії

    def talk_until(self, ts: int) -> int:
        return max(self.best_talk, ts - self.talk_since if self.talk_since is not None else 0)


def flags(state: discord.VoiceState) -> dict[str, bool]:
    return {
        "muted": bool(state.self_mute or state.mute),
        "deafened": bool(state.self_deaf or state.deaf),
        "streaming": bool(state.self_stream),
    }


def talking(state: discord.VoiceState) -> bool:
    f = flags(state)
    return not f["muted"] and not f["deafened"]


class Tracker:
    def __init__(self):
        self.open: dict[tuple[int, int], Seg] = {}

    def start(self, gid: int, uid: int, channel_id: int, state: discord.VoiceState, ts: int) -> None:
        row = db.x(
            "INSERT INTO sessions(guild_id, user_id, channel_id, start) VALUES(?, ?, ?, ?)",
            (gid, uid, channel_id, ts),
        )
        seg = Seg(row, channel_id, ts)
        seg.since = {k: ts for k, on in flags(state).items() if on}
        seg.talk_since = ts if talking(state) else None
        self.open[(gid, uid)] = seg

    def update(self, key, state: discord.VoiceState, ts: int) -> None:
        seg = self.open.get(key)
        if not seg:
            return
        for k, on in flags(state).items():
            if on and k not in seg.since:
                seg.since[k] = ts
            elif not on and k in seg.since:
                seg.total[k] += ts - seg.since.pop(k)
        if talking(state):
            if seg.talk_since is None:
                seg.talk_since = ts
        elif seg.talk_since is not None:
            seg.best_talk = seg.talk_until(ts)
            seg.talk_since = None

    def live(self, key, ts: int) -> dict[str, int]:
        seg = self.open.get(key)
        if not seg:
            return {"muted": 0, "deafened": 0, "streaming": 0, "best_talk": 0}
        out = {k: v + (ts - seg.since[k] if k in seg.since else 0) for k, v in seg.total.items()}
        out["best_talk"] = seg.talk_until(ts)
        return out

    def stop(self, key, ts: int) -> int | None:
        seg = self.open.pop(key, None)
        if not seg:
            return None
        for k, t0 in seg.since.items():
            seg.total[k] += ts - t0
        db.x(
            "UPDATE sessions SET end=?, muted=?, deafened=?, streaming=?, best_talk=? WHERE id=?",
            (ts, seg.total["muted"], seg.total["deafened"], seg.total["streaming"], seg.talk_until(ts), seg.row),
        )
        return ts - seg.start


class PresenceTracker:
    """Час онлайн у Discord (в мережі / неактивний / не турбувати). «Невидимку» Discord не показує."""

    def __init__(self):
        self.open: dict[tuple[int, int], tuple[int, int]] = {}   # (guild, user) → (рядок, початок)

    def set(self, gid: int, uid: int, online: bool, ts: int) -> None:
        key = (gid, uid)
        if online and key not in self.open:
            row = db.x("INSERT INTO presence(guild_id, user_id, start) VALUES(?, ?, ?)", (gid, uid, ts))
            self.open[key] = (row, ts)
        elif not online and key in self.open:
            row, _ = self.open.pop(key)
            db.x("UPDATE presence SET end=? WHERE id=?", (ts, row))


presence = PresenceTracker()


def is_online(m: discord.Member) -> bool:
    return m.status != discord.Status.offline


tracker = Tracker()


# ─── Бот ────────────────────────────────────────────────────────────────────

class MonitorBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.members = True      # Server Members Intent: імена й ролі тих, хто в голосових
        intents.presences = True    # Presence Intent: час онлайн для ролі «Траву бачив на фото»
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.watching, name="голосові канали · /monhelp"),
        )
        self.booted = False
        self.pending: dict[int, list[str]] = {}            # guild → рядки для лог-каналу
        self.audit_seen: dict[int, dict[int, int]] = {}    # guild → {id запису аудиту: врахована к-сть}
        self.audit_lock: dict[int, asyncio.Lock] = {}

    async def setup_hook(self) -> None:
        self.tree.add_command(setup_group)
        self.tree.add_command(roles_group)
        synced = await self.tree.sync()
        log.info("synced %d slash commands", len(synced))
        flush_logs.start()
        heartbeat.start()
        weekly_summary.start()


bot = MonitorBot()


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


_tasks: set[asyncio.Task] = set()


def record(gid: int, ts: int, kind: str, user: int, actor: int | None = None,
           ch: int | None = None, other: int | None = None, dur: int | None = None) -> None:
    db.x(
        "INSERT INTO events(guild_id, ts, kind, user_id, actor_id, channel_id, other_channel_id, duration)"
        " VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (gid, ts, kind, user, actor, ch, other, dur),
    )
    if kind in QUIET_KINDS:
        return  # лише в базу — щоб журнал не тонув у перемиканнях мікрофона
    bot.pending.setdefault(gid, []).append(f"-# <t:{ts}:T>\n{describe(kind, user, actor, ch, other, dur)}")


# — журнал аудиту: хто це зробив —

async def seed_audit(guild: discord.Guild) -> None:
    """Запам'ятати поточні записи, щоб потім бачити, у якого зріс лічильник."""
    if not guild.me.guild_permissions.view_audit_log:
        return
    seen = bot.audit_seen.setdefault(guild.id, {})
    for action in (discord.AuditLogAction.member_move, discord.AuditLogAction.member_disconnect,
                   discord.AuditLogAction.member_update):
        try:
            async for e in guild.audit_logs(limit=25, action=action):
                seen[e.id] = getattr(e.extra, "count", None) or 1
        except discord.HTTPException as err:
            log.warning("audit seed failed in %s: %s", guild.id, err)


async def find_actor(guild: discord.Guild, action: discord.AuditLogAction, ts: int,
                     target: int | None = None, channel: int | None = None,
                     change: str | None = None) -> int | None:
    """Знайти модератора в журналі аудиту.

    Discord склеює однакові дії (переміщення / відключення) в один запис із лічильником,
    і не каже, кого саме. Тому дивимось, у якого запису зріс лічильник, і «витрачаємо» +1.
    """
    if not guild.me.guild_permissions.view_audit_log:
        return None
    await asyncio.sleep(1.5)  # запис в аудиті з'являється трохи пізніше за подію
    lock = bot.audit_lock.setdefault(guild.id, asyncio.Lock())
    async with lock:
        seen = bot.audit_seen.setdefault(guild.id, {})
        try:
            entries = [e async for e in guild.audit_logs(limit=25, action=action)]
        except discord.HTTPException as err:
            log.warning("audit fetch failed: %s", err)
            return None
        for e in entries:  # найновіші першими
            created = e.created_at.timestamp()
            if action == discord.AuditLogAction.member_update:
                if e.id in seen or not e.target or e.target.id != target or created < ts - 15:
                    continue
                if getattr(e.after, change, None) is None:
                    continue
                seen[e.id] = 1
                return e.user.id if e.user else None
            count = getattr(e.extra, "count", None) or 1
            used = seen.get(e.id)
            if used is None and created < ts - 15:
                seen[e.id] = count  # старий запис, якого ми не бачили — лише запам'ятати
                continue
            if (used or 0) >= count:
                continue
            if channel and getattr(e.extra, "channel", None) and e.extra.channel.id != channel:
                continue
            seen[e.id] = (used or 0) + 1
            return e.user.id if e.user else None
    return None


async def resolve_leave(member: discord.Member, channel: discord.abc.Connectable, ts: int, dur: int | None):
    actor = await find_actor(member.guild, discord.AuditLogAction.member_disconnect, ts)
    record(member.guild.id, ts, "kick" if actor else "leave", member.id, actor, channel.id, None, dur)


async def resolve_switch(member: discord.Member, old, new, ts: int):
    actor = await find_actor(member.guild, discord.AuditLogAction.member_move, ts, channel=new.id)
    record(member.guild.id, ts, "move" if actor else "switch", member.id, actor, new.id, old.id)


async def resolve_server_flag(member: discord.Member, kind: str, change: str, ts: int, ch: int):
    actor = await find_actor(member.guild, discord.AuditLogAction.member_update, ts, target=member.id, change=change)
    record(member.guild.id, ts, kind, member.id, actor, ch)


# — події —

def reconcile(guild: discord.Guild) -> None:
    """Звірити відкриті сесії з тим, хто реально сидить у голосових (після старту / реконекту)."""
    ts = now_ts()
    present = {
        m.id: (ch, m.voice)
        for ch in [*guild.voice_channels, *guild.stage_channels]
        for m in ch.members
        if not m.bot and m.voice
    }
    for (gid, uid) in [k for k in tracker.open if k[0] == guild.id]:
        if uid not in present or present[uid][0].id != tracker.open[(gid, uid)].channel_id:
            tracker.stop((gid, uid), ts)
    for uid, (ch, state) in present.items():
        if (guild.id, uid) not in tracker.open:
            tracker.start(guild.id, uid, ch.id, state, ts)


@bot.event
async def on_ready():
    if not bot.booted:
        bot.booted = True
        last = int(db.meta("last_alive") or now_ts())
        # сесії, що лишились відкритими після падіння/вимкнення, закриваємо часом останнього «пульсу»
        db.x("UPDATE sessions SET end = MAX(start, ?) WHERE end IS NULL", (last,))
        db.x("UPDATE presence SET end = MAX(start, ?) WHERE end IS NULL", (last,))
    for g in bot.guilds:
        reconcile(g)
        reconcile_presence(g)
        await seed_audit(g)
    log.info("logged in as %s (%d guilds, %d in voice, %d online)",
             bot.user, len(bot.guilds), len(tracker.open), len(presence.open))


def reconcile_presence(guild: discord.Guild) -> None:
    ts = now_ts()
    online = {m.id for m in guild.members if not m.bot and is_online(m)}
    for (gid, uid) in [k for k in presence.open if k[0] == guild.id]:
        if uid not in online:
            presence.set(gid, uid, False, ts)
    for uid in online:
        presence.set(guild.id, uid, True, ts)


@bot.event
async def on_presence_update(before: discord.Member, after: discord.Member):
    if not after.bot and is_online(before) != is_online(after):
        presence.set(after.guild.id, after.id, is_online(after), now_ts())


@bot.event
async def on_guild_join(guild: discord.Guild):
    reconcile(guild)
    reconcile_presence(guild)
    await seed_audit(guild)


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    g, ts = member.guild, now_ts()
    if member.bot:
        # Ботів не рахуємо, але якщо модератор перекинув/викинув бота, лічильник в аудиті
        # теж зріс — «з'їдаємо» його, щоб не приписати цю дію комусь із людей.
        if before.channel and before.channel != after.channel:
            action = discord.AuditLogAction.member_move if after.channel else discord.AuditLogAction.member_disconnect
            spawn(find_actor(g, action, ts, channel=after.channel.id if after.channel else None))
        return
    key = (g.id, member.id)

    if before.channel != after.channel:
        dur = tracker.stop(key, ts) if before.channel else None
        if after.channel:
            tracker.start(g.id, member.id, after.channel.id, after, ts)
        if before.channel is None:
            record(g.id, ts, "join", member.id, None, after.channel.id)
        elif after.channel is None:
            spawn(resolve_leave(member, before.channel, ts, dur))
        else:
            spawn(resolve_switch(member, before.channel, after.channel, ts))
    else:
        tracker.update(key, after, ts)

    if not (before.channel and after.channel):
        return
    ch = after.channel.id
    if before.self_deaf != after.self_deaf:          # вимкнення звуку саме вимикає й мікрофон — один рядок
        record(g.id, ts, "self_deaf" if after.self_deaf else "self_undeaf", member.id, ch=ch)
    elif before.self_mute != after.self_mute:
        record(g.id, ts, "self_mute" if after.self_mute else "self_unmute", member.id, ch=ch)
    if before.mute != after.mute:
        spawn(resolve_server_flag(member, "server_mute" if after.mute else "server_unmute", "mute", ts, ch))
    if before.deaf != after.deaf:
        spawn(resolve_server_flag(member, "server_deaf" if after.deaf else "server_undeaf", "deaf", ts, ch))
    if before.self_stream != after.self_stream:
        record(g.id, ts, "stream_on" if after.self_stream else "stream_off", member.id, ch=ch)
    if before.self_video != after.self_video:
        record(g.id, ts, "video_on" if after.self_video else "video_off", member.id, ch=ch)


# — фонові задачі —

@tasks.loop(seconds=LOG_FLUSH)
async def flush_logs():
    for gid in list(bot.pending):
        lines = bot.pending.pop(gid)
        s = db.settings(gid)
        channel = bot.get_channel(s["log_channel"]) if s and s["log_channel"] else None
        if not channel:
            continue
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) > 1900:
                await _send(channel, chunk)
                chunk = ""
            chunk += line + "\n"
        if chunk:
            await _send(channel, chunk)


async def _send(channel, text: str) -> None:
    try:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none(), silent=True)
    except discord.HTTPException as e:
        log.warning("log send failed in #%s: %s", getattr(channel, "name", "?"), e)


@tasks.loop(seconds=60)
async def heartbeat():
    db.set_meta("last_alive", now_ts())


@tasks.loop(minutes=10)
async def weekly_summary():
    local = dt.datetime.now(TZ)
    if local.weekday() != 0 or local.hour < SUMMARY_HOUR:
        return
    today = int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    for g in bot.guilds:
        s = db.settings(g.id)
        if not s or (s["last_summary"] or 0) >= today:
            continue
        channel = bot.get_channel(s["summary_channel"] or s["log_channel"] or 0)
        if not channel:
            continue
        db.set_setting(g.id, "last_summary", today)
        try:
            await channel.send(embed=summary_embed(g, 7), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            log.warning("summary send failed: %s", e)
    # ротація ролей — у той самий час, після підсумку
    for g in bot.guilds:
        s = db.settings(g.id)
        if not s or not s["roles_enabled"] or (s["last_roles"] or 0) >= today:
            continue
        db.set_setting(g.id, "last_roles", today)
        try:
            await rotate_and_announce(g, manual=False)
        except Exception:  # noqa: BLE001
            log.exception("role rotation failed in %s", g.id)


@weekly_summary.before_loop
@heartbeat.before_loop
@flush_logs.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


# ─── Підрахунки ─────────────────────────────────────────────────────────────

def session_rows(gid: int, since: int, now: int, uid: int | None = None) -> list[sqlite3.Row]:
    sql = ("SELECT user_id, channel_id, start, COALESCE(end, ?) AS end, end IS NULL AS live,"
           " muted, deafened, streaming, best_talk FROM sessions WHERE guild_id=? AND COALESCE(end, ?) > ? AND start <= ?")
    params = [now, gid, now, since, now]
    if uid is not None:
        sql += " AND user_id=?"
        params.append(uid)
    return db.q(sql, params)


def clip(r, since: int, now: int) -> int:
    return max(0, min(r["end"], now) - max(r["start"], since))


def per_user_time(gid: int, since: int, now: int) -> dict[int, int]:
    out: dict[int, int] = {}
    for r in session_rows(gid, since, now):
        out[r["user_id"]] = out.get(r["user_id"], 0) + clip(r, since, now)
    return out


def count_events(gid: int, since: int, kinds: tuple, uid: int | None = None, actor: int | None = None) -> int:
    sql = f"SELECT COUNT(*) FROM events WHERE guild_id=? AND ts>=? AND kind IN ({','.join('?' * len(kinds))})"
    params = [gid, since, *kinds]
    if uid is not None:
        sql += " AND user_id=?"
        params.append(uid)
    if actor is not None:
        sql += " AND actor_id=?"
        params.append(actor)
    return db.q(sql, params)[0][0]


def spread(rows, since: int, now: int) -> tuple[list[float], list[float]]:
    """Розкласти час сесій по годинах доби й днях тижня (місцевий час)."""
    hours, days = [0.0] * 24, [0.0] * 7
    for r in rows:
        t, end = max(r["start"], since), min(r["end"], now)
        while t < end:
            d = dt.datetime.fromtimestamp(t, TZ)
            nxt = (d.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)).timestamp()
            if nxt <= t:
                nxt = t + 3600
            step = min(end, nxt) - t
            hours[d.hour] += step
            days[d.weekday()] += step
            t += step
    return hours, days


def summary_embed(guild: discord.Guild, days: int) -> discord.Embed:
    now = now_ts()
    since = since_for(days, now)
    times = per_user_time(guild.id, since, now)
    total = sum(times.values())
    top = sorted(times.items(), key=lambda kv: kv[1], reverse=True)[:5]
    hours, wdays = spread(session_rows(guild.id, since, now), since, now)
    e = discord.Embed(title=f"📊 Підсумок голосових {PERIOD_NAME.get(days, '')}", color=ACCENT)
    e.description = (
        f"**{fmt_dur(total)}** у голосових · **{len(times)}** людей · "
        f"**{count_events(guild.id, since, ('join',))}** заходів"
    )
    if top:
        medals = ["🥇", "🥈", "🥉", "4.", "5."]
        e.add_field(name="Найбільше сиділи", inline=False,
                    value="\n".join(f"{medals[i]} <@{u}> — {fmt_dur(t)}" for i, (u, t) in enumerate(top)))
    if total:
        e.add_field(name="Найактивніший день", value=WEEKDAYS[max(range(7), key=wdays.__getitem__)])
        h = max(range(24), key=hours.__getitem__)
        e.add_field(name="Пікова година", value=f"{h:02d}:00–{(h + 1) % 24:02d}:00")
    mods = {k: count_events(guild.id, since, (k,)) for k in MOD_KINDS}
    if any(mods.values()):
        e.add_field(name="Модерація", inline=False, value=(
            f"👢 викинули: {mods['kick']} · ↪️ перекинули: {mods['move']} · "
            f"🔇 серверний мут: {mods['server_mute']} · 🙉 без звуку: {mods['server_deaf']}"
        ))
    return e


# ─── Доступ ─────────────────────────────────────────────────────────────────

def has_access(inter: discord.Interaction) -> bool:
    m = inter.user
    if not isinstance(m, discord.Member):
        return False
    p = m.guild_permissions
    if p.administrator or p.manage_guild:
        return True
    allowed = db.roles(inter.guild_id)
    return any(r.id in allowed for r in m.roles)


class NoAccess(app_commands.CheckFailure):
    pass


def access_check():
    def pred(inter: discord.Interaction) -> bool:
        if not has_access(inter):
            raise NoAccess()
        return True
    return app_commands.check(pred)


@bot.tree.error
async def on_app_command_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, NoAccess):
        text = "🔒 Статистика доступна лише адмінам і ролям, яким дали доступ (`/setup role-add`)."
    elif isinstance(error, app_commands.MissingPermissions):
        text = "🔒 Для цього потрібне право «Керувати сервером»."
    else:
        log.exception("command failed", exc_info=error)
        text = "⚠️ Щось пішло не так. Деталі — в логах бота."
    if inter.response.is_done():
        await inter.followup.send(text, ephemeral=True)
    else:
        await inter.response.send_message(text, ephemeral=True)


# ─── Команди статистики ─────────────────────────────────────────────────────

@bot.tree.command(name="stats", description="Статистика людини в голосових")
@app_commands.describe(user="Кого показати (за замовчуванням — тебе)", period="За який час")
@app_commands.choices(period=PERIODS)
@app_commands.guild_only()
@access_check()
async def stats_cmd(inter: discord.Interaction, user: discord.Member | None = None, period: int = 0):
    user = user or inter.user
    gid, now = inter.guild_id, now_ts()
    since = since_for(period, now)
    rows = session_rows(gid, since, now, user.id)
    e = discord.Embed(color=ACCENT, title=f"🎧 {user.display_name} — {PERIOD_NAME[period]}")
    e.set_thumbnail(url=user.display_avatar.url)
    if not rows:
        e.description = "У голосових не помічений."
        return await inter.response.send_message(embed=e, ephemeral=True)

    total = sum(clip(r, since, now) for r in rows)
    live = tracker.live((gid, user.id), now)
    muted = sum(r["muted"] for r in rows) + live["muted"]
    stream = sum(r["streaming"] for r in rows) + live["streaming"]
    longest = max(rows, key=lambda r: r["end"] - r["start"])
    visits = count_events(gid, since, ("join",), uid=user.id) or len(rows)
    by_ch: dict[int, int] = {}
    for r in rows:
        by_ch[r["channel_id"]] = by_ch.get(r["channel_id"], 0) + clip(r, since, now)
    fav = sorted(by_ch.items(), key=lambda kv: kv[1], reverse=True)[:3]
    first = db.q("SELECT MIN(start) FROM sessions WHERE guild_id=? AND user_id=?", (gid, user.id))[0][0]

    seg = tracker.open.get((gid, user.id))
    if seg:
        status = f"🟢 зараз у <#{seg.channel_id}> з <t:{seg.start}:R>"
    else:
        last = db.q("SELECT MAX(end) FROM sessions WHERE guild_id=? AND user_id=?", (gid, user.id))[0][0]
        status = f"⚫ востаннє <t:{last}:R>" if last else "⚫ —"

    e.description = f"{status}\n-# у базі з <t:{first}:D>"
    e.add_field(name="⏱️ Загалом", value=fmt_dur(total))
    e.add_field(name="🚪 Заходів", value=str(visits))
    e.add_field(name="⌀ За раз", value=fmt_dur(total / max(visits, 1)))
    e.add_field(name="🏆 Найдовше", value=f"{fmt_dur(longest['end'] - longest['start'])}\n-# <t:{longest['start']}:d>")
    e.add_field(name="🔇 З вимкненим мікро", value=f"{fmt_dur(muted)} ({muted * 100 // max(total, 1)}%)")
    e.add_field(name="📺 Стрімив", value=fmt_dur(stream) if stream else "—")
    e.add_field(name="📍 Улюблені канали", inline=False,
                value="\n".join(f"<#{c}> — {fmt_dur(t)}" for c, t in fav))

    got = {k: count_events(gid, since, (k,), uid=user.id) for k in MOD_KINDS}
    did = {k: count_events(gid, since, (k,), actor=user.id) for k in MOD_KINDS}
    labels = {"kick": "👢 викинули", "move": "↪️ перекинули", "server_mute": "🔇 заглушили", "server_deaf": "🙉 вимкнули звук"}
    if any(got.values()):
        e.add_field(name="Його/її", inline=False,
                    value=" · ".join(f"{labels[k]}: {v}" for k, v in got.items() if v))
    if any(did.values()):
        did_labels = {"kick": "👢 викидав(-ла)", "move": "↪️ перекидав(-ла)",
                      "server_mute": "🔇 глушив(-ла)", "server_deaf": "🙉 вимикав(-ла) звук"}
        e.add_field(name="Як модератор", inline=False,
                    value=" · ".join(f"{did_labels[k]}: {v}" for k, v in did.items() if v))
    await inter.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="top", description="Хто найбільше сидить у голосових")
@app_commands.describe(period="За який час")
@app_commands.choices(period=PERIODS)
@app_commands.guild_only()
@access_check()
async def top_cmd(inter: discord.Interaction, period: int = 7):
    gid, now = inter.guild_id, now_ts()
    since = since_for(period, now)
    times = sorted(per_user_time(gid, since, now).items(), key=lambda kv: kv[1], reverse=True)[:15]
    e = discord.Embed(color=ACCENT, title=f"🏆 Топ голосових {PERIOD_NAME[period]}")
    if not times:
        e.description = "Поки порожньо."
    else:
        peak = times[0][1]
        lines = []
        for i, (u, t) in enumerate(times, 1):
            mark = " 🟢" if (gid, u) in tracker.open else ""
            lines.append(f"`{i:>2}.` <@{u}>{mark}\n`{bar(t, peak, 14)}` {fmt_dur(t)}")
        e.description = "\n".join(lines)
        e.set_footer(text="🟢 — зараз у голосовому")
    await inter.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="online", description="Хто зараз у голосових і скільки сидить")
@app_commands.guild_only()
@access_check()
async def online_cmd(inter: discord.Interaction):
    gid = inter.guild_id
    by_ch: dict[int, list[tuple[int, Seg]]] = {}
    for (g, u), seg in tracker.open.items():
        if g == gid:
            by_ch.setdefault(seg.channel_id, []).append((u, seg))
    e = discord.Embed(color=ACCENT, title="🟢 Зараз у голосових")
    if not by_ch:
        e.description = "Нікого немає."
    for ch, people in by_ch.items():
        people.sort(key=lambda p: p[1].start)
        lines = []
        for u, seg in people:
            icons = ("🔇" if "muted" in seg.since else "") + ("🙉" if "deafened" in seg.since else "") \
                + ("📺" if "streaming" in seg.since else "")
            lines.append(f"<@{u}> {icons} · з <t:{seg.start}:R>")
        channel = inter.guild.get_channel(ch)
        e.add_field(name=f"🔊 {channel.name if channel else ch} ({len(people)})", value="\n".join(lines), inline=False)
    await inter.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="history", description="Останні події в голосових (вхід, вихід, хто кого викинув…)")
@app_commands.describe(user="Лише події цієї людини (як учасника або модератора)", count="Скільки подій (до 40)")
@app_commands.guild_only()
@access_check()
async def history_cmd(inter: discord.Interaction, user: discord.Member | None = None,
                      count: app_commands.Range[int, 1, 40] = 20):
    sql = "SELECT * FROM events WHERE guild_id=?"
    params: list = [inter.guild_id]
    if user:
        sql += " AND (user_id=? OR actor_id=?)"
        params += [user.id, user.id]
    rows = db.q(sql + " ORDER BY ts DESC LIMIT ?", (*params, count))
    e = discord.Embed(color=ACCENT, title="📜 Історія" + (f" — {user.display_name}" if user else ""))
    lines = [
        f"<t:{r['ts']}:d> <t:{r['ts']}:t> {describe(r['kind'], r['user_id'], r['actor_id'], r['channel_id'], r['other_channel_id'], r['duration'])}"
        for r in reversed(rows)
    ]
    text = ""
    for line in reversed(lines):  # найсвіжіші гарантовано влізуть
        if len(text) + len(line) > 3900:
            break
        text = line + "\n" + text
    e.description = text or "Подій ще немає."
    await inter.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="activity", description="Коли сервер найактивніший: години доби й дні тижня")
@app_commands.describe(period="За який час", user="Лише ця людина")
@app_commands.choices(period=PERIODS)
@app_commands.guild_only()
@access_check()
async def activity_cmd(inter: discord.Interaction, period: int = 7, user: discord.Member | None = None):
    now = now_ts()
    since = since_for(period, now)
    rows = session_rows(inter.guild_id, since, now, user.id if user else None)
    hours, wdays = spread(rows, since, now)
    who = f" — {user.display_name}" if user else ""
    e = discord.Embed(color=ACCENT, title=f"📈 Активність {PERIOD_NAME[period]}{who}")
    if not rows:
        e.description = "Даних ще немає."
        return await inter.response.send_message(embed=e, ephemeral=True)
    hp, dp = max(hours), max(wdays)
    e.description = (
        "**По годинах** (" + str(TZ) + ")\n```\n"
        + "\n".join(f"{h:02d} {bar(v, hp)} {fmt_dur(v) if v else ''}" for h, v in enumerate(hours))
        + "\n```**По днях**\n```\n"
        + "\n".join(f"{WEEKDAYS[d]} {bar(v, dp)} {fmt_dur(v) if v else ''}" for d, v in enumerate(wdays))
        + "\n```"
    )
    await inter.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="moderation", description="Хто кого викидав, перекидав і глушив")
@app_commands.describe(period="За який час")
@app_commands.choices(period=PERIODS)
@app_commands.guild_only()
@access_check()
async def moderation_cmd(inter: discord.Interaction, period: int = 7):
    gid, now = inter.guild_id, now_ts()
    since = since_for(period, now)
    rows = db.q(
        f"SELECT actor_id, kind, COUNT(*) AS n FROM events WHERE guild_id=? AND ts>=? AND actor_id IS NOT NULL"
        f" AND kind IN ({','.join('?' * len(MOD_KINDS))}) GROUP BY actor_id, kind",
        (gid, since, *MOD_KINDS),
    )
    per: dict[int, dict[str, int]] = {}
    for r in rows:
        per.setdefault(r["actor_id"], {})[r["kind"]] = r["n"]
    e = discord.Embed(color=ACCENT, title=f"🛡️ Модерація {PERIOD_NAME[period]}")
    if not per:
        e.description = "Ніхто нікого не чіпав 🙂"
    else:
        icons = {"kick": "👢", "move": "↪️", "server_mute": "🔇", "server_deaf": "🙉"}
        e.description = "\n".join(
            f"<@{a}> — " + " · ".join(f"{icons[k]} {v}" for k, v in sorted(acts.items()))
            for a, acts in sorted(per.items(), key=lambda kv: -sum(kv[1].values()))
        )
        recent = db.q(
            f"SELECT * FROM events WHERE guild_id=? AND ts>=? AND kind IN ({','.join('?' * len(MOD_KINDS))})"
            " ORDER BY ts DESC LIMIT 10", (gid, since, *MOD_KINDS),
        )
        e.add_field(name="Останні", inline=False, value="\n".join(
            f"<t:{r['ts']}:R> {describe(r['kind'], r['user_id'], r['actor_id'], r['channel_id'], r['other_channel_id'], r['duration'])}"
            for r in recent
        )[:1024])
        e.set_footer(text="👢 викинув(-ла) з каналу · ↪️ перекинув(-ла) · 🔇 серверний мут · 🙉 вимкнув(-ла) звук")
    await inter.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="summary", description="Підсумок по серверу (як щотижневий)")
@app_commands.describe(period="За який час")
@app_commands.choices(period=PERIODS)
@app_commands.guild_only()
@access_check()
async def summary_cmd(inter: discord.Interaction, period: int = 7):
    await inter.response.send_message(embed=summary_embed(inter.guild, period), ephemeral=True)


# ─── Налаштування сервера ───────────────────────────────────────────────────

setup_group = app_commands.Group(
    name="setup", description="Налаштування бота-монітора",
    guild_only=True, default_permissions=discord.Permissions(manage_guild=True),
)


def _need_manage(inter: discord.Interaction) -> bool:
    p = inter.user.guild_permissions
    if not (p.administrator or p.manage_guild):
        raise app_commands.MissingPermissions(["manage_guild"])
    return True


@setup_group.command(name="log-channel", description="Куди писати журнал. Без каналу — створю закритий #voice-logs")
@app_commands.describe(channel="Готовий канал (якщо не вказати — бот створить закритий)")
@app_commands.check(_need_manage)
async def setup_log(inter: discord.Interaction, channel: discord.TextChannel | None = None):
    g = inter.guild
    if channel is None:
        if not g.me.guild_permissions.manage_channels:
            return await inter.response.send_message(
                "Мені бракує права «Керувати каналами». Створи канал сам і вкажи його в цій команді.", ephemeral=True)
        overwrites = {
            g.default_role: discord.PermissionOverwrite(view_channel=False),
            g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True),
        }
        for rid in db.roles(g.id):
            if role := g.get_role(rid):
                overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=False)
        channel = await g.create_text_channel(
            "voice-logs", overwrites=overwrites, topic="Журнал голосових каналів (бот-монітор)",
            reason=f"/setup log-channel від {inter.user}",
        )
    db.set_setting(g.id, "log_channel", channel.id)
    await inter.response.send_message(
        f"✅ Журнал пишу в {channel.mention}. Туди ж щопонеділка о {SUMMARY_HOUR}:00 — тижневий підсумок "
        "(інший канал: `/setup summary-channel`).", ephemeral=True)


@setup_group.command(name="summary-channel",
                     description="Публічний канал для підсумку, ролей тижня й досягнень. Без каналу — створю #статистика")
@app_commands.describe(channel="Готовий канал (якщо не вказати — бот створить публічний #статистика)")
@app_commands.check(_need_manage)
async def setup_summary(inter: discord.Interaction, channel: discord.TextChannel | None = None):
    g = inter.guild
    if channel is None:
        if not g.me.guild_permissions.manage_channels:
            return await inter.response.send_message(
                "Мені бракує права «Керувати каналами». Створи канал сам і вкажи його в цій команді.", ephemeral=True)
        overwrites = {  # читати можуть усі, писати — лише бот
            g.default_role: discord.PermissionOverwrite(view_channel=True, send_messages=False,
                                                        add_reactions=True, read_message_history=True),
            g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True,
                                              attach_files=True),
        }
        channel = await g.create_text_channel(
            "статистика", overwrites=overwrites,
            topic="Тижневий підсумок, ролі тижня й досягнення (бот-монітор)",
            reason=f"/setup summary-channel від {inter.user}",
        )
    db.set_setting(g.id, "summary_channel", channel.id)
    await inter.response.send_message(
        f"✅ Підсумок, ролі тижня й досягнення — у {channel.mention}.", ephemeral=True)


@setup_group.command(name="role-add", description="Дати ролі доступ до статистики й журналу")
@app_commands.check(_need_manage)
async def setup_role_add(inter: discord.Interaction, role: discord.Role):
    db.x("INSERT OR IGNORE INTO access_roles(guild_id, role_id) VALUES(?, ?)", (inter.guild_id, role.id))
    extra = await _sync_log_access(inter.guild, role, True)
    await inter.response.send_message(f"✅ {role.mention} тепер бачить статистику.{extra}", ephemeral=True)


@setup_group.command(name="role-remove", description="Забрати в ролі доступ")
@app_commands.check(_need_manage)
async def setup_role_remove(inter: discord.Interaction, role: discord.Role):
    db.x("DELETE FROM access_roles WHERE guild_id=? AND role_id=?", (inter.guild_id, role.id))
    extra = await _sync_log_access(inter.guild, role, False)
    await inter.response.send_message(f"✅ У {role.mention} більше немає доступу.{extra}", ephemeral=True)


async def _sync_log_access(guild: discord.Guild, role: discord.Role, allow: bool) -> str:
    """Відкрити / закрити лог-канал для ролі, якщо бот має на це право."""
    s = db.settings(guild.id)
    channel = guild.get_channel(s["log_channel"]) if s and s["log_channel"] else None
    if not channel:
        return ""
    try:
        if allow:
            await channel.set_permissions(role, view_channel=True, send_messages=False)
        else:
            await channel.set_permissions(role, overwrite=None)
        return f" Лог-канал {channel.mention} оновлено."
    except discord.HTTPException:
        return f" ⚠️ Права в {channel.mention} зміни вручну — мені бракує доступу."


@setup_group.command(name="show", description="Поточні налаштування")
@app_commands.check(_need_manage)
async def setup_show(inter: discord.Interaction):
    g = inter.guild
    s = db.settings(g.id)
    roles = db.roles(g.id)
    me = g.me.guild_permissions
    e = discord.Embed(color=ACCENT, title="⚙️ Налаштування монітора")
    e.add_field(name="Журнал", value=f"<#{s['log_channel']}>" if s and s["log_channel"] else "не задано")
    e.add_field(name="Тижневий підсумок",
                value=f"<#{(s['summary_channel'] or s['log_channel'])}>" if s and (s["summary_channel"] or s["log_channel"]) else "не задано")
    e.add_field(name="Доступ", inline=False,
                value="адміни і «Керувати сервером»" + ("" if not roles else " + " + " ".join(f"<@&{r}>" for r in roles)))
    e.add_field(name="Права бота", inline=False, value=(
        f"{'✅' if me.view_audit_log else '❌'} Переглядати журнал аудиту (щоб знати, хто кого викинув/заглушив)\n"
        f"{'✅' if me.manage_channels else '❌'} Керувати каналами (щоб створити лог-канал)\n"
        f"{'✅' if me.manage_roles else '❌'} Керувати ролями (для ролей тижня)"
    ))
    auto = [r for d in ROLE_DEFS if (r := role_for(g, d.key))]
    too_high = [r for r in auto if r >= g.me.top_role]
    roles_state = "увімкнені" if s and s["roles_enabled"] else "вимкнені (`/roles enable`)"
    if too_high:
        roles_state += "\n⚠️ Моя роль нижча за " + " ".join(r.mention for r in too_high) + \
            " — перетягни мою роль вище в Налаштуваннях сервера → Ролі"
    e.add_field(name="Ролі тижня", value=roles_state, inline=False)
    await inter.response.send_message(embed=e, ephemeral=True)


# ─── Ролі тижня ─────────────────────────────────────────────────────────────

ROLE_WINDOW = 7  # днів, за які рахуються ролі


@dataclass
class Week:
    total: int = 0          # с у войсі
    online: int = 0         # с онлайн у Discord
    night: float = 0.0      # с у войсі 00–05
    morning: float = 0.0    # с у войсі 05–09
    best_talk: int = 0      # найдовший відрізок у войсі без муту
    muted: int = 0
    stream: int = 0
    visits: int = 0
    switches: int = 0
    mutes: int = 0          # скільки разів сам вимкнув мікрофон
    got_mod: int = 0
    did_mod: int = 0
    friends: set = field(default_factory=set)
    first: int = 0          # коли вперше з'явився у вікні — нічию виграє той, хто раніше


def week_data(guild: discord.Guild, now: int, days: int = ROLE_WINDOW) -> dict[int, Week]:
    since = now - days * 86400
    out: dict[int, Week] = {}

    def w(uid: int, ts: int) -> Week:
        x = out.get(uid)
        if x is None:
            x = out[uid] = Week(first=ts)
        elif ts < x.first:
            x.first = ts
        return x

    rows = session_rows(guild.id, since, now)
    per_user: dict[int, list] = {}
    for r in rows:
        u = w(r["user_id"], max(r["start"], since))
        u.total += clip(r, since, now)
        u.muted += r["muted"]
        u.stream += r["streaming"]
        u.best_talk = max(u.best_talk, r["best_talk"] or 0)
        per_user.setdefault(r["user_id"], []).append(r)
    for (gid, uid) in tracker.open:
        if gid == guild.id and uid in out:
            lv = tracker.live((gid, uid), now)
            out[uid].muted += lv["muted"]
            out[uid].stream += lv["streaming"]
            out[uid].best_talk = max(out[uid].best_talk, lv["best_talk"])
    for uid, rs in per_user.items():
        hours, _ = spread(rs, since, now)
        out[uid].night = sum(hours[0:5])
        out[uid].morning = sum(hours[5:9])

    for r in db.q("SELECT user_id, start, COALESCE(end, ?) AS end FROM presence"
                  " WHERE guild_id=? AND COALESCE(end, ?) > ? AND start <= ?", (now, guild.id, now, since, now)):
        w(r["user_id"], max(r["start"], since)).online += clip(r, since, now)

    for r in db.q("SELECT kind, user_id, actor_id, ts FROM events WHERE guild_id=? AND ts>=? AND ts<=?",
                  (guild.id, since, now)):
        k = r["kind"]
        if k == "join":
            w(r["user_id"], r["ts"]).visits += 1
        elif k == "switch":
            w(r["user_id"], r["ts"]).switches += 1
        elif k == "self_mute":
            w(r["user_id"], r["ts"]).mutes += 1
        elif k in MOD_KINDS:
            w(r["user_id"], r["ts"]).got_mod += 1
            if r["actor_id"]:
                w(r["actor_id"], r["ts"]).did_mod += 1

    # з ким сидів: хоча б 5 хв разом в одному каналі
    by_ch: dict[int, list] = {}
    for r in rows:
        by_ch.setdefault(r["channel_id"], []).append(r)
    for rs in by_ch.values():
        for i, a in enumerate(rs):
            for b in rs[i + 1:]:
                if a["user_id"] != b["user_id"] and min(a["end"], b["end"]) - max(a["start"], b["start"]) >= 300:
                    out[a["user_id"]].friends.add(b["user_id"])
                    out[b["user_id"]].friends.add(a["user_id"])
    return out


@dataclass
class RoleDef:
    key: str
    name: str
    color: int
    rule: str
    joke: str
    value: object                       # Week → число (більше = краще)
    minimum: float
    show: object                        # (число, Week) → текст
    eligible: object = None             # Week → bool, додаткова умова


ROLE_DEFS = [
    RoleDef("sofa", "🛋️ Диван Войсович", 0xF1C40F, "найбільше часу в голосових (від 1 год)",
            "Диван уже прийняв форму його тіла. Вони тепер одне ціле.",
            lambda w: w.total, 3600, lambda v, w: f"{fmt_dur(v)} у войсі"),
    RoleDef("grass", "🧟 Траву бачив на фото", 0x2ECC71, "найбільше часу онлайн у Discord (від 1 год)",
            "Остання зустріч з сонцем — березень. Сонце досі питає, де він.",
            lambda w: w.online, 3600, lambda v, w: f"{fmt_dur(v)} онлайн"),
    RoleDef("vampire", "🦇 Вампір без пульсу", 0x8E44AD, "найбільше часу у войсі з 00:00 до 05:00 (від 1 год)",
            "О 3-й ночі всі сплять. Крім нього. І сусідів, яким він заважає.",
            lambda w: w.night, 3600, lambda v, w: f"{fmt_dur(v)} уночі"),
    RoleDef("petushok", "🐓 Пєтушок", 0xE67E22, "найбільше часу у войсі з 05:00 до 09:00 (від 30 хв)",
            "Встає раніше за будильник, раніше за сонце і раніше, ніж це взагалі має сенс.",
            lambda w: w.morning, 1800, lambda v, w: f"{fmt_dur(v)} зранку"),
    RoleDef("bladder", "🚽 Залізний сечовий міхур", 0x95A5A6,
            "найдовше безперервно у войсі й без муту (від 4 год)",
            "Годинами без перерви і без муту. Науковці вже виїхали.",
            lambda w: w.best_talk, 4 * 3600, lambda v, w: f"{fmt_dur(v)} без виходу й без муту"),
    RoleDef("mutelord", "🎛️ Повєлітєль кнопки мута", 0x1ABC9C, "найчастіше вимикає мікрофон (від 10 разів)",
            "Мут-анмут-мут-анмут. Кнопка просить відпустку.",
            lambda w: w.mutes, 10, lambda v, w: plural(v, "раз", "рази", "разів") + " у мут"),
    RoleDef("potato", "🥔 Мовчазна картопля", 0xA0522D,
            "найбільший % часу з вимкненим мікро (від 2 год у войсі, від 50%)",
            "Присутній. Мовчить. Дихає. Мабуть.",
            lambda w: w.muted / w.total if w.total else 0, 0.5,
            lambda v, w: f"{round(v * 100)}% часу в муті", eligible=lambda w: w.total >= 2 * 3600),
    RoleDef("monitor", "📺 Общий монітор", 0x3498DB, "найбільше часу стріму (від 30 хв)",
            "Стрімить більше, ніж Netflix. Глядачі не заплатили, але дивляться.",
            lambda w: w.stream, 1800, lambda v, w: f"{fmt_dur(v)} стріму"),
    RoleDef("squirrel", "🐿️ Білка на енергетиках", 0xD35400, "найчастіше переходить між каналами (від 10 разів)",
            "Канал 1 → Канал 2 → Канал 1 → AFK → Канал 3. Шукає себе.",
            lambda w: w.switches, 10, lambda v, w: plural(v, "перехід", "переходи", "переходів")),
    RoleDef("ghost", "🚪 Зайшов-вийшов", 0xBDC3C7, "10+ заходів, а в середньому менше 5 хв за раз",
            "Зайшов, сказав «о, ви тут», вийшов. Легенда.",
            lambda w: w.visits, 10, lambda v, w: plural(v, "захід", "заходи", "заходів") + f", ⌀ {fmt_dur(w.total / max(w.visits, 1))}",
            eligible=lambda w: w.visits and w.total / w.visits < 300),
    RoleDef("sticky", "🍯 Липучка", 0xF39C12, "сидів з найбільшою кількістю різних людей (від 3)",
            "Посидів з усіма. Навіть з тими, хто цього не хотів.",
            lambda w: len(w.friends), 3, lambda v, w: plural(v, "людина", "людини", "людей") + " різних"),
    RoleDef("bag", "🥊 Груша модерації", 0xC0392B, "найчастіше викидали / перекидали / глушили (від 2 разів)",
            "Модератори знають його краще, ніж рідна мама.",
            lambda w: w.got_mod, 2, lambda v, w: plural(v, "раз", "рази", "разів") + " під роздачею"),
    RoleDef("slipper", "🩴 Тапок правосуддя", 0x34495E, "модератор з найбільшою кількістю дій (від 2)",
            "Тапок літає швидко і без попередження.",
            lambda w: w.did_mod, 2, lambda v, w: plural(v, "дія", "дії", "дій") + " модерації"),
]


def pick_winner(data: dict[int, Week], d: RoleDef) -> tuple[int, float] | None:
    best = None
    for uid, w in data.items():
        if d.eligible and not d.eligible(w):
            continue
        v = d.value(w)
        if v < d.minimum:
            continue
        rank = (v, -w.first)
        if best is None or rank > best[0]:
            best = (rank, uid, v)
    return (best[1], best[2]) if best else None


def optouts(gid: int) -> set[int]:
    return {r["user_id"] for r in db.q("SELECT user_id FROM role_optout WHERE guild_id=?", (gid,))}


def role_for(guild: discord.Guild, key: str) -> discord.Role | None:
    rows = db.q("SELECT role_id FROM auto_roles WHERE guild_id=? AND key=?", (guild.id, key))
    return guild.get_role(rows[0]["role_id"]) if rows else None


async def ensure_role(guild: discord.Guild, d: RoleDef) -> discord.Role | None:
    role = role_for(guild, d.key)
    if role:
        return role
    try:
        role = await guild.create_role(
            name=d.name, colour=discord.Colour(d.color), permissions=discord.Permissions.none(),
            hoist=False, mentionable=False, reason="Ролі тижня (бот-монітор)",
        )
    except discord.HTTPException as e:
        log.warning("create role %s failed: %s", d.key, e)
        return None
    db.x("INSERT OR REPLACE INTO auto_roles(guild_id, key, role_id) VALUES(?, ?, ?)", (guild.id, d.key, role.id))
    return role


async def apply_roles(guild: discord.Guild) -> tuple[list, list[str]]:
    """Перерахувати лідерів і переставити ролі. → (результати, проблеми)."""
    me = guild.me
    if not me.guild_permissions.manage_roles:
        return [], ["мені бракує права «Керувати ролями»"]
    now = now_ts()
    opted = optouts(guild.id)
    data = {
        uid: w for uid, w in week_data(guild, now).items()
        if uid not in opted and (m := guild.get_member(uid)) and not m.bot
    }
    results, problems = [], []
    for d in ROLE_DEFS:
        role = await ensure_role(guild, d)
        if role is None:
            problems.append(f"не вдалося створити роль {d.name}")
            continue
        if role >= me.top_role:
            problems.append(f"<@&{role.id}> стоїть вище за мою роль — перетягни мою роль вище в налаштуваннях сервера")
            continue
        win = pick_winner(data, d)
        uid = win[0] if win else None
        holders = list(role.members)
        is_new = uid is not None and all(m.id != uid for m in holders)
        try:
            for m in holders:
                if m.id != uid:
                    await m.remove_roles(role, reason="Ролі тижня: ротація")
            if is_new:
                await guild.get_member(uid).add_roles(role, reason="Ролі тижня: ротація")
        except discord.HTTPException as e:
            problems.append(f"<@&{role.id}>: {getattr(e, 'text', '') or e}")
        results.append((d, role, uid, d.show(win[1], data[uid]) if win else "", is_new))
    return results, problems


def roles_embed(results: list, manual: bool) -> discord.Embed:
    e = discord.Embed(color=ACCENT, title="🎭 Ролі тижня" + (" (перерахунок)" if manual else ""))
    lines, empty = [], []
    for d, role, uid, shown, is_new in results:
        if uid is None:
            empty.append(d.name)
            continue
        lines.append(f"<@&{role.id}> → <@{uid}>{' 🆕' if is_new else ''} · {shown}\n-# {d.joke}")
    e.description = "\n".join(lines) or "Цього тижня ніхто не дотягнув до жодної ролі 😴"
    if empty:
        e.add_field(name="Без власника", value=" · ".join(empty)[:1024], inline=False)
    e.set_footer(text=f"Рахується за останні {ROLE_WINDOW} днів · ротація щопонеділка · /roles list")
    return e


def announce_channel(guild: discord.Guild):
    s = db.settings(guild.id)
    if not s:
        return None
    return bot.get_channel(s["summary_channel"] or s["log_channel"] or 0)


async def rotate_and_announce(guild: discord.Guild, manual: bool) -> tuple[list, list[str]]:
    results, problems = await apply_roles(guild)
    channel = announce_channel(guild)
    if results and channel:
        try:
            await channel.send(embed=roles_embed(results, manual), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            problems.append(f"не вдалося написати в {channel.mention}: {e}")
    if problems:
        log.warning("roles in %s: %s", guild.id, problems)
    return results, problems


roles_group = app_commands.Group(name="roles", description="Ролі тижня за статистикою", guild_only=True)


@roles_group.command(name="list", description="Хто зараз носить яку роль і за що її дають")
async def roles_list(inter: discord.Interaction):
    g = inter.guild
    s = db.settings(g.id)
    e = discord.Embed(color=ACCENT, title="🎭 Ролі тижня")
    if not s or not s["roles_enabled"]:
        e.description = "Ролі вимкнені. Адмін може увімкнути: `/roles enable`."
    lines = []
    for d in ROLE_DEFS:
        role = role_for(g, d.key)
        holder = role.members[0].mention if role and role.members else "—"
        lines.append(f"**{d.name}** → {holder}\n-# {d.rule}")
    e.add_field(name="Ролі", value="\n".join(lines[:7]), inline=False)
    e.add_field(name="​", value="\n".join(lines[7:]), inline=False)
    e.set_footer(text=f"Рахується за останні {ROLE_WINDOW} днів · ротація щопонеділка о {SUMMARY_HOUR}:00 · "
                      "не хочеш ролей — /roles optout")
    await inter.response.send_message(embed=e, allowed_mentions=discord.AllowedMentions.none())


@roles_group.command(name="refresh", description="Перерахувати ролі зараз")
@access_check()
async def roles_refresh(inter: discord.Interaction):
    s = db.settings(inter.guild_id)
    if not s or not s["roles_enabled"]:
        return await inter.response.send_message("Ролі вимкнені — спершу `/roles enable`.", ephemeral=True)
    await inter.response.defer(ephemeral=True, thinking=True)
    results, problems = await rotate_and_announce(inter.guild, manual=True)
    given = sum(1 for r in results if r[2])
    text = f"✅ Перераховано: роздано **{given}** з {len(ROLE_DEFS)} ролей."
    if problems:
        text += "\n⚠️ " + "\n⚠️ ".join(problems)
    await inter.followup.send(text, ephemeral=True)


@roles_group.command(name="enable", description="Увімкнути ролі тижня (бот створить ролі й роздасть їх)")
@app_commands.check(_need_manage)
async def roles_enable(inter: discord.Interaction):
    await inter.response.defer(ephemeral=True, thinking=True)
    db.set_setting(inter.guild_id, "roles_enabled", 1)
    results, problems = await rotate_and_announce(inter.guild, manual=True)
    text = (f"✅ Ролі увімкнено: створено {len(results)}, роздано {sum(1 for r in results if r[2])}. "
            f"Далі вони перерозподіляються щопонеділка о {SUMMARY_HOUR}:00.")
    if not announce_channel(inter.guild):
        text += "\nℹ️ Щоб ролі оголошувались — `/setup summary-channel`."
    if problems:
        text += "\n⚠️ " + "\n⚠️ ".join(problems)
    await inter.followup.send(text, ephemeral=True)


@roles_group.command(name="disable", description="Вимкнути ролі тижня і видалити ці ролі з сервера")
@app_commands.check(_need_manage)
async def roles_disable(inter: discord.Interaction):
    await inter.response.defer(ephemeral=True, thinking=True)
    db.set_setting(inter.guild_id, "roles_enabled", 0)
    deleted = 0
    for d in ROLE_DEFS:
        role = role_for(inter.guild, d.key)
        if role:
            try:
                await role.delete(reason=f"/roles disable від {inter.user}")
                deleted += 1
            except discord.HTTPException:
                pass
    db.x("DELETE FROM auto_roles WHERE guild_id=?", (inter.guild_id,))
    await inter.followup.send(f"✅ Ролі тижня вимкнено, видалено {deleted} ролей.", ephemeral=True)


@roles_group.command(name="optout", description="Не брати участь у ролях тижня (ще раз — повернутись)")
async def roles_optout(inter: discord.Interaction):
    gid, uid = inter.guild_id, inter.user.id
    if uid in optouts(gid):
        db.x("DELETE FROM role_optout WHERE guild_id=? AND user_id=?", (gid, uid))
        return await inter.response.send_message("✅ Ти знову береш участь у ролях тижня.", ephemeral=True)
    db.x("INSERT OR IGNORE INTO role_optout(guild_id, user_id) VALUES(?, ?)", (gid, uid))
    mine = [r for d in ROLE_DEFS if (r := role_for(inter.guild, d.key)) and r in inter.user.roles]
    if mine:
        try:
            await inter.user.remove_roles(*mine, reason="/roles optout")
        except discord.HTTPException:
            pass
    await inter.response.send_message(
        "✅ Ролі тижня тобі більше не видаватимуться (статистика рахується далі). Повернутись — `/roles optout` ще раз.",
        ephemeral=True)


# ─── /help ──────────────────────────────────────────────────────────────────

HELP_INTRO = (
    "## 👁️ Монітор голосових каналів\n"
    "Бот стежить за голосовими каналами сервера, веде **журнал подій** і рахує **статистику**: "
    "хто коли заходить, скільки сидить, де і з ким, а також хто кого викидає, перекидає й глушить."
)
HELP_WHAT = (
    "### 📝 Що записується\n"
    "🟢 вхід · 🔴 вихід · 🔀 перехід в інший канал · ⏱️ скільки людина просиділа\n"
    "🔇 мікрофон · 🙉 звук · 📺 стрім · 📷 камера\n"
    "👢 **хто кого викинув** · ↪️ **хто кого перекинув** · 🔇 **хто кого заглушив / вимкнув звук**\n"
    "-# Ботів не рахує. Вмикання й вимикання мікрофона йде лише в статистику й `/history`, у журнал — ні, щоб не засмічувати."
)
HELP_HOW = (
    "### ⚙️ Як це працює\n"
    "• Discord сам повідомляє ботові про кожну зміну в голосових — бот записує її в базу "
    "і за 2 секунди пише рядок у закритий канал **#voice-logs**.\n"
    "• **Хто саме** викинув / перекинув / заглушив — бот дивиться в **журнал аудиту** сервера. "
    "Discord склеює однакові дії модератора в один запис, тож бот зіставляє їх за часом; "
    "якщо не вийшло — у журналі буде «хтось».\n"
    "• Щопонеділка о 10:00 (Київ) — **тижневий підсумок**: топ, пікова година, модерація.\n"
    "• Поки бот вимкнений — нічого не рахується. Історії до появи бота на сервері немає."
)
HELP_STATS = (
    "### 📊 Статистика\n"
    "`/stats [@людина]` — загальний час, заходи, найдовша сесія, улюблені канали, % з вимкненим мікро, "
    "стріми, що з людиною робили модератори і що робила вона\n"
    "`/top` — хто найбільше сидить\n"
    "`/online` — хто зараз у голосових і з якого часу\n"
    "`/history [@людина] [кількість]` — останні події\n"
    "`/activity [@людина]` — у які години й дні тижня найактивніше\n"
    "`/moderation` — хто кого викидав, перекидав, глушив\n"
    "`/summary` — підсумок по серверу (як щотижневий)\n"
    "-# У більшості команд можна вибрати період: 24 години · тиждень · місяць · весь час."
)
HELP_SETUP = (
    "### 🔧 Налаштування · потрібне право «Керувати сервером»\n"
    "`/setup log-channel [#канал]` — куди писати журнал; без каналу бот створить закритий **#voice-logs**\n"
    "`/setup role-add @роль` — дати ролі доступ до статистики (і бот відкриє їй журнал)\n"
    "`/setup role-remove @роль` — забрати доступ\n"
    "`/setup summary-channel [#канал]` — публічний канал для підсумку, ролей і досягнень; без каналу бот створить **#статистика**\n"
    "`/setup show` — поточні налаштування й чи вистачає ботові прав"
)
HELP_ROLES = (
    "### 🎭 Ролі тижня\n"
    "Щопонеділка бот дивиться на останні 7 днів і роздає 13 ролей лідерам: 🛋️ Диван Войсович, "
    "🦇 Вампір без пульсу, 🐓 Пєтушок, 🥔 Мовчазна картопля, 🩴 Тапок правосуддя та інші. "
    "Одна роль — одна людина, але в людини може бути кілька ролей.\n"
    "`/roles list` — хто що носить і за що · `/roles optout` — не брати участь\n"
    "`/roles enable` · `/roles disable` · `/roles refresh` — для адмінів"
)
HELP_ACCESS = (
    "-# 🔒 Статистику бачать адміни, люди з правом «Керувати сервером» і ролі з `/setup role-add`. "
    "Відповіді на команди бачиш лише ти."
)


class MonHelpLayout(discord.ui.LayoutView):
    def __init__(self):
        super().__init__(timeout=None)
        sep = discord.ui.Separator
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay(HELP_INTRO), sep(),
            discord.ui.TextDisplay(HELP_WHAT), sep(),
            discord.ui.TextDisplay(HELP_HOW), sep(),
            discord.ui.TextDisplay(HELP_STATS), sep(),
            discord.ui.TextDisplay(HELP_ROLES), sep(),
            discord.ui.TextDisplay(HELP_SETUP), sep(),
            discord.ui.TextDisplay(HELP_ACCESS),
            accent_color=ACCENT,
        ))


@bot.tree.command(name="monhelp", description="Що робить бот-монітор і як ним користуватись")
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def monhelp_cmd(inter: discord.Interaction):
    await inter.response.send_message(view=MonHelpLayout(), ephemeral=True)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s",
    )
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN не задано (.env)")
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
