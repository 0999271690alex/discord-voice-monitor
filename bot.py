"""Voice monitor: журнал і статистика голосових каналів Discord.

Пише кожну подію (вхід, вихід, перехід, мікрофон, звук, стрім, камера, дії модераторів)
у лог-канал і в SQLite, а з бази рахує статистику: хто скільки сидить, коли, де.
Хто кого заглушив / викинув / перекинув — бот дізнається з журналу аудиту сервера.
"""

import asyncio
import datetime as dt
import io
import itertools
import json
import logging
import math
import os
import random
import re
import signal
import sqlite3
import xml.etree.ElementTree as ET
import time
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import httpx

import fun
import cs
import freegames
import kino
import kino_auto_state
import kino_engine
import srvmon
import kinorecs
import musiccontrol
import pubg
import pubgdata
import statham
import steam
import rustnames
import ruststats
import wot

log = logging.getLogger("voicemon")
logging.getLogger("httpx").setLevel(logging.WARNING)   # інакше в журнал летять URL разом із ключами API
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
SUMMARY_DAY = int(os.getenv("SUMMARY_DAY", "6")) % 7   # 0 — понеділок … 6 — неділя
SUMMARY_HOUR = int(os.getenv("SUMMARY_HOUR", "20"))   # о цій годині цього дня — тижневий підсумок
SUMMARY_EVERY = ["щопонеділка", "щовівторка", "щосереди", "щочетверга", "щоп'ятниці", "щосуботи", "щонеділі"][SUMMARY_DAY]
SUMMARY_WHEN = f"{SUMMARY_EVERY} о {SUMMARY_HOUR}:00"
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
CREATE TABLE IF NOT EXISTS achievements(guild_id INTEGER, user_id INTEGER, key TEXT, ts INTEGER,
    PRIMARY KEY(guild_id, user_id, key));
CREATE TABLE IF NOT EXISTS records(guild_id INTEGER, key TEXT, value REAL, user_id INTEGER, ts INTEGER,
    PRIMARY KEY(guild_id, key));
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
                           ("settings", "last_roles INTEGER DEFAULT 0"),
                           ("settings", "ach_channel INTEGER"),
                           ("sessions", "video INTEGER DEFAULT 0"),
                           ("achievements", "fake INTEGER DEFAULT 0")):   # 🎭 видані для приколу, не зароблені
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
steam.migrate(db.c)
db.c.executescript(ruststats.SCHEMA)
db.c.executescript(wot.SCHEMA)
db.c.executescript(pubg.SCHEMA)
db.c.executescript(cs.SCHEMA)
db.c.executescript("""
CREATE TABLE IF NOT EXISTS steam_ach(steam_id TEXT, appid INTEGER, name TEXT, done INTEGER, total INTEGER,
    forever INTEGER, ts INTEGER, PRIMARY KEY(steam_id, appid));
CREATE TABLE IF NOT EXISTS steam_ach_got(steam_id TEXT, appid INTEGER, api TEXT, unlock INTEGER,
    PRIMARY KEY(steam_id, appid, api));
CREATE TABLE IF NOT EXISTS steam_app(appid INTEGER PRIMARY KEY, total INTEGER, avg REAL, ts INTEGER);
CREATE TABLE IF NOT EXISTS steam_cats(appid INTEGER PRIMARY KEY, cats TEXT, ts INTEGER);
CREATE TABLE IF NOT EXISTS steam_ach_pct(appid INTEGER, api TEXT, pct REAL, PRIMARY KEY(appid, api));
CREATE TABLE IF NOT EXISTS levels(guild_id INTEGER, user_id INTEGER, level INTEGER, PRIMARY KEY(guild_id, user_id));
""")


# ─── Хто зараз у голосових: відкриті сесії ──────────────────────────────────

@dataclass
class Seg:
    row: int
    channel_id: int
    start: int
    since: dict = field(default_factory=dict)    # прапорець → коли увімкнувся
    total: dict = field(default_factory=lambda: {"muted": 0, "deafened": 0, "streaming": 0, "video": 0})
    mute_since: int | None = None                # з якого моменту безперервно в муті (для досягнення)
    talk_since: int | None = None                # з якого моменту без муту й без вимкненого звуку
    best_talk: int = 0                           # найдовший такий відрізок у цій сесії

    def talk_until(self, ts: int) -> int:
        return max(self.best_talk, ts - self.talk_since if self.talk_since is not None else 0)


def flags(state: discord.VoiceState) -> dict[str, bool]:
    return {
        "muted": bool(state.self_mute or state.mute),
        "deafened": bool(state.self_deaf or state.deaf),
        "streaming": bool(state.self_stream),
        "video": bool(state.self_video),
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
        seg.mute_since = None if talking(state) else ts
        self.open[(gid, uid)] = seg

    def resume(self, gid: int, uid: int, row: int, channel_id: int, start: int, state: discord.VoiceState, ts: int) -> None:
        """Продовжити сесію, закриту рестартом бота: той самий рядок, той самий початок."""
        prev = db.q("SELECT muted, deafened, streaming, video, best_talk FROM sessions WHERE id=?", (row,))
        db.x("UPDATE sessions SET end=NULL WHERE id=?", (row,))
        seg = Seg(row, channel_id, start)
        if prev:   # те, що вже набралося до розриву, не губимо
            seg.total = {k: prev[0][k] or 0 for k in ("muted", "deafened", "streaming", "video")}
            seg.best_talk = prev[0]["best_talk"] or 0
        seg.since = {k: ts for k, on in flags(state).items() if on}
        seg.talk_since = ts if talking(state) else None
        seg.mute_since = None if talking(state) else ts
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
            seg.mute_since = None
            if seg.talk_since is None:
                seg.talk_since = ts
        else:
            if seg.mute_since is None:
                seg.mute_since = ts
            if seg.talk_since is not None:
                seg.best_talk = seg.talk_until(ts)
                seg.talk_since = None

    def live(self, key, ts: int) -> dict[str, int]:
        seg = self.open.get(key)
        if not seg:
            return {"muted": 0, "deafened": 0, "streaming": 0, "video": 0, "best_talk": 0}
        out = {k: v + (ts - seg.since[k] if k in seg.since else 0) for k, v in seg.total.items()}
        out["best_talk"] = seg.talk_until(ts)
        return out

    def save(self, ts: int) -> None:
        """Лічильники відкритих сесій — у базу: після рестарту resume() бере їх звідти, а не з нуля."""
        for key, seg in self.open.items():
            v = self.live(key, ts)
            db.x("UPDATE sessions SET muted=?, deafened=?, streaming=?, video=?, best_talk=? WHERE id=?",
                 (v["muted"], v["deafened"], v["streaming"], v["video"], v["best_talk"], seg.row))

    def stop(self, key, ts: int) -> int | None:
        seg = self.open.pop(key, None)
        if not seg:
            return None
        for k, t0 in seg.since.items():
            seg.total[k] += ts - t0
        db.x(
            "UPDATE sessions SET end=?, muted=?, deafened=?, streaming=?, video=?, best_talk=? WHERE id=?",
            (ts, seg.total["muted"], seg.total["deafened"], seg.total["streaming"], seg.total["video"],
             seg.talk_until(ts), seg.row),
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
        intents.guild_messages = True   # посилання на торенти в кінозалі
        intents.dm_messages = True      # …або в ЛС боту
        # Message Content Intent (привілейований) — лише якщо ввімкнений на порталі розробника; без нього
        # бот бачить текст тільки в ЛС і коли його згадали (@mon посилання)
        intents.message_content = os.getenv("KINO_READ_CHAT") == "1"
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.watching, name="голосові канали · /monhelp"),  # = DEFAULT_ACTIVITY
        )
        self.booted = False
        self.pending: dict[int, list[tuple[int, int, str]]] = {}  # guild → (час, порядок, рядок) для лог-каналу
        self.seq = itertools.count()                       # порядок подій, щоб журнал не плутав «вийшов/зайшов»
        self.boot_ts = 0                                   # коли бот стартував
        self.boot_last = 0                                 # останній «пульс» перед стартом
        self.boot_prev: dict[tuple[int, int], int] = {}    # (guild, user) → канал, де людина була до перезапуску
        self.boot_open: dict[tuple[int, int], tuple[int, int, int]] = {}   # (guild, user) → (рядок, канал, початок)
        self.first_seen: dict[tuple[int, int], int | None] = {}  # (guild, user) → канал на момент першої події після старту
        self.announce: dict[int, list[str]] = {}           # guild → оголошення (досягнення, рекорди)
        self.last_left: dict[tuple[int, int], int] = {}    # (guild, user) → коли вийшов з войсу
        self.trap_joins: dict[tuple[int, int], list[int]] = {}   # (guild, user) → коли заходив у «10й» (ачівка 😈 666)
        self.trap_from: dict[tuple[int, int], int] = {}          # (guild, user) → id каналу, з якого потрапив у «10й»
        self.audit_seen: dict[int, dict[int, int]] = {}    # guild → {id запису аудиту: врахована к-сть}
        self.audit_lock: dict[int, asyncio.Lock] = {}

    async def setup_hook(self) -> None:
        try:   # systemctl stop/restart шле SIGTERM: без обробника процес гине, не записавши лічильники
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, self.on_sigterm)
        except NotImplementedError:   # Windows: локальний запуск
            pass
        # Закрити сесії, що лишились відкритими, ще ДО того, як прийдуть перші події з Discord
        # (раніше це робилось в on_ready, і події перших секунд після старту губились).
        self.boot_ts = now_ts()
        self.boot_last = int(db.meta("last_alive") or self.boot_ts)
        self.boot_prev = {(r["guild_id"], r["user_id"]): r["channel_id"]
                          for r in db.q("SELECT guild_id, user_id, channel_id FROM sessions WHERE end IS NULL")}
        # сесії, які можна продовжити після короткого рестарту (людина досі в тому ж каналі)
        self.boot_open = {(r["guild_id"], r["user_id"]): (r["id"], r["channel_id"], r["start"])
                          for r in db.q("SELECT id, guild_id, user_id, channel_id, start FROM sessions WHERE end IS NULL")}
        db.x("UPDATE sessions SET end = MAX(start, ?) WHERE end IS NULL", (self.boot_last,))
        db.x("UPDATE presence SET end = MAX(start, ?) WHERE end IS NULL", (self.boot_last,))
        # Ігри не закриваємо: якщо після рестарту людина грає в те саме, steam_poll продовжить старий запис.
        self.add_dynamic_items(SeedBtn)               # кнопки «лишити / прибрати» під попередженням про роздачу
        self.tree.add_command(setup_group)
        self.tree.add_command(steam_group)
        self.tree.add_command(wot_group)
        self.tree.add_command(pubg_group)
        self.tree.add_command(cs_group)
        self.tree.add_command(roles_group)
        self.tree.add_command(music_group)
        self.tree.add_command(birthday_group)
        self.tree.add_command(kino_group)
        synced = await self.tree.sync()
        log.info("synced %d slash commands", len(synced))
        flush_logs.start()
        heartbeat.start()
        weekly_summary.start()
        progress_loop.start()
        steam_poll.start()
        rust_poll.start()
        wot_poll.start()
        free_poll.start()
        pubg_poll.start()
        cs_poll.start()
        steam_ach_poll.start()
        steam_cats_poll.start()
        birthday_loop.start()
        kino_loop.start()
        autoseed_loop.start()
        kino_live_loop.start()
        srvmon.setup(self, db, kino, kino_engine)       # стан сервера: звіт щодня о 10:00 і тривоги


    def save_state(self) -> None:
        ts = now_ts()
        db.set_meta("last_alive", ts)  # точний момент вимкнення — щоб знати, що пропущено
        tracker.save(ts)

    def on_sigterm(self) -> None:
        """Записати лічильники й завершитись так само, як і без обробника (одразу, нічого не чекаючи)."""
        try:
            if self.booted:   # ще не підключились — зберігати нічого, а свіжий «пульс» зіпсував би звіт про простій
                self.save_state()
        except Exception:  # noqa: BLE001 — вимкнутись треба в будь-якому разі
            log.exception("стан перед вимкненням не збережено")
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.raise_signal(signal.SIGTERM)

    async def close(self) -> None:
        self.save_state()
        await super().close()


bot = MonitorBot()


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


_tasks: set[asyncio.Task] = set()


def record(gid: int, ts: int, kind: str, user: int, actor: int | None = None,
           ch: int | None = None, other: int | None = None, dur: int | None = None,
           seq: int | None = None, note: str = "") -> None:
    db.x(
        "INSERT INTO events(guild_id, ts, kind, user_id, actor_id, channel_id, other_channel_id, duration)"
        " VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
        (gid, ts, kind, user, actor, ch, other, dur),
    )
    if kind in QUIET_KINDS:
        return  # лише в базу — щоб журнал не тонув у перемиканнях мікрофона
    bot.pending.setdefault(gid, []).append(
        (ts, next(bot.seq) if seq is None else seq, f"-# <t:{ts}:T>{note}\n{describe(kind, user, actor, ch, other, dur)}"))


WEB_URL = os.getenv("WEB_URL", "").rstrip("/")


def site_view(path: str = "/", label: str = "📊 Відкрити на сайті") -> discord.ui.View | None:
    """Кнопка-посилання на сайт статистики (якщо сайт налаштований)."""
    if not WEB_URL.startswith("https://"):
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=WEB_URL + path))
    return view


def site(path: str = "/", label: str = "📊 Відкрити на сайті") -> dict:
    """{"view": кнопка} для send/send_message, або {} якщо сайту немає."""
    view = site_view(path, label)
    return {"view": view} if view else {}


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
                seen.setdefault(e.id, getattr(e.extra, "count", None) or 1)
        except discord.HTTPException as err:
            log.warning("audit seed failed in %s: %s", guild.id, err)


async def find_actor(guild: discord.Guild, action: discord.AuditLogAction, ts: int,
                     target: int | None = None, channel: int | None = None,
                     change: str | None = None, bots_only: bool = False) -> int | None:
    """Знайти модератора в журналі аудиту.

    Discord склеює однакові дії (переміщення / відключення) в один запис із лічильником,
    і не каже, кого саме. Тому дивимось, у якого запису зріс лічильник, і «витрачаємо» +1.
    bots_only — «витрачати» лише записи, зроблені ботом (пастка «10й»: дії модераторів-людей не чіпаємо).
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
            if bots_only and not (e.user and e.user.bot):
                continue
            if channel and getattr(e.extra, "channel", None) and e.extra.channel.id != channel:
                continue
            seen[e.id] = (used or 0) + 1
            return e.user.id if e.user else None
    return None


async def resolve_leave(member: discord.Member, channel: discord.abc.Connectable, ts: int, dur: int | None, seq: int):
    actor = await find_actor(member.guild, discord.AuditLogAction.member_disconnect, ts)
    record(member.guild.id, ts, "kick" if actor else "leave", member.id, actor, channel.id, None, dur, seq=seq)


async def resolve_switch(member: discord.Member, old, new, ts: int, seq: int):
    actor = await find_actor(member.guild, discord.AuditLogAction.member_move, ts, channel=new.id)
    if actor == member.id:
        actor = None  # перетягнув сам себе — це звичайний перехід, а не модерація
    record(member.guild.id, ts, "move" if actor else "switch", member.id, actor, new.id, old.id, seq=seq)


async def resolve_server_flag(member: discord.Member, kind: str, change: str, ts: int, ch: int, seq: int):
    actor = await find_actor(member.guild, discord.AuditLogAction.member_update, ts, target=member.id, change=change)
    record(member.guild.id, ts, kind, member.id, actor, ch, seq=seq)


# — події —

async def report_downtime(guild: discord.Guild) -> None:
    """Що сталося, поки бот перезапускався: хто куди перейшов, вийшов чи зайшов, і хто з модераторів це зробив.

    Порівнюємо, де людина була до вимкнення, з тим, де вона опинилась після старту, а дії модераторів
    беремо з журналу аудиту за час простою.
    """
    gid, since, upto = guild.id, bot.boot_last, bot.boot_ts + 1
    traps = {ch.id for ch in [*guild.voice_channels, *guild.stage_channels] if is_trap(ch)}
    now_in = {m.id: ch.id for ch in [*guild.voice_channels, *guild.stage_channels] for m in ch.members if not m.bot}
    before_ = {uid: ch for (g, uid), ch in bot.boot_prev.items() if g == gid and ch not in traps}
    after_ = {}
    for uid in set(before_) | set(now_in):
        after_[uid] = bot.first_seen[(gid, uid)] if (gid, uid) in bot.first_seen else now_in.get(uid)
        if after_[uid] in traps:     # «10й» у стату не йде: для журналу людина там, де була до пастки (або ніде)
            after_[uid] = before_.get(uid)
    moved = {uid for uid in after_ if before_.get(uid) and after_[uid] and before_[uid] != after_[uid]}
    left = [uid for uid in before_ if not after_.get(uid)]
    joined = [uid for uid in after_ if after_[uid] and not before_.get(uid) and (gid, uid) not in bot.first_seen]
    if not (moved or left or joined):
        return

    # дії модераторів за час простою
    actors: dict[str, list[tuple[int, int, int | None]]] = {"move": [], "kick": []}  # (час, хто, канал)
    if guild.me.guild_permissions.view_audit_log:
        await asyncio.sleep(1.5)
        seen = bot.audit_seen.setdefault(gid, {})
        for kind, action in (("move", discord.AuditLogAction.member_move),
                             ("kick", discord.AuditLogAction.member_disconnect)):
            try:
                entries = [e async for e in guild.audit_logs(limit=25, action=action)]
            except discord.HTTPException as err:
                log.warning("audit fetch failed: %s", err)
                continue
            for e in reversed(entries):  # від старіших до новіших
                created = int(e.created_at.timestamp())
                if not (since <= created <= upto) or not e.user:
                    continue
                count = getattr(e.extra, "count", None) or 1
                ch = getattr(getattr(e.extra, "channel", None), "id", None)
                for _ in range(count - seen.get(e.id, 0)):
                    actors[kind].append((created, e.user.id, ch, e.id))

    note = " · поки бот перезапускався"
    for uid in sorted(moved):
        hit = next((a for a in actors["move"] if a[2] == after_[uid]), None)
        if hit:
            actors["move"].remove(hit)
            bot.audit_seen[gid][hit[3]] = bot.audit_seen[gid].get(hit[3], 0) + 1
        actor = hit[1] if hit and hit[1] != uid else None
        record(gid, hit[0] if hit else upto, "move" if actor else "switch", uid, actor,
               after_[uid], before_[uid], note=note)
    if actors["kick"] and len(actors["kick"]) != len(left):
        # Discord не каже, кого саме викинули, а вийшло більше/менше людей — не вгадуємо
        for created, actor, _, eid in actors["kick"]:
            bot.audit_seen[gid][eid] = bot.audit_seen[gid].get(eid, 0) + 1
            bot.pending.setdefault(gid, []).append((created, next(bot.seq),
                f"-# <t:{created}:T>{note}\n👢 <@{actor}> **викидає** когось із войсу"))
        actors["kick"] = []
    for uid in left:
        hit = actors["kick"].pop(0) if actors["kick"] else None
        if hit:
            bot.audit_seen[gid][hit[3]] = bot.audit_seen[gid].get(hit[3], 0) + 1
        record(gid, hit[0] if hit else upto, "kick" if hit else "leave", uid, hit[1] if hit else None,
               before_[uid], note=note)
    for uid in joined:
        record(gid, upto, "join", uid, None, after_[uid], note=note)


RECONNECT = 10             # с: вихід і вхід у той самий канал за цей час — перепідключення, а не нова сесія
SESSION_RESUME = 30 * 60   # бот лежав менше пів години, а людина в тому ж каналі — сесія триває, а не починається заново


def reconcile(guild: discord.Guild) -> None:
    """Звірити відкриті сесії з тим, хто реально сидить у голосових (після старту / реконекту)."""
    ts = now_ts()
    present = {
        m.id: (ch, m.voice)
        for ch in [*guild.voice_channels, *guild.stage_channels]
        for m in ch.members
        if not m.bot and m.voice
    }
    # «10й» у стату не йде: сесій там не відкриваємо. Хто сидить у пастці з відкритою сесією іншого
    # каналу (засідка), для статистики й далі в тому каналі — сесію не чіпаємо.
    for (gid, uid) in [k for k in tracker.open if k[0] == guild.id]:
        seg = tracker.open[(gid, uid)]
        if is_trap(guild.get_channel(seg.channel_id)):
            drop_trap_seg((gid, uid))                # стара сесія в «10й» (до виправлення) — геть, без рахунку
        elif uid not in present:
            tracker.stop((gid, uid), ts)
        elif is_trap(present[uid][0]):
            tracker.update((gid, uid), present[uid][1], ts)   # лише прапорці (мікрофон/звук), час — того каналу
        elif present[uid][0].id != seg.channel_id:
            tracker.stop((gid, uid), ts)
    for (gid, uid), old in [(k, v) for k, v in bot.boot_open.items() if k[0] == guild.id]:
        if is_trap(guild.get_channel(old[1])):       # сесія в «10й», закрита рестартом, — теж не рахується
            bot.boot_open.pop((gid, uid), None)
            db.x("DELETE FROM sessions WHERE id=?", (old[0],))
            log.info("видалено сесію в «10й» (рядок %s, user %s)", old[0], uid)
    for uid, (ch, state) in present.items():
        key = (guild.id, uid)
        if key in tracker.open:
            continue
        old = bot.boot_open.pop(key, None)
        fresh = old and ts - bot.boot_last < SESSION_RESUME
        if is_trap(ch):
            if fresh:                                # рестарт посеред засідки: сесія того каналу триває
                tracker.resume(guild.id, uid, old[0], old[1], old[2], state, ts)
                bot.trap_from[key] = old[1]
            continue
        if fresh and old[1] == ch.id:
            tracker.resume(guild.id, uid, old[0], ch.id, old[2], state, ts)
        else:
            tracker.start(guild.id, uid, ch.id, state, ts)
    for key in [k for k in bot.trap_from if k[0] == guild.id]:   # вже не в «10й» — забути, звідки потрапив
        if key[1] not in present or not is_trap(present[key[1]][0]):
            bot.trap_from.pop(key, None)


@bot.event
async def on_ready():
    first = not bot.booted
    bot.booted = True
    for g in bot.guilds:
        if first:
            try:
                await report_downtime(g)
            except Exception:  # noqa: BLE001 — це лише доповнення журналу
                log.exception("downtime report failed in %s", g.id)
        reconcile(g)
        reconcile_presence(g)
        await seed_audit(g)
        if first:
            await ensure_statham_channel(g)
            try:
                if bot.intents.message_content:
                    await ensure_music_hint(g)
                else:
                    log.warning("music chat: KINO_READ_CHAT не 1 — бот не бачить текст повідомлень, підказку в #%s не ставлю", MUSIC_CHAT)
            except Exception:  # noqa: BLE001 — підказка не варта падіння on_ready
                log.exception("music hint failed in %s", g.id)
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


RENAME_ROLE = "Антон"   # службова роль-сигнал для ачівки 🧻 Гандон (adminbot дає на кілька секунд і забирає)
SKELETON_ROLE = "💀"   # роль-скелетик; її дає адмін-бот після засідки на того, хто з Чорною міткою


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if after.bot:
        return
    got = {r.name for r in after.roles} - {r.name for r in before.roles}
    if RENAME_ROLE in got:       # adminbot на мить дає цю роль тому, хто сім разів перейменував «10й»
        try:
            check_achievements(after.guild, after.id, anton=True)
        except Exception:  # noqa: BLE001
            log.exception("anton achievement failed")
    if SKELETON_ROLE in got:
        try:
            check_achievements(after.guild, after.id, cursed=True)
        except Exception:  # noqa: BLE001
            log.exception("cursed achievement failed")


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
    seq = next(bot.seq)
    bot.first_seen.setdefault(key, before.channel.id if before.channel else None)

    # «10й» — пастка адмін-бота: те, що там відбувається, у стату не йде. Хто туди потрапив з іншого каналу
    # (засідка Чорної мітки), для статистики так і сидить у тому каналі; викидання й перекидання ботом —
    # не «кік» і не «переміщення». Записи в аудиті від адмін-бота «з'їдаємо», щоб не приписати їх модераторам.
    # Сесію в «10й» ніколи не відкриваємо; відкрита сесія під час пастки — це сесія каналу, звідки людину
    # туди закинули (вона ж і є «звідки», навіть якщо trap_from загубився після рестарту).
    # «З'їдаємо» лише записи аудиту від ботів, щоб не проковтнути дію справжнього модератора.
    trap_b, trap_a = is_trap(before.channel), is_trap(after.channel)
    if trap_a or trap_b:
        seg = tracker.open.get(key)
        if seg and is_trap(g.get_channel(seg.channel_id)):
            drop_trap_seg(key)                       # стара сесія в «10й» (до виправлення) — без рахунку
            seg = None
        if trap_a and trap_b:                        # усередині «10й»: лише прапорці відкритої сесії (якщо є)
            tracker.update(key, after, ts)
            return
        if trap_a:                                   # зайшов / закинули в «10й»
            if before.channel:
                bot.trap_from[key] = before.channel.id
                spawn(find_actor(g, discord.AuditLogAction.member_move, ts, channel=after.channel.id, bots_only=True))
            tracker.update(key, after, ts)           # сесія того каналу триває; мікрофон/звук — актуальні
            trap_try(g, member.id, ts)
            return
        # вийшов з «10й»
        hint = bot.trap_from.pop(key, None)
        frm_id = seg.channel_id if seg else hint
        frm = (g.get_channel(frm_id) or discord.Object(frm_id)) if frm_id else None
        spawn(find_actor(g, discord.AuditLogAction.member_move if after.channel else discord.AuditLogAction.member_disconnect,
                         ts, channel=after.channel.id if after.channel else None, bots_only=True))
        if after.channel is not None and frm_id == after.channel.id:
            if seg:
                tracker.update(key, after, ts)       # повернули туди, де був, — сесія й не переривалась
            else:
                tracker.start(g.id, member.id, after.channel.id, after, ts)   # сесія загубилась — тихо продовжуємо
            return
        if not seg:
            frm = None                               # нічого відкритого не було — для стати він «нізвідки»
            if after.channel is None:
                return                               # був лише в «10й» — нічого й не було
        dur = tracker.stop(key, ts) if seg else None
        if after.channel is None:                    # сам пішов у «10й» з каналу, і його викинуло — просто вийшов
            record(g.id, ts, "leave", member.id, None, frm.id, None, dur, seq=seq)
        else:                                        # з «10й» — в інший канал: як перехід з того, де був (або вхід)
            tracker.start(g.id, member.id, after.channel.id, after, ts)
            if frm is None:
                record(g.id, ts, "join", member.id, None, after.channel.id)
            else:
                record(g.id, ts, "switch", member.id, None, after.channel.id, frm.id, seq=seq)
        try:
            after_voice_change(g, member.id, frm, after.channel, dur, ts)
        except Exception:  # noqa: BLE001
            log.exception("achievements/records failed")
        return

    if before.channel != after.channel:
        dur = tracker.stop(key, ts) if before.channel else None
        if after.channel:
            # перепідключення (вийшов і за кілька секунд зайшов у той самий канал) — та сама сесія
            prev = db.q("SELECT id, start FROM sessions WHERE guild_id=? AND user_id=? AND channel_id=? AND end>=?"
                        " ORDER BY end DESC LIMIT 1", (g.id, member.id, after.channel.id, ts - RECONNECT))
            if before.channel is None and prev:
                tracker.resume(g.id, member.id, prev[0]["id"], after.channel.id, prev[0]["start"], after, ts)
            else:
                tracker.start(g.id, member.id, after.channel.id, after, ts)
        if before.channel is None:
            record(g.id, ts, "join", member.id, None, after.channel.id)
        elif after.channel is None:
            spawn(resolve_leave(member, before.channel, ts, dur, seq))
        else:
            spawn(resolve_switch(member, before.channel, after.channel, ts, seq))
        try:
            after_voice_change(g, member.id, before.channel, after.channel, dur, ts)
        except Exception:  # noqa: BLE001 — досягнення не мають ламати журнал
            log.exception("achievements/records failed")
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
        spawn(resolve_server_flag(member, "server_mute" if after.mute else "server_unmute", "mute", ts, ch, seq))
    if before.deaf != after.deaf:
        spawn(resolve_server_flag(member, "server_deaf" if after.deaf else "server_undeaf", "deaf", ts, ch, seq))
    if before.self_stream != after.self_stream:
        record(g.id, ts, "stream_on" if after.self_stream else "stream_off", member.id, ch=ch)
    if before.self_video != after.self_video:
        record(g.id, ts, "video_on" if after.self_video else "video_off", member.id, ch=ch)


# — фонові задачі —

@tasks.loop(seconds=LOG_FLUSH)
async def flush_logs():
    for gid in list(bot.announce):  # досягнення й рекорди — у публічний канал
        lines = bot.announce.pop(gid)
        guild = bot.get_guild(gid)
        channel = ach_channel(guild) if guild else None
        if channel:
            for i in range(0, len(lines), 10):
                await _send(channel, "\n".join(lines[i:i + 10]))
    for gid in list(bot.pending):
        lines = [text for _, _, text in sorted(bot.pending.pop(gid))]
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
    ts = now_ts()
    db.set_meta("last_alive", ts)
    if bot.is_ready() and not bot.is_closed():  # для сторожа: бот не просто живий, а й на зв'язку з Discord
        db.set_meta("gateway_alive", now_ts())
    tracker.save(ts)      # щоб і різке вбивство (SIGKILL, живлення) не стерло мут, стрім і камеру тих, хто сидить


@tasks.loop(minutes=10)
async def weekly_summary():
    local = dt.datetime.now(TZ)
    if local.weekday() != SUMMARY_DAY or local.hour < SUMMARY_HOUR:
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
            e, f = await summary_with_chart(g, 7)
            if f and not channel.permissions_for(g.me).attach_files:
                e.set_image(url=None)
                f = None
            extra = {"file": f} if f else {}
            await channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none(), **site("/?p=7", "📊 Уся статистика тижня"), **extra)
            await send_leaderboard(channel, g, 7)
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


@tasks.loop(minutes=5)
async def progress_loop():
    """Досягнення, що «дозрівають» під час сесії (марафон, мовчання, години), і щоденні рекорди."""
    for (gid, uid) in list(tracker.open):
        guild = bot.get_guild(gid)
        if guild:
            try:
                check_achievements(guild, uid)
            except Exception:  # noqa: BLE001
                log.exception("achievement check failed")
    # кінозал: перегляди пише сайт — перевіряємо ачівки тих, хто дивився з минулої перевірки
    try:
        last = int(db.meta("kino_ach_ts") or 0)
        cut = now_ts()
        for r in db.q("SELECT DISTINCT w.uid, k.guild_id FROM kino_watch w JOIN kino_items k ON k.id=w.item_id "
                      "WHERE w.ts>=?", (last - 60,)):
            guild = bot.get_guild(r["guild_id"])
            if guild and guild.get_member(r["uid"]):
                check_achievements(guild, r["uid"])
        db.set_meta("kino_ach_ts", str(cut))
    except Exception:  # noqa: BLE001
        log.exception("kino achievements check failed")
    for g in bot.guilds:
        try:
            await sync_ach_roles(g)
        except Exception:  # noqa: BLE001
            log.exception("achievement roles failed in %s", g.id)
    today = dt.datetime.now(TZ).date().isoformat()
    for g in bot.guilds:
        if db.meta(f"daily:{g.id}") != today:
            db.set_meta(f"daily:{g.id}", today)
            try:
                daily_records(g)
            except Exception:  # noqa: BLE001
                log.exception("daily records failed")


@progress_loop.before_loop
@weekly_summary.before_loop
@heartbeat.before_loop
@flush_logs.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


# ─── Графіки (matplotlib) ───────────────────────────────────────────────────

CHART_BG, CHART_FG, CHART_GRID = "#2b2d31", "#dbdee1", "#3f4147"
CHART_A, CHART_B = "#ff4d6d", "#5865f2"


def _plt():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    return plt


def _style(ax, title: str) -> None:
    ax.set_facecolor(CHART_BG)
    ax.set_title(title, color=CHART_FG, fontsize=11, loc="left")
    ax.tick_params(colors=CHART_FG, labelsize=8)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(CHART_GRID)
    ax.grid(axis="y", color=CHART_GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def _png(fig) -> bytes:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=110, facecolor=CHART_BG, bbox_inches="tight")
    _plt().close(fig)
    return buf.getvalue()


def chart_activity(hours: list[float], wdays: list[float], title: str = "") -> bytes:  # заголовок — в embed
    plt = _plt()
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(10, 3.3), gridspec_kw={"width_ratios": [3, 1.2]})
    fig.patch.set_facecolor(CHART_BG)
    peak = max(range(24), key=hours.__getitem__)
    a1.bar(range(24), [h / 3600 for h in hours],
           color=[CHART_A if i == peak else CHART_B for i in range(24)], width=0.8)
    a1.set_xticks(range(0, 24, 2), [f"{h:02d}" for h in range(0, 24, 2)])
    _style(a1, "По годинах доби, год")
    best = max(range(7), key=wdays.__getitem__)
    a2.bar(WEEKDAYS, [d / 3600 for d in wdays], color=[CHART_A if i == best else CHART_B for i in range(7)])
    _style(a2, "По днях тижня, год")
    return _png(fig)


def chart_daily(days: dict[dt.date, float], start: dt.date, end: dt.date, title: str) -> bytes:
    plt = _plt()
    dates = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    vals = [days.get(d, 0) / 3600 for d in dates]
    fig, ax = plt.subplots(figsize=(10, 3))
    fig.patch.set_facecolor(CHART_BG)
    peak = max(range(len(vals)), key=vals.__getitem__) if vals else -1
    ax.bar(range(len(dates)), vals, color=[CHART_A if i == peak else CHART_B for i in range(len(dates))])
    step = max(1, len(dates) // 10)
    ax.set_xticks(range(0, len(dates), step), [dates[i].strftime("%d.%m") for i in range(0, len(dates), step)])
    _style(ax, title + ", год на день")
    return _png(fig)


async def render(fn, *args) -> discord.File | None:
    """Намалювати графік у потоці; помилка графіка не ламає команду."""
    try:
        data = await asyncio.to_thread(fn, *args)
    except Exception:  # noqa: BLE001
        log.exception("chart failed")
        return None
    return discord.File(io.BytesIO(data), filename="chart.png")


def local_date(ts: float) -> dt.date:
    return dt.datetime.fromtimestamp(ts, TZ).date()


# ─── Підрахунки ─────────────────────────────────────────────────────────────

def session_rows(gid: int, since: int, now: int, uid: int | None = None) -> list:
    sql = ("SELECT id, user_id, channel_id, start, COALESCE(end, ?) AS end, end IS NULL AS live,"
           " muted, deafened, streaming, video, best_talk FROM sessions WHERE guild_id=? AND COALESCE(end, ?) > ? AND start <= ?")
    params = [now, gid, now, since, now]
    if uid is not None:
        sql += " AND user_id=?"
        params.append(uid)
    rows = db.q(sql, params)
    for i, r in enumerate(rows):
        seg = tracker.open.get((gid, r["user_id"])) if r["live"] else None
        if seg and seg.row == r["id"]:  # жива сесія: лічильники — лише з памʼяті (в базі їхній знімок, разом було б двічі)
            rows[i] = {**dict(r), **tracker.live((gid, r["user_id"]), now)}
    return rows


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


def hour_chunks(start: float, end: float):
    """(місцевий час початку шматка, секунд) — інтервал, порізаний по межах годин."""
    t = start
    while t < end:
        d = dt.datetime.fromtimestamp(t, TZ)
        nxt = (d.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)).timestamp()
        if nxt <= t:
            nxt = t + 3600
        step = min(end, nxt) - t
        yield d, step
        t += step


def spread(rows, since: int, now: int) -> tuple[list[float], list[float]]:
    """Розкласти час сесій по годинах доби й днях тижня (місцевий час)."""
    hours, days = [0.0] * 24, [0.0] * 7
    for r in rows:
        for d, step in hour_chunks(max(r["start"], since), min(r["end"], now)):
            hours[d.hour] += step
            days[d.weekday()] += step
    return hours, days


def per_day(rows, since: int = 0, now: int | None = None) -> dict[dt.date, float]:
    """Секунди у войсі по місцевих датах."""
    now = now or now_ts()
    out: dict[dt.date, float] = {}
    for r in rows:
        for d, step in hour_chunks(max(r["start"], since), min(r["end"], now)):
            out[d.date()] = out.get(d.date(), 0) + step
    return out


def streaks(days: set[dt.date], today: dt.date | None = None) -> tuple[int, int]:
    """(поточний стрік, найдовший) — днів поспіль у войсі. Поточний живий, якщо був сьогодні або вчора."""
    if not days:
        return 0, 0
    today = today or dt.datetime.now(TZ).date()
    best = run = 0
    prev = None
    for d in sorted(days):
        run = run + 1 if prev and (d - prev).days == 1 else 1
        best = max(best, run)
        prev = d
    cur = 0
    d = today if today in days else today - dt.timedelta(days=1)
    while d in days:
        cur += 1
        d -= dt.timedelta(days=1)
    return cur, best


def user_streak(gid: int, uid: int) -> tuple[int, int]:
    rows = session_rows(gid, 0, now_ts(), uid)
    return streaks({d for d, s in per_day(rows).items() if s >= 60})


def _covered(iv: list[tuple[int, int]]) -> int:
    """Скільки секунд покривають відрізки разом (перетини — один раз)."""
    total, cs_, ce = 0, 0, None
    for x, y in sorted(iv):
        if ce is None or x > ce:
            if ce is not None:
                total += ce - cs_
            cs_, ce = x, y
        else:
            ce = max(ce, y)
    return total + (ce - cs_ if ce is not None else 0)


def alone_time(gid: int, uid: int, since: int, now: int) -> int:
    """Скільки часу людина сиділа в каналі сама (більше нікого не було)."""
    mine = session_rows(gid, since, now, uid)
    if not mine:
        return 0
    by_ch: dict[int, list] = {}
    for r in session_rows(gid, since, now):
        if r["user_id"] != uid:
            by_ch.setdefault(r["channel_id"], []).append(r)
    alone = 0
    for m in mine:
        s0, e0 = max(m["start"], since), min(m["end"], now)
        iv = [(max(b["start"], s0), min(b["end"], e0)) for b in by_ch.get(m["channel_id"], [])
              if min(b["end"], e0) > max(b["start"], s0)]
        alone += max(0, (e0 - s0) - _covered(iv))
    return alone


LEVEL_ROLES = (5, 10, 20, 30)   # з цих рівнів — постійна роль «⭐ Рівень N+»


def level_of(seconds: float) -> int:
    """Рівень за весь час у войсі: N-й рівень — N² годин (1 — 1 год, 5 — 25 год, 10 — 100 год, 20 — 400 год)."""
    return math.isqrt(int(seconds // 3600))


def voice_total(gid: int, uid: int, now: int) -> int:
    return db.q("SELECT COALESCE(SUM(COALESCE(end, ?) - start), 0) FROM sessions WHERE guild_id=? AND user_id=?",
                (now, gid, uid))[0][0]


def level_info(gid: int, uid: int, now: int) -> tuple[int, int, int]:
    """(рівень, секунд у войсі, скільки секунд до наступного)."""
    total = voice_total(gid, uid, now)
    lvl = level_of(total)
    return lvl, total, max(0, (lvl + 1) ** 2 * 3600 - total)


def summary_embed(guild: discord.Guild, days: int) -> discord.Embed:
    now = now_ts()
    since = since_for(days, now)
    times = per_user_time(guild.id, since, now)
    total = sum(times.values())
    top = sorted(times.items(), key=lambda kv: kv[1], reverse=True)[:5]
    hours, wdays = spread(session_rows(guild.id, since, now), since, now)
    e = discord.Embed(title=f"📊 Підсумок голосових {PERIOD_NAME.get(days, '')}", color=ACCENT)
    used: set = set()
    e.description = (
        f"**{fmt_dur(total)}** у голосових · **{len(times)}** людей · "
        f"**{count_events(guild.id, since, ('join',))}** заходів"
    )
    if total:
        e.description += f"\n> {fun.time_joke(total, 'server', used)}"
    if top:
        medals = ["🥇", "🥈", "🥉", "4.", "5."]
        lead = fun.time_joke(top[0][1], "total", used)
        e.add_field(name="Найбільше сиділи", inline=False,
                    value="\n".join(f"{medals[i]} <@{u}> — {fmt_dur(t)}" for i, (u, t) in enumerate(top))
                    + (f"\n-# {lead}" if lead else ""))
    if total:
        e.add_field(name="Найактивніший день", value=WEEKDAYS[max(range(7), key=wdays.__getitem__)])
        h = max(range(24), key=hours.__getitem__)
        e.add_field(name="Пікова година", value=f"{h:02d}:00–{(h + 1) % 24:02d}:00")
    pairs = overlaps(session_rows(guild.id, since, now), since, now)
    if pairs:
        (a, b), together = max(pairs.items(), key=lambda kv: kv[1])
        if together >= 600:
            e.add_field(name="💞 Пара " + ("тижня" if days == 7 else "періоду"), inline=False, value=(
                f"<@{a}> + <@{b}> — **{fmt_dur(together)}** разом\n-# {PAIR_JOKES[(a + b) % len(PAIR_JOKES)]}"
            ))
    games = per_game_time(guild.id, since, now)
    if games:
        top_g = sorted(games.items(), key=lambda kv: kv[1][1], reverse=True)[:3]
        players = per_user_game_time(guild.id, since, now)
        gamer = max(players.items(), key=lambda kv: kv[1]) if players else None
        e.add_field(name="🎮 Ігри " + ("тижня" if days == 7 else "періоду"), inline=False, value=(
            "\n".join(f"{['🥇', '🥈', '🥉'][i]} **{name}** — {fmt_dur(t)}" for i, (_, (name, t)) in enumerate(top_g))
            + (f"\n🕹️ Найбільше грав(-ла) <@{gamer[0]}> — {fmt_dur(gamer[1])}" if gamer else "")
            + f"\n-# {fun.time_joke(sum(t for _, t in games.values()), 'total', used)}"))
    tankers = wot_ranking(guild.id, since, now)
    if tankers:
        u, st = tankers[0]
        lines = [f"🪖 Найбільше боїв — <@{u}>: {wot_line(st)}"]
        best = tank_of_week(guild.id, since, now)
        if len(best) >= 2:
            lines.insert(0, f"🏆 **Танкіст {'тижня' if days == 7 else 'періоду'} — <@{best[0][0]}>**: {tank_short(best[0][1])}")
        serious = [(u, s) for u, s in tankers if s["battles"]]
        if len(serious) >= 2:   # «найкращий» серед одного — не змагання
            wr = max(serious, key=lambda x: x[1]["wins"] / x[1]["battles"])
            dmg = max(serious, key=lambda x: x[1]["damage"] / x[1]["battles"])
            lines.append(f"🎯 Найкращий вінрейт — <@{wr[0]}>: {wr[1]['wins'] * 100 / wr[1]['battles']:.1f}% ({plural(wr[1]['battles'], 'бій', 'бої', 'боїв')})")
            lines.append(f"💥 Найбільша середня шкода за бій — <@{dmg[0]}>: {dmg[1]['damage'] / dmg[1]['battles']:.0f} ({plural(dmg[1]['battles'], 'бій', 'бої', 'боїв')})")
        battles = sum(s["battles"] for _, s in tankers)
        cj = fun.count_joke(battles, used)
        lines.append(f"-# Разом {plural(battles, 'бій', 'бої', 'боїв')}" + (f" — {cj}" if cj else ""))
        e.add_field(name="🪖 Танки " + ("тижня" if days == 7 else "періоду"), inline=False, value="\n".join(lines))
    pb = pubg_ranking(guild.id, since, now)
    if pb:
        u, st = pb[0]
        lines = [f"🍗 Найбільше матчів — <@{u}>: {pubg_line(st)}"]
        wins = max(pb, key=lambda x: x[1]["wins"])
        if wins[1]["wins"]:
            lines.append(f"🏆 Найбільше перемог — <@{wins[0]}>: {wins[1]['wins']}")
        serious = [x for x in pb if x[1]["rounds"] >= 5]
        if serious:
            kd = max(serious, key=lambda x: pubg_kd(x[1]))
            lines.append(f"🔫 Найкращий K/D — <@{kd[0]}>: {pubg_kd(kd[1]):.2f}")
        e.add_field(name="🍗 PUBG " + ("тижня" if days == 7 else "періоду"), inline=False, value="\n".join(lines))
    cr = cs_ranking(guild.id, since, now)
    if cr:
        lines = []
        steamers = [(u, x["p"]) for u, x in cr if x.get("p", {}).get("matches")]
        if steamers:
            u, st = max(steamers, key=lambda x: x[1]["matches"])
            lines.append(f"💣 Найбільше матчів — <@{u}>: {cs_line(st)}")
            serious = [x for x in steamers if x[1]["matches"] >= 5]
            if serious:
                kd = max(serious, key=lambda x: x[1]["kills"] / max(x[1]["deaths"], 1))
                lines.append(f"🎯 Найкращий K/D — <@{kd[0]}>: {kd[1]['kills'] / max(kd[1]['deaths'], 1):.2f}")
        fc = [(u, x["faceit"]) for u, x in cr if x.get("faceit") and x["faceit"]["d_matches"]]
        if fc:
            u, f = max(fc, key=lambda x: x[1]["d_elo"])
            if f["d_elo"] > 0:
                lines.append(f"📈 Найбільше ELO на FACEIT — <@{u}>: +{f['d_elo']} (тепер {f['elo']})")
        if lines:
            e.add_field(name="💣 CS2 " + ("тижня" if days == 7 else "періоду"), inline=False, value="\n".join(lines))
    mods = {k: count_events(guild.id, since, (k,)) for k in MOD_KINDS}
    if any(mods.values()):
        e.add_field(name="Модерація", inline=False, value=(
            f"👢 викинули: {mods['kick']} · ↪️ перекинули: {mods['move']} · "
            f"🔇 серверний мут: {mods['server_mute']} · 🙉 без звуку: {mods['server_deaf']}"
        ))
    return e


PAIR_JOKES = [
    "Їм варто вже разом орендувати квартиру. Або хоча б один канал.",
    "Нерозлучні, як навушники, що заплутались у кишені.",
    "Решта сервера — просто масовка в їхньому серіалі.",
    "Кажуть, вони навіть мутяться синхронно.",
]


def overlaps(rows, since: int, now: int) -> dict[tuple[int, int], int]:
    """Скільки секунд кожна пара людей просиділа разом в одному каналі."""
    by_ch: dict[int, list] = {}
    for r in rows:
        by_ch.setdefault(r["channel_id"], []).append(r)
    out: dict[tuple[int, int], int] = {}
    for rs in by_ch.values():
        for i, x in enumerate(rs):
            for y in rs[i + 1:]:
                if x["user_id"] == y["user_id"]:
                    continue
                t = min(x["end"], y["end"], now) - max(x["start"], y["start"], since)
                if t > 0:
                    key = (min(x["user_id"], y["user_id"]), max(x["user_id"], y["user_id"]))
                    out[key] = out.get(key, 0) + t
    return out


def game_rows(gid: int, since: int, now: int, uid: int | None = None) -> list[sqlite3.Row]:
    """Ігрові сесії (зі Steam), що перетинаються з [since, now]. channel_id = appid — щоб працював overlaps()."""
    sql = ("SELECT user_id, appid, appid AS channel_id, name, start, COALESCE(end, ?) AS end, end IS NULL AS live"
           " FROM games WHERE guild_id=? AND COALESCE(end, ?) > ? AND start <= ?")
    params: list = [now, gid, now, since, now]
    if uid is not None:
        sql += " AND user_id=?"
        params.append(uid)
    return db.q(sql, params)


def per_game_time(gid: int, since: int, now: int, uid: int | None = None) -> dict[int, tuple[str, int]]:
    """appid → (назва, секунд) за період."""
    out: dict[int, list] = {}
    for r in game_rows(gid, since, now, uid):
        g = out.setdefault(r["appid"], [r["name"], 0])
        g[1] += clip(r, since, now)
    return {k: (v[0], v[1]) for k, v in out.items()}


def per_user_game_time(gid: int, since: int, now: int) -> dict[int, int]:
    out: dict[int, int] = {}
    for r in game_rows(gid, since, now):
        out[r["user_id"]] = out.get(r["user_id"], 0) + clip(r, since, now)
    return out


def coplay(gid: int, since: int, now: int) -> list[tuple[int, int, str, int]]:
    """Хто з ким грав в одну гру одночасно: (a, b, гра, секунд), від найбільшого."""
    rows = game_rows(gid, since, now)
    names = {r["appid"]: r["name"] for r in rows}
    out: dict[tuple[int, int, int], int] = {}
    by_game: dict[int, list] = {}
    for r in rows:
        by_game.setdefault(r["appid"], []).append(r)
    for appid, rs in by_game.items():
        for (a, b), t in overlaps(rs, since, now).items():
            out[(a, b, appid)] = t
    return sorted(((a, b, names[g], t) for (a, b, g), t in out.items()), key=lambda x: -x[3])


WEEKDAYS_FULL = ["понеділок", "вівторок", "середа", "четвер", "п'ятниця", "субота", "неділя"]


def forecast(gid: int, now: int, weeks: int = 8) -> tuple[list[float], list[float], int]:
    """Скільки людей зазвичай у войсі щогодини в цей день тижня — за минулими тижнями.

    → (очікувана к-сть людей по годинах, частка тижнів, коли хтось був, скільки тижнів враховано).
    Людина рахується в годині, якщо просиділа в ній хоча б 10 хв.
    """
    today = local_date(now)
    first = db.q("SELECT MIN(start) m FROM sessions WHERE guild_id=?", (gid,))[0]["m"]
    if first is None:
        return [0.0] * 24, [0.0] * 24, 0
    days = [d for d in (today - dt.timedelta(weeks=k) for k in range(1, weeks + 1)) if d >= local_date(first)]
    if not days:
        return [0.0] * 24, [0.0] * 24, 0
    start = int(dt.datetime.combine(min(days), dt.time(), TZ).timestamp())
    want = set(days)
    secs: dict[tuple[dt.date, int, int], float] = {}
    for r in session_rows(gid, start, now):
        for d, step in hour_chunks(max(r["start"], start), min(r["end"], now)):
            if d.date() in want:
                key = (d.date(), d.hour, r["user_id"])
                secs[key] = secs.get(key, 0) + step
    people: dict[tuple[dt.date, int], int] = {}
    for (day, h, _), s in secs.items():
        if s >= 600:
            people[(day, h)] = people.get((day, h), 0) + 1
    n = len(days)
    expected = [sum(people.get((d, h), 0) for d in days) / n for h in range(24)]
    chance = [sum(1 for d in days if people.get((d, h), 0)) / n for h in range(24)]
    return expected, chance, n


def forecast_headline(expected: list[float], chance: list[float], n: int, now: int) -> str:
    """«Сьогодні (субота) найімовірніше о 21:00 — ~5 людей» — з найближчих годин, а якщо вже пізно, то за весь день."""
    if not n or max(expected) < 0.5:
        return ""
    hour = dt.datetime.fromtimestamp(now, TZ).hour
    ahead = [h for h in range(hour, 24) if expected[h] >= 0.5]
    best = max(ahead or range(24), key=lambda h: (expected[h], chance[h]))
    people = max(1, round(expected[best]))
    when = "Сьогодні" if ahead else "Зазвичай у цей день"
    return (f"{when} ({WEEKDAYS_FULL[local_date(now).weekday()]}) найімовірніше о {best:02d}:00 — "
            f"~{plural(people, 'людина', 'людини', 'людей')} "
            f"(хтось був у {round(chance[best] * n)} з {plural(n, 'тижня', 'тижнів', 'тижнів')})")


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
        text = "🔒 Ця команда лише для адмінів і ролей з доступом. Попроси адміна дати твоїй ролі доступ (`/setup role-add`)."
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
    color = user.color.value if isinstance(user, discord.Member) and user.color.value else ACCENT
    e = discord.Embed(color=color, title=f"🎧 {user.display_name} — {PERIOD_NAME[period]}")
    e.set_thumbnail(url=user.display_avatar.url)
    if not rows:
        e.description = "У голосових ще не з'являвся(-лась)."
        return await inter.response.send_message(embed=e, ephemeral=True)

    total = sum(clip(r, since, now) for r in rows)
    muted = sum(r["muted"] for r in rows)
    stream = sum(r["streaming"] for r in rows)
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

    ranking = sorted(per_user_time(gid, since, now).items(), key=lambda kv: kv[1], reverse=True)
    place = next((i for i, (u, _) in enumerate(ranking, 1) if u == user.id), len(ranking))
    lead = ranking[0][1] if ranking else total
    medal = MEDALS[place - 1] if place <= 3 else "🏅"
    filled = round(total / max(lead, 1) * 12)
    used: set = set()
    e.description = (
        f"{status}\n"
        f"## ⏱️ {fmt_dur(total)}\n"
        f"{medal} **{place} місце** з {len(ranking)} · `{'▰' * filled}{'▱' * (12 - filled)}` "
        f"{round(total * 100 / max(lead, 1))}% від лідера\n"
        f"> {fun.time_joke(total, 'total', used)}\n"
        f"-# у базі з <t:{first}:D>"
    )
    e.add_field(name="⏱️ Загалом", value=fmt_dur(total))
    e.add_field(name="🚪 Заходів", value=str(visits))
    e.add_field(name="⌀ За раз", value=fmt_dur(total / max(visits, 1)))
    e.add_field(name="🏆 Найдовше", value=f"{fmt_dur(longest['end'] - longest['start'])}\n-# <t:{longest['start']}:d>")
    e.add_field(name="🔇 З вимкненим мікро", value=f"{fmt_dur(muted)} ({muted * 100 // max(total, 1)}%)")
    e.add_field(name="📺 Стрімив", value=fmt_dur(stream) if stream else "—")
    video = sum(r["video"] or 0 for r in rows)
    e.add_field(name="🎥 Камера", value=fmt_dur(video) if video else "—")
    alone = alone_time(gid, user.id, since, now)
    e.add_field(name="🧍 Сам у каналі", value=f"{fmt_dur(alone)} ({alone * 100 // max(total, 1)}%)" if alone else "—")
    lvl, _lt, _left = level_info(gid, user.id, now)
    e.add_field(name="⭐ Рівень", value=f"{lvl}\n-# до {lvl + 1}-го: {fmt_dur(_left)}")
    cur, best = user_streak(gid, user.id)
    e.add_field(name="🔥 Стрік", value=f"{plural(cur, 'день', 'дні', 'днів')}\n-# рекорд: {best}")
    _have = earned(gid, user.id)
    _fk = len(fake_achs(gid, user.id))
    e.add_field(name="🏅 Досягнення", value=f"{len(_have)} з {len(ACHIEVEMENTS)}" + (f" (🎭 {_fk} фальшивих)" if _fk else "")
                + f"\n-# {tier_counts(_have)}")
    e.add_field(name="📍 Улюблені канали", inline=False,
                value="\n".join(f"<#{c}> — {fmt_dur(t)}" for c, t in fav))
    facts = [fun.time_joke(longest["end"] - longest["start"], "session", used),
             fun.time_joke(muted, "mute", used) if muted >= 600 else "",
             fun.count_joke(visits, used)]
    facts = [f for f in facts if f]
    if facts:
        e.add_field(name="🎲 У перерахунку", inline=False, value="\n".join(facts))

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
    span_start = max(since, min(r["start"] for r in rows), now - 60 * DAY)
    f = await render(chart_daily, per_day(rows, span_start, now), local_date(span_start), local_date(now),
                     user.display_name)
    if f:
        e.set_image(url="attachment://chart.png")
        return await inter.response.send_message(embed=e, file=f, ephemeral=True, **site(f"/u/{user.id}?p={period}", "📊 Профіль на сайті"))
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/u/{user.id}?p={period}", "📊 Профіль на сайті"))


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
            streak = user_streak(gid, u)[0]
            if streak >= 2:
                mark += f" 🔥{streak}"
            place = MEDALS[i - 1] if i <= 3 else f"`{i:>2}.`"
            lines.append(f"{place} <@{u}>{mark}\n`{bar(t, peak, 14)}` **{fmt_dur(t)}**")
        joke = fun.time_joke(peak, "total")
        e.description = "\n".join(lines) + (f"\n\n> {joke}" if joke else "")
        e.set_footer(text="🟢 — зараз у голосовому · 🔥 — стрік днів поспіль")
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/?p={period}"))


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
    await inter.response.send_message(embed=e, ephemeral=True, **site("/"))


@bot.tree.command(name="forecast", description="Прогноз: о котрій сьогодні найімовірніше будуть люди у войсі")
@app_commands.guild_only()
@access_check()
async def forecast_cmd(inter: discord.Interaction):
    now = now_ts()
    expected, chance, n = forecast(inter.guild_id, now)
    e = discord.Embed(color=ACCENT, title=f"🔮 Прогноз на сьогодні — {WEEKDAYS_FULL[local_date(now).weekday()]}")
    headline = forecast_headline(expected, chance, n, now)
    if not headline:
        e.description = ("Поки замало даних — потрібен хоча б один такий самий день тижня в минулому."
                         if not n else "У цей день тижня у войсі зазвичай порожньо 😴")
        return await inter.response.send_message(embed=e, ephemeral=True)
    hour = dt.datetime.fromtimestamp(now, TZ).hour
    peak = max(expected) or 1
    lines = [f"`{h:02d}:00` {bar(expected[h], peak, 12)} ~{expected[h]:.1f}"
             + (" ← зараз" if h == hour else "")
             for h in range(24) if expected[h] >= 0.3]
    e.description = f"**{headline}**\n\n" + "\n".join(lines)
    e.set_footer(text=f"За {plural(n, 'минулий такий день', 'минулі такі дні', 'минулих таких днів')}: "
                      "скільки людей сиділо хоча б 10 хв у кожній годині")
    await inter.response.send_message(embed=e, ephemeral=True, **site("/", "🔮 Прогноз на сайті"))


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
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/history?user={user.id}" if user else "/history", "📜 Уся історія на сайті"))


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
    h = max(range(24), key=hours.__getitem__)
    e.description = (f"Пікова година — **{h:02d}:00–{(h + 1) % 24:02d}:00**, "
                     f"найактивніший день — **{WEEKDAYS[max(range(7), key=wdays.__getitem__)]}**.\n"
                     f"-# час місцевий ({TZ})")
    f = await render(chart_activity, hours, wdays, f"Активність {PERIOD_NAME[period]}{who}")
    if f:
        e.set_image(url="attachment://chart.png")
        return await inter.response.send_message(embed=e, file=f, ephemeral=True, **site(f"/u/{user.id}?p={period}" if user else f"/?p={period}"))
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/u/{user.id}?p={period}" if user else f"/?p={period}"))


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
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/moderation?p={period}"))


@bot.tree.command(name="summary", description="Підсумок по серверу (як щотижневий)")
@app_commands.describe(period="За який час")
@app_commands.choices(period=PERIODS)
@app_commands.guild_only()
@access_check()
async def summary_cmd(inter: discord.Interaction, period: int = 7):
    e, f = await summary_with_chart(inter.guild, period)
    if f:
        return await inter.response.send_message(embed=e, file=f, ephemeral=True, **site(f"/?p={period}"))
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/?p={period}"))


async def summary_with_chart(guild: discord.Guild, days: int) -> tuple[discord.Embed, discord.File | None]:
    e = summary_embed(guild, days)
    now = now_ts()
    rows = session_rows(guild.id, since_for(days, now), now)
    if not rows:
        return e, None
    start = max(since_for(days, now), min(r["start"] for r in rows), now - 60 * DAY)
    f = await render(chart_daily, per_day(rows, start, now), local_date(start), local_date(now), "Сервер")
    if f:
        e.set_image(url="attachment://chart.png")
    return e, f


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
        f"✅ Журнал пишу в {channel.mention}. Туди ж {SUMMARY_WHEN} — тижневий підсумок "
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


@setup_group.command(name="achievements-channel",
                     description="Окремий канал для досягнень і рекордів. Без каналу — створю #досягнення")
@app_commands.describe(channel="Готовий канал (якщо не вказати — бот створить публічний #досягнення)")
@app_commands.check(_need_manage)
async def setup_achievements(inter: discord.Interaction, channel: discord.TextChannel | None = None):
    g = inter.guild
    if channel is None:
        if not g.me.guild_permissions.manage_channels:
            return await inter.response.send_message(
                "Мені бракує права «Керувати каналами». Створи канал сам і вкажи його в цій команді.", ephemeral=True)
        overwrites = {  # читати можуть усі, писати — лише бот
            g.default_role: discord.PermissionOverwrite(view_channel=True, send_messages=False,
                                                        add_reactions=True, read_message_history=True),
            g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True),
        }
        summary = announce_channel(g)
        channel = await g.create_text_channel(
            "досягнення", overwrites=overwrites, category=getattr(summary, "category", None),
            topic="Досягнення й рекорди сервера (бот-монітор)", reason=f"/setup achievements-channel від {inter.user}",
        )
    db.set_setting(g.id, "ach_channel", channel.id)
    await inter.response.send_message(f"✅ Досягнення й рекорди тепер пишу в {channel.mention}.", ephemeral=True)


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
    e.add_field(name="Досягнення й рекорди",
                value=f"<#{s['ach_channel']}>" if s and s["ach_channel"] else "як підсумок (`/setup achievements-channel`)")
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
    longest: int = 0        # найдовша сесія у вікні
    tracks: int = 0         # скільки треків увімкнув у музичному боті
    silent: float = 0.0     # с у муті, поки в каналі був ще хтось
    tank: int = 0           # бали «Танкіста тижня» (0 — менше 10 боїв або грав сам)
    tank_text: str = ""
    kino: float = 0.0       # с у кінозалі за тиждень
    streak: int = 0         # днів поспіль у войсі зараз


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
        u.longest = max(u.longest, clip(r, since, now))
        per_user.setdefault(r["user_id"], []).append(r)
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

    for uid, n in music_plays_by_user(guild.id, since, now).items():
        w(uid, now).tracks = n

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

    # мовчки серед людей: мут сесії × частка часу, коли в каналі був ще хтось
    for rs in by_ch.values():
        for a in rs:
            if not a["muted"]:
                continue
            s0, e0 = max(a["start"], since), min(a["end"], now)
            iv = sorted((max(b["start"], s0), min(b["end"], e0)) for b in rs
                        if b["user_id"] != a["user_id"] and min(b["end"], e0) > max(b["start"], s0))
            covered, cs, ce = 0, 0, None
            for x, y in iv:
                if ce is None or x > ce:
                    if ce is not None:
                        covered += ce - cs
                    cs, ce = x, y
                else:
                    ce = max(ce, y)
            if ce is not None:
                covered += ce - cs
            out[a["user_id"]].silent += a["muted"] * covered / max(a["end"] - a["start"], 1)
    for uid, x in out.items():
        x.streak = user_streak(guild.id, uid)[0]
    for uid, secs in kino_week(guild.id, since).items():
        w(uid, now).kino = secs
    best = tank_of_week(guild.id, since, now)
    if len(best) >= 2:
        for uid, st, score in best:
            x = w(uid, now)
            x.tank, x.tank_text = score, tank_short(st)
    return out


# ліміти Discord (із запасом): значення поля, опис embed, увесь embed, текст у LayoutView
FIELD_MAX, DESC_MAX, EMBED_MAX, LAYOUT_MAX = 1000, 4000, 5900, 3800


def chunk_lines(items: list[str], limit: int, sep: str = "\n") -> list[str]:
    """Склеїти пункти в шматки не довші за limit. Пункт не ріжеться, якщо сам влазить у ліміт."""
    out: list[str] = []
    cur = ""
    for item in items:
        while len(item) > limit:                       # задовгий сам по собі — ріжемо по рядку
            cut = item.rfind("\n", 1, limit + 1)
            cut = cut if cut > 0 else limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(item[:cut])
            item = item[cut:].lstrip("\n")
        if not item:
            continue
        if cur and len(cur) + len(sep) + len(item) > limit:
            out.append(cur)
            cur = item
        else:
            cur = cur + sep + item if cur else item
    if cur:
        out.append(cur)
    return out


def pack_fields(embeds: list[discord.Embed], fields: list[tuple[str, str]]) -> list[discord.Embed]:
    """Дописати поля в останній embed; не влазить — починається новий (кожен піде окремим повідомленням)."""
    for name, value in fields:
        e = embeds[-1]
        spare = len(e.footer.text or "") if e.footer else 0
        if len(e) + spare + len(name) + len(value) > EMBED_MAX or len(e.fields) >= 25:
            e = discord.Embed(color=e.color)
            embeds.append(e)
        e.add_field(name=name, value=value, inline=False)
    return embeds


async def send_embeds(inter: discord.Interaction, embeds: list[discord.Embed], **last) -> None:
    """Кожен embed — окреме повідомлення (6000 — ліміт на все повідомлення); last (кнопки) — під останнім."""
    none = discord.AllowedMentions.none()
    for i, e in enumerate(embeds):
        send = inter.followup.send if i else inter.response.send_message
        await send(embed=e, allowed_mentions=none, **(last if i == len(embeds) - 1 else {}))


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
    RoleDef("grass", "🧟 Траву бачив на фото", 0x2ECC71, "найбільше часу онлайн у Discord (від 1 год, лише серед тих, хто хоч раз був у войсі)",
            "Остання зустріч з сонцем — березень. Сонце досі питає, де він.",
            lambda w: w.online, 3600, lambda v, w: f"{fmt_dur(v)} онлайн", eligible=lambda w: w.total > 0),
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
    RoleDef("cuck", "🫣 Куколд", 0x6C5CE7,
            "найбільше часу з вимкненим мікро, поки в каналі сидять інші (від 1 год)",
            "Сидить у куточку з вимкненим мікро й мовчки дивиться, як спілкуються інші.",
            lambda w: w.silent, 3600, lambda v, w: f"{fmt_dur(v)} мовчки серед людей"),
    RoleDef("monitor", "📺 Общий монітор", 0x3498DB, "найбільше часу стріму (від 30 хв)",
            "Стрімить більше, ніж Netflix. Глядачі не заплатили, але дивляться.",
            lambda w: w.stream, 1800, lambda v, w: f"{fmt_dur(v)} стріму"),
    RoleDef("tanker", "🪖 Танкіст тижня", 0x556B2F,
            "найкращий у танках за тиждень: вінрейт + шкода + фраги (від 10 боїв, якщо грали хоча б двоє)",
            "Бачить кущ — бачить позицію. Бачить ворога — бачить фраг.",
            lambda w: w.tank, 1, lambda v, w: w.tank_text),
    RoleDef("kinoman", "🍿 Кіноман", 0xB71C1C, "найбільше годин у кінозалі за тиждень (від 1 год)",
            "Попкорн закінчився ще в середу. Серіал — ні.",
            lambda w: w.kino, 3600, lambda v, w: f"{fmt_dur(int(v))} у кінозалі"),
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
    RoleDef("dj", "🎧 Діджей з району", 0x9B59B6, "найбільше треків у музичному боті (від 10)",
            "Його плейлист знає весь район. Навіть ті, хто не хотів.",
            lambda w: w.tracks, 10, lambda v, w: plural(v, "трек", "треки", "треків")),
    RoleDef("loyal", "🔥 Найвірніший", 0xE74C3C, "найдовша серія днів у войсі поспіль, що триває зараз (від 3)",
            "Войс без нього не відкривається. Здається, він тут прописаний.",
            lambda w: w.streak, 3, lambda v, w: plural(int(v), "день", "дні", "днів") + " поспіль"),
]


MEDALS = ["🥇", "🥈", "🥉"]
_ROLE = {d.key: d for d in ROLE_DEFS}

# (назва, тип приколу, значення, як показати, додаткова умова)
LB_ITEMS = [
    ("⏱️ Час у войсі", "total", lambda w: w.total, lambda v, w: fmt_dur(v), None),
    ("🟢 Онлайн у Discord", "online", lambda w: w.online, lambda v, w: fmt_dur(v), lambda w: w.total > 0),
    ("🏃 Найдовша сесія", "session", lambda w: w.longest, lambda v, w: fmt_dur(v), None),
    ("🚽 Найдовше без перерви й без муту", "talk", lambda w: w.best_talk, lambda v, w: fmt_dur(v), None),
    ("🌙 Уночі (00–05)", "night", lambda w: w.night, lambda v, w: fmt_dur(v), None),
    ("🌅 Зранку (05–09)", "morning", lambda w: w.morning, lambda v, w: fmt_dur(v), None),
    ("🫣 Мовчки серед людей", "silent", lambda w: w.silent, lambda v, w: fmt_dur(v), None),
    ("🥔 Частка часу в муті", "pct", _ROLE["potato"].value, lambda v, w: f"{round(v * 100)}%",
     lambda w: w.total >= 3600),
    ("🎛️ Вимкнень мікрофона", "count", lambda w: w.mutes, lambda v, w: str(v), None),
    ("📺 Стрімив(-ла)", "stream", lambda w: w.stream, lambda v, w: fmt_dur(v), None),
    ("🚪 Заходів у войс", "count", lambda w: w.visits, lambda v, w: str(v), None),
    ("🐿️ Переходів між каналами", "count", lambda w: w.switches, lambda v, w: str(v), None),
    ("🍯 Різних людей поруч", "count", lambda w: len(w.friends), lambda v, w: str(v), None),
    ("🎧 Треків у музичному боті", "count", lambda w: w.tracks, lambda v, w: str(v), None),
    ("🥊 Під роздачею модерації", "count", lambda w: w.got_mod, lambda v, w: str(v), None),
    ("🩴 Дій модерації", "count", lambda w: w.did_mod, lambda v, w: str(v), None),
]


def joke_for(kind: str, v: float, used: set) -> str:
    if kind == "count":
        return fun.count_joke(int(v), used)
    if kind == "pct":
        return fun.pct_joke(v * 100, used)
    return fun.time_joke(v, kind, used)


def leaderboard_embeds(guild: discord.Guild, days: int = 7) -> list[discord.Embed]:
    """Топ-3 по кожному показнику з приколом для лідера; кілька embed, якщо не влазить в один."""
    data = week_data(guild, now_ts(), days or 3650)
    used: set = set()
    fields = []
    for title, kind, value, show, elig in LB_ITEMS:
        ranked = sorted(((value(w), -w.first, uid, w) for uid, w in data.items() if not elig or elig(w)),
                        key=lambda x: (x[0], x[1]), reverse=True)
        ranked = [x for x in ranked if x[0] > 0][:3]
        if not ranked:
            continue
        lines = [f"{MEDALS[i]} <@{uid}> — **{show(v, w)}**" for i, (v, _, uid, w) in enumerate(ranked)]
        joke = joke_for(kind, ranked[0][0], used)
        if joke:
            lines.append(f"-# {joke}")
        fields.append((title, "\n".join(lines)[:1024]))
    if not fields:
        return []
    embeds = [discord.Embed(color=0xF1C40F, title=f"🏁 Лідерборд {PERIOD_NAME.get(days, '')}",
                            description="Топ-3 по кожному показнику. Перші місця отримують ролі тижня.")]
    for name, value in fields:
        e = embeds[-1]
        if len(e) + len(name) + len(value) > 5500 or len(e.fields) >= 25:
            e = discord.Embed(color=0xF1C40F)
            embeds.append(e)
        e.add_field(name=name, value=value, inline=False)
    return embeds


async def send_leaderboard(channel, guild: discord.Guild, days: int = 7) -> None:
    embeds = leaderboard_embeds(guild, days)
    for i, e in enumerate(embeds):
        extra = site(f"/leaderboard?p={days}", "🏆 Лідерборд на сайті") if i == len(embeds) - 1 else {}
        await channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none(), **extra)


@bot.tree.command(name="leaderboard", description="Лідерборд по кожному показнику — з приколами")
@app_commands.describe(period="За який час (за замовчуванням — тиждень)")
@app_commands.choices(period=PERIODS)
@app_commands.guild_only()
async def leaderboard_cmd(inter: discord.Interaction, period: int = 7):
    embeds = leaderboard_embeds(inter.guild, period)
    if not embeds:
        return await inter.response.send_message("Поки нема кого рахувати 😴", ephemeral=True)
    none = discord.AllowedMentions.none()
    link = site(f"/leaderboard?p={period}", "🏆 Лідерборд на сайті")
    await inter.response.send_message(embed=embeds[0], allowed_mentions=none, **(link if len(embeds) == 1 else {}))
    for i, e in enumerate(embeds[1:], 2):
        await inter.followup.send(embed=e, allowed_mentions=none, **(link if i == len(embeds) else {}))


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
    for r in db.q("SELECT DISTINCT user_id FROM sessions WHERE guild_id=?", (guild.id,)):
        if r["user_id"] not in opted:
            check_level(guild, r["user_id"])
            await sync_level_role(guild, r["user_id"])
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
    e.set_footer(text=f"Рахується за останні {ROLE_WINDOW} днів · ротація {SUMMARY_EVERY} · /roles list")
    return e


def announce_channel(guild: discord.Guild):
    s = db.settings(guild.id)
    if not s:
        return None
    return bot.get_channel(s["summary_channel"] or s["log_channel"] or 0)


def ach_channel(guild: discord.Guild):
    """Куди писати досягнення й рекорди: свій канал, якщо задано, інакше — канал підсумку."""
    s = db.settings(guild.id)
    if s and s["ach_channel"]:
        ch = bot.get_channel(s["ach_channel"])
        if ch:
            return ch
    return announce_channel(guild)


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


def roles_list_embeds(guild: discord.Guild) -> list[discord.Embed]:
    s = db.settings(guild.id)
    e = discord.Embed(color=ACCENT, title="🎭 Ролі тижня")
    if not s or not s["roles_enabled"]:
        e.description = "Ролі вимкнені. Адмін може увімкнути: `/roles enable`."
    lines = []
    for d in ROLE_DEFS:
        role = role_for(guild, d.key)
        holder = role.members[0].mention if role and role.members else "—"
        lines.append(f"**{d.name}** → {holder}\n-# {d.rule}")
    fields = [("\u200b" if i else "Ролі", v) for i, v in enumerate(chunk_lines(lines, FIELD_MAX))]
    embeds = pack_fields([e], fields)
    embeds[-1].set_footer(text=f"Рахується за останні {ROLE_WINDOW} днів · ротація {SUMMARY_WHEN} · "
                               "не хочеш ролей — /roles optout")
    return embeds


@roles_group.command(name="list", description="Хто зараз носить яку роль і за що її дають")
async def roles_list(inter: discord.Interaction):
    await send_embeds(inter, roles_list_embeds(inter.guild))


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
            f"Далі вони перерозподіляються {SUMMARY_WHEN}.")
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
                continue          # роль лишилась на сервері — запис теж, щоб потім не завести її двійника
        # забуваємо лише ролі тижня: ролі досягнень, рівнів та іменинника лишаються й надалі наші
        db.x("DELETE FROM auto_roles WHERE guild_id=? AND key=?", (inter.guild_id, d.key))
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


# ─── Досягнення й рекорди ───────────────────────────────────────────────────

HOUR = 3600
DAY = 86400


@dataclass
class Ach:
    key: str
    name: str
    desc: str
    test: object            # профіль → bool
    secret: bool = False    # умову не видно, поки не отримаєш
    tier: str = "bronze"    # bronze / silver / gold / platinum
    steam: bool = False     # за ігри в Steam — у платину не входить (не в усіх є Steam)
    kino: bool = False      # за кінозал — у платину не входить (не всі в кіноклубі)


# рівень → (медаль, назва, колір). Платина — за всі інші досягнення.
TIERS = {
    "platinum": ("💎", "Платина", 0x8FD3F4),
    "gold": ("🥇", "Золото", 0xF1C40F),
    "silver": ("🥈", "Срібло", 0xBDC3C7),
    "bronze": ("🥉", "Бронза", 0xCD7F32),
    "shame": ("🤡", "Ганьба", 0x9B59B6),     # дурні ачівки — у платину не входять
}
TIER_ORDER = list(TIERS)  # від найціннішого


ACHIEVEMENTS = [
    Ach("first", "🐣 Перший раз", "вперше зайти у войс", lambda p: p["sessions"] > 0),
    Ach("h10", "⏳ Десятка", "10 годин у войсі загалом", lambda p: p["total"] >= 10 * HOUR),
    Ach("h100", "💯 Сотка", "100 годин у войсі загалом", lambda p: p["total"] >= 100 * HOUR),
    Ach("h1000", "🗿 Тисячник", "1000 годин у войсі загалом", lambda p: p["total"] >= 1000 * HOUR),
    Ach("marathon", "🏃 Марафон", "10 годин підряд, не виходячи з каналу", lambda p: p["longest"] >= 10 * HOUR),
    Ach("silence", "🤐 Обітниця мовчання", "5 годин підряд у муті", lambda p: p["mute_stretch"] >= 5 * HOUR),
    Ach("night10", "🦉 Нічний житель", "провести у войсі хоча б хвилину між 00:00 і 05:00 у кожну з 10 різних ночей",
        lambda p: p["nights"] >= 10),
    Ach("streak7", "🔥 Тиждень у вогні", "проводити у войсі хоча б хвилину щодня 7 днів поспіль", lambda p: p["streak_best"] >= 7),
    Ach("streak30", "🌋 Місяць у вогні", "проводити у войсі хоча б хвилину щодня 30 днів поспіль", lambda p: p["streak_best"] >= 30),
    Ach("tourist", "🧭 Турист", "посидіти в 10 різних голосових каналах", lambda p: p["channels"] >= 10),
    Ach("soul", "🤝 Душа сервера", "посидіти хоча б 5 хв у каналі, де одночасно 6+ людей (ти і ще 5)", lambda p: p["crowd"] >= 300),
    Ach("tv", "📺 Свій телеканал", "10 годин стріму загалом", lambda p: p["stream"] >= 10 * HOUR),
    Ach("clicker", "🎛️ Клацач", "вимкнути мікрофон 100 разів", lambda p: p["mutes"] >= 100),
    Ach("kicked", "👢 Літаюча тапка", "тебе 10 разів викинули з войсу", lambda p: p["kicked"] >= 10),
    Ach("sheriff", "🩴 Шериф", "25 дій модерації: викинути, перекинути, заглушити", lambda p: p["did_mod"] >= 25),
    Ach("oldtimer", "🎂 Старожил", "від першого заходу у войс минуло щонайменше 30 днів",
        lambda p: p["first"] is not None and p["now"] - p["first"] >= 30 * DAY),
    Ach("party", "🎉 Вечірка", "бути в каналі, де одночасно 8+ людей", lambda p: p.get("party", False)),
    Ach("t444", "👻 4:44", "зайти у войс рівно о 4:44", lambda p: p.get("at444", False), secret=True),
    Ach("dawn", "🌅 Ранок, кава, войс", "зайти у войс між 5:00 і 6:00 ранку", lambda p: p.get("dawn", False), secret=True),
    Ach("boomerang", "🪃 Бумеранг", "повернутися у войс протягом 30 секунд після виходу",
        lambda p: p.get("boomerang", False), secret=True),
    Ach("perf1", "🤓 Задрот", "здобути всі досягнення в одній грі Steam (від 5 досягнень у грі, без ігор-ферм)",
        lambda p: p.get("perfect", 0) >= 1, steam=True),
    Ach("perf2", "🧠 Мегазадрот", "здобути всі досягнення у двох іграх Steam", lambda p: p.get("perfect", 0) >= 2,
        steam=True, tier="silver"),
    Ach("perf5", "👑 Ультрабос", "здобути всі досягнення в пʼяти іграх Steam", lambda p: p.get("perfect", 0) >= 5,
        steam=True, tier="gold"),
]
for _key, _tier in {
    "h100": "silver", "silence": "silver", "night10": "silver", "streak7": "silver", "tv": "silver",
    "kicked": "silver", "sheriff": "silver", "party": "silver", "dawn": "silver",
    "h1000": "gold", "streak30": "gold", "marathon": "gold", "t444": "gold",
}.items():
    next(a for a in ACHIEVEMENTS if a.key == _key).tier = _tier
# 🤡 Ганьба: дурні досягнення. У платину не входять.
_SHAME = [
    Ach("furniture", "🪑 Меблі", "3 години у войсі з вимкненим мікрофоном від входу до виходу",
        lambda p: p["furniture"]),
    Ach("owl5", "🦉 Сова-алкоголік", "сидіти у войсі о 5 ранку в будній день", lambda p: p["owl5"]),
    Ach("doors", "🚪 Двері", "зайти у войс 10 разів за годину", lambda p: p["doors"], secret=True),
    Ach("666", "😈 666", "пройти «10й» до кінця: зайти туди 6 разів за годину, хоч тебе й попереджали",
        lambda p: p.get("trap666", False), secret=True, tier="shame"),
    Ach("cursed", "💀 Проклятий", "отримати Чорну мітку й пережити засідку в «10й»",
        lambda p: p.get("cursed", False), secret=True, tier="shame"),
    Ach("anton", "🧻 Гандон", "перейменувати «10й» сім разів за добу, хоч він просив цього не робити",
        lambda p: p.get("anton", False), secret=True, tier="shame"),
    Ach("ghost", "👻 Привид", "годину сидіти в каналі самому — і ніхто не прийшов", lambda p: p["ghost"]),
    Ach("alone2h", "🧍 Одинокий підар", "понад 2 години сидіти в каналі самому", lambda p: p["alone2h"],
        secret=True),
    Ach("deafcat", "🎧 Глухий кіт", "набрати 2 години з вимкненим звуком за один захід у войс", lambda p: p["deafcat"],
        secret=True),
    Ach("sleepless", "🧟 Не спить", "12+ годин у войсі за одну добу", lambda p: p["sleepless"]),
    Ach("dumped", "💔 Кинули", "усі розбіглись із каналу, а ти лишився сам", lambda p: p.get("dumped", False),
        secret=True),
    Ach("forgot", "🗑️ Купив і забув", "10 ігор у Steam, які жодного разу не запускав", lambda p: p["forgot"] >= 10),
    Ach("onegame", "🔁 Одна гра на все життя", "90% ігрового часу за місяць — в одній грі (від 10 год)",
        lambda p: p["onegame"]),
    Ach("openclose", "🧪 Відкрив і закрив", "запустити гру менш ніж на 2 хвилини", lambda p: p["openclose"]),
    Ach("schizo", "🎮 Шизофренік", "запустити 5 різних ігор за 6 годин", lambda p: p["schizo"], secret=True),
]
for _a in _SHAME:
    _a.tier = "shame"
ACHIEVEMENTS += _SHAME
# 🍿 Кінозал: рахується з переглядів на сайті й у програмі. У платину не входить.
_KINO = [
    Ach("kino1", "🍿 Перший сеанс", "додивитися перший фільм або серію в кінозалі", lambda p: p["k_done"] >= 1),
    Ach("kino10h", "🎟️ Абонемент", "10 годин у кінозалі", lambda p: p["k_secs"] >= 10 * HOUR),
    Ach("kino50h", "📼 Відеотека", "50 годин у кінозалі", lambda p: p["k_secs"] >= 50 * HOUR, tier="silver"),
    Ach("kino200h", "🏛️ Почесний глядач", "200 годин у кінозалі", lambda p: p["k_secs"] >= 200 * HOUR, tier="gold"),
    Ach("binge5", "📺 Ще одну серію", "додивитися 5 серій чи фільмів за 24 години", lambda p: p["k_binge"] >= 5, tier="silver"),
    Ach("binge10", "🛋️ Серіальний запій", "додивитися 10 серій чи фільмів за 24 години", lambda p: p["k_binge"] >= 10, tier="gold"),
    Ach("together", "👥 Спільний перегляд", "додивитися ту саму серію чи фільм, що й інший глядач, із різницею менш як 3 години",
        lambda p: p["k_together"] >= 1),
    Ach("together10", "🛋️ Кінотеатр на дивані", "10 спільних переглядів із різницею менш ніж 3 години між завершеннями",
        lambda p: p["k_together"] >= 10, tier="silver"),
    Ach("omnivore", "🗂️ Всеїдний", "додивитися 5 різних фільмів чи серіалів. Для серіалу достатньо однієї серії", lambda p: p["k_titles"] >= 5,
        tier="silver"),
    Ach("nightshow", "🌙 Нічний сеанс", "додивитися серію чи фільм від 2:00 до 5:00 ранку", lambda p: p["k_night"],
        secret=True, tier="silver"),
    Ach("redjohn", "🔴 Red John", "додивитися 8-му серію 6-го сезону «Менталіста»", lambda p: p["k_redjohn"],
        secret=True, tier="gold"),
    Ach("asleep", "😴 Заснув на фільмі", "залишити 3 фільми чи серії після перегляду 10–60% і не повертатися до них понад 3 дні",
        lambda p: p["k_abandon"] >= 3, tier="shame"),
]
for _a in _KINO:
    _a.kino = True
ACHIEVEMENTS += _KINO
PLATINUM = Ach("plat", "💎 Легенда сервера", "зібрати всі досягнення, крім категорій Steam, «Кінозал» і «Ганьба»",
               lambda p: False, tier="platinum")
ACHIEVEMENTS.append(PLATINUM)
ACH_BY_KEY = {a.key: a for a in ACHIEVEMENTS}


def ach_label(a: Ach) -> str:
    return f"{TIERS[a.tier][0]} {a.name}" if a.tier != "platinum" else a.name


def tier_counts(have) -> str:
    """«🥉 5 · 🥈 2 · 🥇 0 · 💎 0» — скільки якого рівня."""
    n = {t: 0 for t in TIERS}
    for k in have:
        if k in ACH_BY_KEY:
            n[ACH_BY_KEY[k].tier] += 1
    return " · ".join(f"{TIERS[t][0]} {n[t]}" for t in reversed(TIER_ORDER))


SOUL_CROWD = 6   # «Душа сервера»: стільки людей одночасно в каналі (разом з тобою)


def crowd_best(gid: int, uid: int, now: int, need: int) -> int:
    """Найдовший відрізок (с), коли людина була в каналі, де одночасно щонайменше need людей."""
    best = 0
    mine = db.q("SELECT channel_id, start, COALESCE(end, ?) e FROM sessions WHERE guild_id=? AND user_id=?",
                (now, gid, uid))
    for m in mine:
        if m["e"] - m["start"] < 300:
            continue
        others = db.q("SELECT MAX(start, ?) s, MIN(COALESCE(end, ?), ?) e FROM sessions"
                      " WHERE guild_id=? AND channel_id=? AND user_id!=? AND start < ? AND COALESCE(end, ?) > ?",
                      (m["start"], now, m["e"], gid, m["channel_id"], uid, m["e"], now, m["start"]))
        if len(others) < need - 1:
            continue
        points = sorted([(o["s"], 1) for o in others] + [(o["e"], -1) for o in others], key=lambda x: (x[0], x[1]))
        n, since = 0, None
        for t, d in points:
            n += d
            if n >= need - 1 and since is None:
                since = t
            elif n < need - 1 and since is not None:
                best = max(best, t - since)
                since = None
        if since is not None:
            best = max(best, m["e"] - since)
    return best


KINO_DONE = 0.93           # частка тривалості, після якої серія вважається досмотреною
RE_MENTALIST = re.compile(r"менталіст|mentalist", re.I)


def kino_profile(gid: int, uid: int, now: int) -> dict:
    """Перегляди в кінозалі для досягнень: години, досмотрене, запої, разом, нічні, Red John."""
    out = {"k_secs": 0.0, "k_done": 0, "k_titles": 0, "k_binge": 0, "k_together": 0, "k_night": False,
           "k_redjohn": False, "k_abandon": 0}
    try:
        rows = db.q("SELECT w.item_id, w.n, w.pos, w.dur, w.ts, k.title, k.meta FROM kino_watch w "
                    "JOIN kino_items k ON k.id=w.item_id WHERE k.guild_id=? AND w.uid=?", (gid, uid))
    except sqlite3.Error:
        return out
    done = []
    for r in rows:
        pos, dur = r["pos"] or 0, r["dur"] or 0
        out["k_secs"] += max(0.0, min(pos, dur))
        if dur and pos >= dur * KINO_DONE:
            done.append(r)
        elif dur and 0.1 <= pos / dur <= 0.6 and now - r["ts"] > 3 * DAY:
            out["k_abandon"] += 1
    out["k_done"] = len(done)
    out["k_titles"] = len({(r["title"] or "").strip().casefold() for r in done})
    ts = sorted(r["ts"] for r in done)
    j = 0
    for k, t in enumerate(ts):                     # найбільше досмотреного в будь-які 24 години
        while t - ts[j] > DAY:
            j += 1
        out["k_binge"] = max(out["k_binge"], k - j + 1)
    for r in done:
        if 2 <= dt.datetime.fromtimestamp(r["ts"], TZ).hour < 5:
            out["k_night"] = True
        if not out["k_redjohn"] and RE_MENTALIST.search(r["title"] or ""):
            try:
                files = json.loads(r["meta"] or "{}").get("files", [])
            except ValueError:
                files = []
            f = next((f for f in files if f.get("n") == r["n"]), None)
            if f and kino.episode_of(f.get("src", "")) == (6, 8):
                out["k_redjohn"] = True
        others = db.q("SELECT 1 FROM kino_watch WHERE item_id=? AND n=? AND uid!=? AND dur>0 AND pos>=dur*? "
                      "AND ABS(ts-?)<3*3600 LIMIT 1", (r["item_id"], r["n"], uid, KINO_DONE, r["ts"]))
        out["k_together"] += bool(others)
    return out


def kino_week(gid: int, since: int) -> dict[int, float]:
    """Скільки секунд кожен переглянув у кінозалі за вікно (за серіями, які дивився в цей час)."""
    try:
        rows = db.q("SELECT w.uid, SUM(MIN(MAX(w.pos, 0), w.dur)) s FROM kino_watch w JOIN kino_items k ON k.id=w.item_id "
                    "WHERE k.guild_id=? AND w.ts>=? AND w.dur>0 GROUP BY w.uid", (gid, since))
    except sqlite3.Error:
        return {}
    return {r["uid"]: r["s"] or 0 for r in rows}


def user_profile(gid: int, uid: int, now: int) -> dict:
    """Усе, що потрібно для перевірки досягнень, за весь час."""
    rows = session_rows(gid, 0, now, uid)
    seg = tracker.open.get((gid, uid))
    live = tracker.live((gid, uid), now)
    nights: dict[dt.date, float] = {}
    for r in rows:
        for d, step in hour_chunks(r["start"], r["end"]):
            if d.hour < 5:
                nights[d.date()] = nights.get(d.date(), 0) + step
    daily = per_day(rows, 0, now)
    days = {d for d, s in daily.items() if s >= 60}
    _, best = streaks(days)

    def cnt(sql: str, *params) -> int:
        return db.q(sql, (gid, uid, *params))[0][0]

    mod = ",".join("?" * len(MOD_KINDS))
    p = {
        "now": now,
        "sessions": len(rows),
        "total": sum(r["end"] - r["start"] for r in rows),
        "longest": max((r["end"] - r["start"] for r in rows), default=0),
        "channels": len({r["channel_id"] for r in rows}),
        "stream": sum(r["streaming"] for r in rows),
        "first": min((r["start"] for r in rows), default=None),
        "nights": sum(1 for s in nights.values() if s >= 60),
        "streak_best": best,
        "mute_stretch": now - seg.mute_since if seg and seg.mute_since is not None else 0,
        "mutes": cnt("SELECT COUNT(*) FROM events WHERE guild_id=? AND user_id=? AND kind='self_mute'"),
        "kicked": cnt("SELECT COUNT(*) FROM events WHERE guild_id=? AND user_id=? AND kind='kick'"),
        "did_mod": cnt(f"SELECT COUNT(*) FROM events WHERE guild_id=? AND actor_id=? AND kind IN ({mod})", *MOD_KINDS),
        "crowd": crowd_best(gid, uid, now, SOUL_CROWD),
        "perfect": len(perfect_games(gid, uid)),
        **shame_profile(gid, uid, now, rows, daily, seg, live),
    }
    p.update(kino_profile(gid, uid, now))
    return p


def shame_profile(gid: int, uid: int, now: int, rows, daily: dict, seg, live: dict) -> dict:
    """Дані для 🤡-досягнень."""
    # 🪑 сесія 3+ год, увесь час у муті (рядок живої сесії в базі ще без підсумків — беремо з трекера)
    furniture = deafcat = False
    for r in rows:
        dur = r["end"] - r["start"]
        muted, deaf = (live["muted"], live["deafened"]) if r["live"] else (r["muted"] or 0, r["deafened"] or 0)
        furniture |= dur >= 3 * HOUR and muted >= dur - 60
        deafcat |= deaf >= 2 * HOUR
    # 🦉 сесія, що проходить через 5:00 буднього дня
    owl5 = False
    for r in rows:
        d = dt.datetime.fromtimestamp(r["start"], TZ).date()
        while not owl5 and dt.datetime.combine(d, dt.time(5), TZ).timestamp() < r["end"]:
            t5 = dt.datetime.combine(d, dt.time(5), TZ).timestamp()
            owl5 = r["start"] < t5 and d.weekday() < 5
            d += dt.timedelta(days=1)
        if owl5:
            break
    # 🚪 10 заходів за годину
    joins = [r[0] for r in db.q("SELECT ts FROM events WHERE guild_id=? AND user_id=? AND kind='join' ORDER BY ts",
                                (gid, uid))]
    doors = any(joins[i + 9] - joins[i] <= HOUR for i in range(len(joins) - 9))
    # 👻 зараз сам у каналі вже годину
    ghost = alone2h = False
    if seg and not any(s.channel_id == seg.channel_id for (g, u), s in tracker.open.items() if g == gid and u != uid):
        last = db.q("SELECT MAX(end) FROM sessions WHERE guild_id=? AND channel_id=? AND user_id!=? AND end>?",
                    (gid, seg.channel_id, uid, seg.start))[0][0]
        alone = now - max(seg.start, last or 0)
        ghost = alone >= HOUR
        alone2h = alone > 2 * HOUR          # 🧍 те саме, але понад 2 години
    # ігри
    games = db.q("SELECT appid, start, COALESCE(end, ?) e, end IS NULL live FROM games WHERE guild_id=? AND user_id=?"
                 " ORDER BY start", (now, gid, uid))
    openclose = any(not g["live"] and 0 < g["e"] - g["start"] < 120 for g in games)
    schizo = False
    for i, g in enumerate(games):
        seen = set()
        for x in games[i:]:
            if x["start"] - g["start"] > 6 * HOUR:
                break
            seen.add(x["appid"])
        if len(seen) >= 5:
            schizo = True
            break
    month: dict[int, int] = {}
    for g in games:
        t = min(g["e"], now) - max(g["start"], now - 30 * DAY)
        if t > 0:
            month[g["appid"]] = month.get(g["appid"], 0) + t
    tot = sum(month.values())
    forgot = db.q("SELECT COUNT(DISTINCT appid) FROM steam_library WHERE guild_id=? AND user_id=? AND forever=0",
                  (gid, uid))[0][0]
    return {
        "furniture": furniture, "deafcat": deafcat, "owl5": owl5, "doors": doors, "ghost": ghost, "alone2h": alone2h,
        "sleepless": max(daily.values(), default=0) >= 12 * HOUR,
        "openclose": openclose, "schizo": schizo, "forgot": forgot,
        "onegame": tot >= 10 * HOUR and max(month.values()) >= 0.9 * tot,
    }


FARM_MAX = 300    # у грі більше досягнень — це ферма ачівок
FARM_AVG = 50     # або в середньому кожне має половина гравців — теж ферма


def is_farm(appid: int) -> bool:
    r = db.q("SELECT total, avg FROM steam_app WHERE appid=?", (appid,))
    return bool(r and ((r[0]["total"] or 0) > FARM_MAX or (r[0]["avg"] or 0) >= FARM_AVG))


def perfect_games(gid: int, uid: int) -> list[sqlite3.Row]:
    """Ігри, пройдені на 100% досягнень (від 5 штук, без ферм), з усіх Steam-акаунтів людини."""
    return db.q("SELECT a.appid, MAX(a.name) name, MAX(a.total) total FROM steam_ach a"
                " JOIN steam_links l ON l.steam_id=a.steam_id AND l.guild_id=? AND l.user_id=?"
                " LEFT JOIN steam_app p ON p.appid=a.appid"
                " WHERE a.total>=5 AND a.done=a.total AND a.total<=? AND COALESCE(p.avg, 0)<?"
                " GROUP BY a.appid ORDER BY name", (gid, uid, FARM_MAX, FARM_AVG))


def earned(gid: int, uid: int, real: bool = False) -> dict[str, int]:
    """Досягнення людини: ключ → коли. real=True — без фальшивих (🎭 виданих для приколу)."""
    return {r["key"]: r["ts"] for r in db.q("SELECT key, ts FROM achievements WHERE guild_id=? AND user_id=?"
                                            + (" AND fake=0" if real else ""), (gid, uid))}


def fake_achs(gid: int, uid: int) -> set[str]:
    """🎭 Фальшиві досягнення — видані адміном для приколу. Справжнє, коли заробиш, замінює фальшиве."""
    return {r["key"] for r in db.q("SELECT key FROM achievements WHERE guild_id=? AND user_id=? AND fake=1", (gid, uid))}


FAKE_MARK = "🎭 фальшива"


def check_achievements(guild: discord.Guild, uid: int, **flags) -> list[Ach]:
    have = earned(guild.id, uid, real=True)       # фальшиві не заважають заробити справжні
    todo = [a for a in ACHIEVEMENTS if a.key not in have]
    if not todo:
        return []
    now = now_ts()
    p = user_profile(guild.id, uid, now)
    p.update(flags)
    new = [a for a in todo if a is not PLATINUM and a.test(p)]
    others = {a.key for a in ACHIEVEMENTS if a is not PLATINUM and not a.steam and not a.kino and a.tier != "shame"}
    if PLATINUM.key not in have and others <= set(have) | {a.key for a in new}:
        new.append(PLATINUM)
    for a in new:
        db.x("INSERT INTO achievements(guild_id, user_id, key, ts, fake) VALUES(?, ?, ?, ?, 0)"
             " ON CONFLICT(guild_id, user_id, key) DO UPDATE SET ts=excluded.ts, fake=0 WHERE fake=1",
             (guild.id, uid, a.key, now))
        if a is PLATINUM:
            text = (f"💎 <@{uid}> збирає **всі {len(others)} досягнень** і отримує **ПЛАТИНУ**!\n"
                    f"-# 💎 Легенда сервера. Більше тут нічого не зібрати.")
        else:
            medal, tier_name, _ = TIERS[a.tier]
            text = f"{medal} <@{uid}> отримує досягнення **{a.name}** · {tier_name.lower()}\n-# {a.desc}"
        bot.announce.setdefault(guild.id, []).append(text)
    return new


RECORD_INFO = {   # ключ → (назва, формат, з якого значення вже варто оголошувати)
    "longest_session": ("🕐 Найдовша сесія", fmt_dur, HOUR),
    "max_concurrent": ("👥 Найбільше людей у войсі одночасно",
                       lambda v: plural(v, "людина", "людини", "людей"), 5),
    "busiest_day": ("📅 Найактивніший день сервера", fmt_dur, 2 * HOUR),
    "longest_streak": ("🔥 Найдовший стрік", lambda v: plural(v, "день", "дні", "днів") + " поспіль", 3),
}


def update_record(guild: discord.Guild, key: str, value: float, uid: int | None, ts: int) -> None:
    cur = db.q("SELECT value, user_id FROM records WHERE guild_id=? AND key=?", (guild.id, key))
    if cur and value <= cur[0]["value"]:
        return
    db.x("INSERT OR REPLACE INTO records(guild_id, key, value, user_id, ts) VALUES(?, ?, ?, ?, ?)",
         (guild.id, key, value, uid, ts))
    title, fmt, worth = RECORD_INFO[key]
    if cur and value >= worth:  # перший запис ставимо мовчки — це ще не «рекорд», а старт
        who = f" — <@{uid}>" if uid else ""
        prev = fmt(cur[0]["value"]) + (f", <@{cur[0]['user_id']}>" if cur[0]["user_id"] else "")
        bot.announce.setdefault(guild.id, []).append(
            f"🏆 **Новий рекорд сервера!** {title}{who}: **{fmt(value)}**\n-# попередній: {prev}")


COMEBACK_DAYS = 14   # не було у войсі стільки днів — «з поверненням»


def check_level(g: discord.Guild, uid: int) -> None:
    """Новий рівень — оголосити. Перший підрахунок для людини — мовчки (це старт, а не підвищення)."""
    lvl, total, left = level_info(g.id, uid, now_ts())
    row = db.q("SELECT level FROM levels WHERE guild_id=? AND user_id=?", (g.id, uid))
    if row and lvl <= row[0]["level"]:
        return
    db.x("INSERT OR REPLACE INTO levels(guild_id, user_id, level) VALUES(?, ?, ?)", (g.id, uid, lvl))
    if not row or lvl == 0:
        return
    bot.announce.setdefault(g.id, []).append(
        f"⭐ <@{uid}> піднімається до **{lvl} рівня**! {fmt_dur(total)} у войсі загалом\n"
        f"-# до {lvl + 1}-го — ще {fmt_dur(left)}")
    if any(row[0]["level"] < n <= lvl for n in LEVEL_ROLES):
        spawn(sync_level_role(g, uid))


async def sync_level_role(g: discord.Guild, uid: int) -> None:
    """Постійна роль «⭐ Рівень N+» за найвищий досягнутий поріг (якщо ролі на сервері ввімкнені)."""
    s = db.settings(g.id)
    m = g.get_member(uid)
    if not s or not s["roles_enabled"] or not m or m.bot or not g.me.guild_permissions.manage_roles:
        return
    row = db.q("SELECT level FROM levels WHERE guild_id=? AND user_id=?", (g.id, uid))
    lvl = row[0]["level"] if row else 0
    want = max((n for n in LEVEL_ROLES if lvl >= n), default=None)
    for n in LEVEL_ROLES:
        if n == want:
            role = await ensure_role(g, RoleDef(f"lvl{n}", f"⭐ Рівень {n}+", 0xF5C542, "", "",
                                                None, 0, None))
        else:
            role = role_for(g, f"lvl{n}")
        if role is None or role >= g.me.top_role:
            continue
        try:
            if n == want and role not in m.roles:
                await m.add_roles(role, reason="Рівень у войсі")
            elif n != want and role in m.roles:
                await m.remove_roles(role, reason="Рівень у войсі: вищий поріг")
        except discord.HTTPException as e:
            log.warning("level role %s: %s", n, e)


# Ролі за досягнення. Рахуються лише справжні (🎭 фальшиві — ні).
# 1) Драбина — у людини одна, найвища: від «Початківця» до «Легенди». Фальшива платина → «Фальшива легенда».
# 2) Значки — незалежні, за тематичні досягнення (можна мати кілька).
ACH_ROLES = [   # драбина, згори вниз: ключ, назва, колір
    ("ach_legend", "💎 Легенда", 0x5CE1E6),
    ("ach_fake", "🎭 Фальшива легенда", 0x9B59B6),
    ("ach_75", "🔥 Майже легенда", 0xE74C3C),
    ("ach_half", "⚡ Пів-легенди", 0xF1C40F),
    ("ach15", "🏆 Колекціонер", 0xE67E22),
    ("ach10", "🏅 Збирач", 0x2ECC71),
    ("ach5", "🎖️ Мисливець за ачівками", 0x95A5A6),
    ("ach3", "🐣 Початківець", 0xBFC9CA),
]
ACH_ROLE_MIN = {"ach15": 15, "ach10": 10, "ach5": 5, "ach3": 3}
NIGHT_ACHS = {"night10", "owl5", "nightshow", "t444", "sleepless"}
ACH_BADGES = [  # ключ, назва, колір, умова (набір справжніх ключів → bool)
    ("badge_gold", "🥇 Золотий фонд", 0xF1C40F, lambda k: len(k & {a.key for a in ACHIEVEMENTS if a.tier == "gold"}) >= 3),
    ("badge_clown", "🤡 Клоун сервера", 0x9B59B6, lambda k: len(k & {a.key for a in ACHIEVEMENTS if a.tier == "shame"}) >= 3),
    ("badge_kino", "🍿 Кіноман", 0xC6EF5F, lambda k: len(k & {a.key for a in ACHIEVEMENTS if a.kino}) >= 4),
    ("badge_steam", "🎮 Задрот", 0x1B2838, lambda k: len(k & {a.key for a in ACHIEVEMENTS if a.steam}) >= 2),
    ("badge_secret", "🕵️ Знавець таємниць", 0x34495E, lambda k: len(k & {a.key for a in ACHIEVEMENTS if a.secret}) >= 2),
    ("badge_night", "🌙 Нічна зміна", 0x2C3E50, lambda k: len(k & NIGHT_ACHS) >= 2),
]


def legend_keys() -> set[str]:
    """Досягнення, які рахуються до платини (усе, крім ігрових, кіно і «ганебних»)."""
    return {a.key for a in ACHIEVEMENTS if a is not PLATINUM and not a.steam and not a.kino and a.tier != "shame"}


def ach_role_key(gid: int, uid: int) -> str | None:
    real, every = earned(gid, uid, real=True), earned(gid, uid)
    if PLATINUM.key in real:
        return "ach_legend"
    if PLATINUM.key in every:
        return "ach_fake"
    base = legend_keys()
    got = len(set(real) & base)
    if got * 4 >= len(base) * 3:
        return "ach_75"
    if got * 2 >= len(base):
        return "ach_half"
    shame = {a.key for a in ACHIEVEMENTS if a.tier == "shame"}
    n = len(set(real) - shame)
    return next((k for k, m in ACH_ROLE_MIN.items() if n >= m), None)


def ach_badges(gid: int, uid: int) -> set[str]:
    real = set(earned(gid, uid, real=True))
    return {key for key, _, _, test in ACH_BADGES if test(real)}


async def sync_ach_roles(g: discord.Guild) -> None:
    """Звірити ролі за досягнення з базою (раз на 5 хв). Нову сходинку чи значок — оголосити."""
    if not g.me.guild_permissions.manage_roles:
        return
    first = db.meta(f"achroles2:{g.id}") != "1"          # перший прохід — мовчки (це старт, не новина)
    rank = {k: i for i, (k, _, _) in enumerate(ACH_ROLES)}
    users = {r["user_id"] for r in db.q("SELECT DISTINCT user_id FROM achievements WHERE guild_id=?", (g.id,))}
    roles: dict[str, discord.Role] = {}
    for key, name, color, *_ in ACH_ROLES + ACH_BADGES:
        role = role_for(g, key) or await ensure_role(g, RoleDef(key, name, color, "", "", None, 0, None))
        if role is None or role >= g.me.top_role:
            continue
        roles[key] = role
        users |= {m.id for m in role.members}
    badge_keys = {k for k, *_ in ACH_BADGES}
    for uid in users:
        m = g.get_member(uid)
        if not m or m.bot:
            continue
        want = ach_role_key(g.id, uid)
        badges = ach_badges(g.id, uid)
        had = {k for k, r in roles.items() if r in m.roles}
        had_ladder = had - badge_keys
        try:
            for k in had:
                if (k in badge_keys and k not in badges) or (k not in badge_keys and k != want):
                    await m.remove_roles(roles[k], reason="Ролі за досягнення")
            gained = [k for k in ([want] if want else []) + sorted(badges) if k in roles and k not in had]
            if gained:
                await m.add_roles(*(roles[k] for k in gained), reason="Ролі за досягнення")
            if not first:
                for k in gained:
                    if k in badge_keys:
                        bot.announce.setdefault(g.id, []).append(f"🎖️ <@{uid}> отримує значок **{roles[k].name}**!")
                    elif not had_ladder or rank[k] < min(rank[x] for x in had_ladder):
                        bot.announce.setdefault(g.id, []).append(
                            f"🪜 <@{uid}> піднімається до **{roles[k].name}** — за зібрані досягнення!")
        except discord.HTTPException as e:
            log.warning("ach roles for %s: %s", uid, e)
    if first:
        db.set_meta(f"achroles2:{g.id}", "1")


def after_voice_change(g: discord.Guild, uid: int, before_ch, after_ch, dur: int | None, ts: int) -> None:
    key = (g.id, uid)
    if before_ch is None and after_ch:
        last = db.q("SELECT MAX(end) FROM sessions WHERE guild_id=? AND user_id=? AND end IS NOT NULL AND end < ?",
                    (g.id, uid, ts))[0][0]
        if last and ts - last >= COMEBACK_DAYS * DAY:
            days = (ts - last) // DAY
            bot.announce.setdefault(g.id, []).append(
                f"👋 <@{uid}> повертається у войс після **{plural(days, 'дня', 'днів', 'днів')}** перерви. З поверненням!")
    if before_ch and not after_ch:
        check_level(g, uid)
    if before_ch and dur is not None:
        update_record(g, "longest_session", dur, uid, ts)
    if before_ch and (after_ch is None or after_ch.id != before_ch.id):
        # 💔 «Кинули»: людина лишилась у каналі сама, а за 15 хв звідти пішли ще хоча б двоє
        left = [u for (gid, u), seg in tracker.open.items() if gid == g.id and seg.channel_id == before_ch.id]
        if len(left) == 1:
            gone = db.q("SELECT COUNT(DISTINCT user_id) FROM sessions WHERE guild_id=? AND channel_id=? AND user_id!=?"
                        " AND end>=?", (g.id, before_ch.id, left[0], ts - 15 * 60))[0][0]
            if gone >= 2:
                check_achievements(g, left[0], dumped=True)
    if before_ch and not after_ch:
        bot.last_left[key] = ts
    flags: dict = {}
    if after_ch:
        if before_ch is None:
            lt = dt.datetime.fromtimestamp(ts, TZ)
            flags["at444"] = lt.hour == 4 and lt.minute == 44
            flags["dawn"] = lt.hour == 5
            left = bot.last_left.get(key)
            flags["boomerang"] = left is not None and ts - left <= 30
        in_guild = [(u, seg) for (gid, u), seg in tracker.open.items() if gid == g.id]
        update_record(g, "max_concurrent", len(in_guild), None, ts)
        here = [u for u, seg in in_guild if seg.channel_id == after_ch.id]
        if len(here) >= 8:
            flags["party"] = True
            for u in here:
                if u != uid:
                    check_achievements(g, u, party=True)
    check_achievements(g, uid, **flags)


def trap_try(g: discord.Guild, uid: int, ts: int) -> None:
    """Спроба зайти в «10й»: у стату не йде, лише рахуємо для прихованої ачівки 😈 666."""
    key = (g.id, uid)
    tries = bot.trap_joins[key] = [t for t in bot.trap_joins.get(key, []) if ts - t < HOUR] + [ts]
    if len(tries) < 6:
        return
    bot.trap_joins.pop(key, None)
    if any(a.key == "666" for a in check_achievements(g, uid, trap666=True)) and (m := g.get_member(uid)):
        spawn(dm_666(m))


TRAP_CHANNEL = os.getenv("TRAP_CHANNEL", "10й")   # канал-пастка (як в adminbot.py; mon лише рахує спроби для 😈 666)


def is_trap(ch) -> bool:
    """Це канал-пастка «10й»? (None / видалений канал — ні.)"""
    return ch is not None and getattr(ch, "name", None) == TRAP_CHANNEL


def drop_trap_seg(key: tuple[int, int]) -> None:
    """Прибрати відкриту сесію в «10й» (лишилась від старої версії) — без рахунку: рядок видаляємо."""
    seg = tracker.open.pop(key, None)
    if seg:
        db.x("DELETE FROM sessions WHERE id=?", (seg.row,))
        log.info("видалено сесію в «10й» (рядок %s, user %s)", seg.row, key[1])


async def dm_666(m: discord.Member) -> None:
    try:
        await m.send("😈 Ти пройшов(-ла) «10й».\nТебе просили. Тебе попереджали. Ти все одно зайшов(-ла) шість разів.\n"
                     "Отримуй приховане досягнення **😈 666**. Хазяїн задоволений.")
    except discord.HTTPException:
        pass


def daily_records(g: discord.Guild) -> None:
    """Раз на добу: учорашній день і стріки."""
    today0 = dt.datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    y0, y1 = int((today0 - dt.timedelta(days=1)).timestamp()), int(today0.timestamp())
    total = sum(clip(r, y0, y1) for r in session_rows(g.id, y0, y1))
    if total:
        update_record(g, "busiest_day", total, None, y0)
    recent = {r["user_id"] for r in session_rows(g.id, y0 - DAY, now_ts())}
    for uid in recent:
        _, best = user_streak(g.id, uid)
        if best:
            update_record(g, "longest_streak", best, uid, y0)


def achievements_embeds(gid: int, user) -> list[discord.Embed]:
    """Картка досягнень; що не влазить в один embed, переїжджає в наступні."""
    have = earned(gid, user.id)
    fakes = fake_achs(gid, user.id)
    best = min((TIER_ORDER.index(ACH_BY_KEY[k].tier) for k in have if k in ACH_BY_KEY), default=None)
    e = discord.Embed(color=TIERS[TIER_ORDER[best]][2] if best is not None else ACCENT,
                      title=f"🏅 Досягнення — {user.display_name} ({len(have)}/{len(ACHIEVEMENTS)})")
    e.set_thumbnail(url=user.display_avatar.url)
    got, locked = [], []
    for a in sorted(ACHIEVEMENTS, key=lambda a: (TIER_ORDER.index(a.tier), have.get(a.key, 1 << 62))):
        if a.key in have:
            got.append(f"{ach_label(a)} · <t:{have[a.key]}:d>" + (f" · **{FAKE_MARK}**" if a.key in fakes else "")
                       + f"\n-# {a.desc}")
        elif a.secret:
            locked.append(f"🔒 {TIERS[a.tier][0]} ??? — секретне")
        else:
            locked.append(f"🔒 {ach_label(a)} — {a.desc}")
    if fakes:
        e.title += f" · 🎭 {len(fakes)} фальшивих"
    if got:
        pages = chunk_lines([tier_counts(have) + "\n", *got], DESC_MAX)
    else:
        pages = ["Поки жодного. Час заходити у войс 🎧"]
    e.description = pages[0]
    embeds = [e] + [discord.Embed(color=e.color, description=p) for p in pages[1:]]
    ahead = chunk_lines(locked, FIELD_MAX) or ["Зібрано все! 🤯"]
    return pack_fields(embeds, [("\u200b" if i else "Ще попереду", v) for i, v in enumerate(ahead)])


@bot.tree.command(name="achievements", description="Досягнення — свої або чужі")
@app_commands.describe(user="Чиї досягнення (за замовчуванням — твої)")
@app_commands.guild_only()
async def achievements_cmd(inter: discord.Interaction, user: discord.Member | None = None):
    user = user or inter.user
    await send_embeds(inter, achievements_embeds(inter.guild_id, user),
                      **site(f"/u/{user.id}", "🏅 Усі досягнення на сайті"))


@bot.tree.command(name="records", description="Рекорди сервера")
@app_commands.guild_only()
async def records_cmd(inter: discord.Interaction):
    gid, now = inter.guild_id, now_ts()
    e = discord.Embed(color=ACCENT, title="🏆 Рекорди сервера")
    stored = {r["key"]: r for r in db.q("SELECT * FROM records WHERE guild_id=?", (gid,))}
    lines = []
    for key, (title, fmt, _) in RECORD_INFO.items():
        r = stored.get(key)
        if r:
            who = f" — <@{r['user_id']}>" if r["user_id"] else ""
            lines.append(f"{title}{who}\n**{fmt(r['value'])}** · <t:{r['ts']}:D>")
        else:
            lines.append(f"{title}\n-# ще не встановлено")
    times = per_user_time(gid, 0, now)
    if times:
        uid, t = max(times.items(), key=lambda kv: kv[1])
        lines.append(f"⏱️ Найбільше часу у войсі загалом — <@{uid}>\n**{fmt_dur(t)}**")
    top_ach = db.q("SELECT user_id, COUNT(*) n, SUM(fake) fk FROM achievements WHERE guild_id=? GROUP BY user_id ORDER BY n DESC LIMIT 1", (gid,))
    if top_ach:
        lines.append(f"🏅 Найбільше досягнень — <@{top_ach[0]['user_id']}>\n**{top_ach[0]['n']} з {len(ACHIEVEMENTS)}**"
                     + (f" · 🎭 {top_ach[0]['fk']} фальшивих" if top_ach[0]["fk"] else ""))
    e.description = "\n\n".join(lines)
    await inter.response.send_message(embed=e, allowed_mentions=discord.AllowedMentions.none(), **site("/records", "🏆 Рекорди на сайті"))


# ─── Дні народження ─────────────────────────────────────────────────────────

db.c.executescript("""
CREATE TABLE IF NOT EXISTS birthdays(guild_id INTEGER, user_id INTEGER, day INTEGER, month INTEGER, year INTEGER,
    ts INTEGER, PRIMARY KEY(guild_id, user_id));
CREATE TABLE IF NOT EXISTS onthisday(md TEXT PRIMARY KEY, data TEXT, ts INTEGER);
""")
MONTHS_GEN = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня",
              "жовтня", "листопада", "грудня"]
MONTH_CHOICES = [app_commands.Choice(name=n, value=i) for i, n in enumerate(
    ["січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень", "вересень",
     "жовтень", "листопад", "грудень"], 1)]
BDAY_HOUR = 9          # о котрій вітати (за Києвом)
WIKI_UA = "voice-monitor-discord-bot/1.0 (Discord server stats bot)"
BDAY_WISHES = [
    "Бажаємо безкінечного онлайну, нульового пінгу й тіммейтів, які не ливають 🎮",
    "Хай цей рік буде як вдала катка: без лагів і з купою перемог 🏆",
    "Здоров'я, щастя і щоб мікрофон завжди був увімкнений, коли треба (і вимкнений, коли ні) 🎙️",
    "Хай дропається тільки легендарне, а дедлайни — ніколи 🍀",
    "Бажаємо стільки годин у войсі, щоб диван почав платити тобі оренду 🛋️",
    "Нехай усі мрії скачуються швидше, ніж торенти о третій ночі ⚡",
]


def bday_label(day: int, month: int) -> str:
    return f"{day} {MONTHS_GEN[month - 1]}"


def bday_on(row, d: dt.date) -> bool:
    """Чи день народження в цю дату. 29 лютого в невисокосний рік святкуємо 28-го."""
    if row["month"] == 2 and row["day"] == 29 and d.month == 2 and d.day == 28:
        return not (d.year % 4 == 0 and (d.year % 100 != 0 or d.year % 400 == 0))
    return row["month"] == d.month and row["day"] == d.day


def birthdays_on(gid: int, d: dt.date) -> list[sqlite3.Row]:
    return [r for r in db.q("SELECT * FROM birthdays WHERE guild_id=?", (gid,)) if bday_on(r, d)]


def next_bday(row, today: dt.date) -> dt.date:
    for add in range(0, 367 * 4 + 1):
        d = today + dt.timedelta(days=add)
        if bday_on(row, d):
            return d
    return today


def upcoming_birthdays(gid: int, today: dt.date, within: int = 366) -> list[tuple[int, dt.date, int, int | None]]:
    """[(хто, коли, через скільки днів, скільки виповниться або None)] — від найближчого."""
    out = []
    for r in db.q("SELECT * FROM birthdays WHERE guild_id=?", (gid,)):
        d = next_bday(r, today)
        left = (d - today).days
        if left <= within:
            out.append((r["user_id"], d, left, d.year - r["year"] if r["year"] else None))
    return sorted(out, key=lambda x: (x[2], x[0]))


async def onthisday(month: int, day: int) -> dict:
    """Факти дня з української Вікіпедії (кеш на 30 днів): births / events / holidays — [(рік, текст)]."""
    md = f"{month:02d}-{day:02d}"
    row = db.q("SELECT data, ts FROM onthisday WHERE md=?", (md,))
    if row and now_ts() - row[0]["ts"] < 30 * DAY:
        return json.loads(row[0]["data"])
    out: dict = {"births": [], "famous": [], "events": [], "holidays": []}
    try:
        async with httpx.AsyncClient(headers={"User-Agent": WIKI_UA}) as c:
            r = await c.get(f"https://api.wikimedia.org/feed/v1/wikipedia/uk/onthisday/all/{month:02d}/{day:02d}",
                            timeout=20)
            r.raise_for_status()
            d = r.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("onthisday %s failed: %s", md, e)
        return row and json.loads(row[0]["data"]) or out

    def items(key):
        return [(x.get("year"), re.sub(r"\[[a-z]{2,3}\]", "", x.get("text") or "").strip(),
                 bool((x.get("pages") or [{}])[0].get("thumbnail")))
                for x in d.get(key) or [] if x.get("text")]
    births = items("births")
    out["births"] = [(y, t) for y, t, _ in births]
    out["famous"] = [(y, t) for y, t, pic in births if pic]          # з фото — зазвичай відоміші
    out["events"] = [(y, t) for y, t, _ in items("selected")] or [(y, t) for y, t, _ in items("events")]
    out["holidays"] = [t for _, t, _ in items("holidays")]
    db.x("INSERT OR REPLACE INTO onthisday(md, data, ts) VALUES(?, ?, ?)", (md, json.dumps(out, ensure_ascii=False), now_ts()))
    return out


def _clip(text: str, n: int = 110) -> str:
    text = discord.utils.escape_markdown(text)
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def day_facts_fields(e: discord.Embed, facts: dict, seed: str, births: int = 4, events: int = 3) -> None:
    rnd = random.Random(seed)
    pool = facts.get("famous") or facts.get("births") or []
    pick = sorted(rnd.sample(pool, min(births, len(pool))), key=lambda x: x[0] or 0)
    if pick:
        e.add_field(name="⭐ Цього дня народились", inline=False,
                    value="\n".join(f"**{y}** — {_clip(t)}" for y, t in pick)[:1024])
    ev = facts.get("events") or []
    pick = sorted(rnd.sample(ev, min(events, len(ev))), key=lambda x: x[0] or 0)
    if pick:
        e.add_field(name="📜 Цей день в історії", inline=False,
                    value="\n".join(f"**{y}** — {_clip(t)}" for y, t in pick)[:1024])
    hol = facts.get("holidays") or []
    if hol:
        e.add_field(name="🎉 Свята й дні", inline=False,
                    value="\n".join(f"• {_clip(t, 90)}" for t in rnd.sample(hol, min(3, len(hol))))[:1024])


async def birthday_embed(rows: list, d: dt.date) -> discord.Embed:
    e = discord.Embed(color=0xFF69B4, title=f"🎂 Сьогодні, {bday_label(d.day, d.month)}, день народження!")
    lines = []
    for r in rows:
        age = f" — **{d.year - r['year']}** 🎉" if r["year"] else ""
        lines.append(f"🥳 <@{r['user_id']}>{age}")
    if len(rows) >= 2:
        lines.append("\n-# Ого, збіг! Святкуєте в один день 🎈")
    lines.append(f"\n> {random.Random(f'{d}{len(rows)}').choice(BDAY_WISHES)}")
    e.description = "\n".join(lines)
    day_facts_fields(e, await onthisday(d.month, d.day), f"{d.isoformat()}-bday")
    e.set_footer(text="Свій день народження — /birthday set · факти з української Вікіпедії")
    return e


def bday_role_def() -> RoleDef:
    return RoleDef("bday", "🎂 Іменинник", 0xFF69B4, "", "", None, 0, None)


async def sync_bday_role(g: discord.Guild, today: dt.date) -> None:
    """Роль «🎂 Іменинник» — на день народження (якщо ролі на сервері ввімкнені)."""
    s = db.settings(g.id)
    if not s or not s["roles_enabled"] or not g.me.guild_permissions.manage_roles:
        return
    want = {r["user_id"] for r in birthdays_on(g.id, today)}
    role = await ensure_role(g, bday_role_def()) if want else role_for(g, "bday")
    if role is None or role >= g.me.top_role:
        return
    try:
        for m in role.members:
            if m.id not in want:
                await m.remove_roles(role, reason="День народження минув")
        for uid in want:
            m = g.get_member(uid)
            if m and role not in m.roles:
                await m.add_roles(role, reason="День народження 🎂")
    except discord.HTTPException as e:
        log.warning("bday role: %s", e)


@tasks.loop(minutes=10)
async def birthday_loop():
    local = dt.datetime.now(TZ)
    if local.hour < BDAY_HOUR:
        return
    today = local.date()
    for g in bot.guilds:
        key = f"bday_done:{g.id}"
        if db.meta(key) == today.isoformat():
            continue
        db.set_meta(key, today.isoformat())
        await sync_bday_role(g, today)
        channel = announce_channel(g)
        if not channel:
            continue
        rows = birthdays_on(g.id, today)
        try:
            if rows:
                await channel.send(embed=await birthday_embed(rows, today),
                                   allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False))
            tomorrow = birthdays_on(g.id, today + dt.timedelta(days=1))
            if tomorrow:
                who = ", ".join(f"<@{r['user_id']}>" for r in tomorrow)
                await channel.send(f"⏰ Завтра день народження у {who} — не забудьте привітати! 🎁",
                                   allowed_mentions=discord.AllowedMentions.none(), silent=True)
        except discord.HTTPException as e:
            log.warning("birthday send failed: %s", e)


@birthday_loop.before_loop
async def _bday_wait():
    await bot.wait_until_ready()


# ─── Стейтем: мемна мудрість на замовлення ──────────────────────────────────

STATHAM_COOLDOWN = 60          # с між викликами від однієї людини
STATHAM_NAME = "💪・стейтем"
_statham_last: dict[tuple[int, int], float] = {}
_statham_prev: dict[tuple[int, int], str] = {}   # остання цитата для людини — щоб не повторювати двічі поспіль
db.c.executescript("""
CREATE TABLE IF NOT EXISTS statham_quotes(id INTEGER PRIMARY KEY, guild_id INTEGER, user_id INTEGER, text TEXT,
    added_by INTEGER, ts INTEGER);
""")


def personal_quotes(gid: int, uid: int) -> list[str]:
    return [r["text"] for r in db.q("SELECT text FROM statham_quotes WHERE guild_id=? AND user_id=? ORDER BY id", (gid, uid))]
STATHAM_INTRO = [
    "{who} передає тобі мудрість",
    "{who} вважає, що тобі зараз це потрібно",
    "{who} просив переказати",
    "тримай, це від {who}",
    "{who} каже: слухай сюди",
]


def statham_channel(g: discord.Guild):
    cid = db.meta(f"statham_ch:{g.id}")
    return g.get_channel(int(cid)) if cid else None


async def ensure_statham_channel(g: discord.Guild, channel: discord.TextChannel | None = None, by=None):
    """Окремий канал для мемів. Сам створює лише раз (якщо видалили — не відновлює без команди)."""
    if channel is None:
        if statham_channel(g) or (by is None and db.meta(f"statham_made:{g.id}")):
            return statham_channel(g)
        if not g.me.guild_permissions.manage_channels:
            log.info("statham: no manage_channels in %s — use /setup statham-channel", g.id)
            return None
        anchor = announce_channel(g)
        try:
            channel = await g.create_text_channel(
                STATHAM_NAME, category=getattr(anchor, "category", None),
                topic="Мемна мудрість на замовлення: /statham @людина (бот-монітор)",
                reason=f"канал для /statham{f' від {by}' if by else ''}")
        except discord.HTTPException:
            log.exception("statham: can't create channel in %s", g.id)
            return None
    db.set_meta(f"statham_ch:{g.id}", channel.id)
    db.set_meta(f"statham_made:{g.id}", 1)
    return channel


@bot.tree.command(name="statham", description="Підбадьорити когось мемною мудрістю від (не) Джейсона Стейтема")
@app_commands.describe(user="Кого підбадьорити (за замовчуванням — тебе)")
@app_commands.guild_only()
async def statham_cmd(inter: discord.Interaction, user: discord.Member | None = None):
    target = user or inter.user
    key = (inter.guild_id, inter.user.id)
    wait = STATHAM_COOLDOWN - (time.time() - _statham_last.get(key, 0))
    if wait > 0:
        return await inter.response.send_message(
            f"⏳ Стейтем ще обдумує попередню мудрість. Спробуй за {int(wait) + 1} с.", ephemeral=True)
    _statham_last[key] = time.time()
    ch = statham_channel(inter.guild) or inter.channel
    elsewhere = ch.id != inter.channel_id
    await inter.response.defer(ephemeral=elsewhere, thinking=True)
    pk = (inter.guild_id, target.id)
    png, q = await asyncio.to_thread(statham.random_meme, _statham_prev.get(pk),
                                     personal_quotes(inter.guild_id, target.id) or None)
    _statham_prev[pk] = q
    text = (f"{target.mention}, " + random.choice(STATHAM_INTRO).format(who=f"**{inter.user.display_name}**") + " 💪"
            if target.id != inter.user.id else f"{target.mention}, твоя мудрість на сьогодні 💪")
    file = discord.File(io.BytesIO(png), filename="statham.png")
    mentions = discord.AllowedMentions(users=[target], everyone=False, roles=False)
    if elsewhere:
        try:
            msg = await ch.send(text, file=file, allowed_mentions=mentions)
        except discord.HTTPException:
            return await inter.followup.send("Не можу писати в канал Стейтема — перевір мої права там.", ephemeral=True)
        await inter.followup.send(f"Кинув у {ch.mention}: {msg.jump_url}", ephemeral=True)
    else:
        await inter.followup.send(text, file=file, allowed_mentions=mentions)


@setup_group.command(name="statham-channel", description="Канал для /statham. Без каналу — створю #💪・стейтем")
@app_commands.describe(channel="Готовий канал (якщо не вказати — бот створить новий)")
@app_commands.check(_need_manage)
async def setup_statham_channel(inter: discord.Interaction, channel: discord.TextChannel | None = None):
    if channel is None and not inter.guild.me.guild_permissions.manage_channels:
        return await inter.response.send_message(
            "Мені бракує права «Керувати каналами». Створи канал сам і вкажи його в цій команді.", ephemeral=True)
    if channel is None:
        db.set_meta(f"statham_ch:{inter.guild_id}", "")
    ch = await ensure_statham_channel(inter.guild, channel, by=inter.user)
    await inter.response.send_message(f"✅ Мемна мудрість тепер летить у {ch.mention}." if ch
                                      else "Не вийшло створити канал — глянь мої права.", ephemeral=True)


@setup_group.command(name="statham-quote",
                     description="Особиста цитата: коли /statham кидають на цю людину — бот бере її цитати")
@app_commands.describe(user="Для кого", text="Цитата (без тексту — показати список; «-N» — видалити N-ту)")
@app_commands.check(_need_manage)
async def setup_statham_quote(inter: discord.Interaction, user: discord.Member, text: str | None = None):
    gid = inter.guild_id
    rows = db.q("SELECT id, text FROM statham_quotes WHERE guild_id=? AND user_id=? ORDER BY id", (gid, user.id))
    if text and text.strip().startswith("-") and text.strip()[1:].isdigit():
        n = int(text.strip()[1:])
        if not 1 <= n <= len(rows):
            return await inter.response.send_message(f"Немає цитати №{n}.", ephemeral=True)
        db.x("DELETE FROM statham_quotes WHERE id=?", (rows[n - 1]["id"],))
        return await inter.response.send_message(f"🗑️ Видалив: «{rows[n - 1]['text']}»", ephemeral=True)
    if text:
        text = " ".join(text.split())[:200]
        db.x("INSERT INTO statham_quotes(guild_id, user_id, text, added_by, ts) VALUES(?,?,?,?,?)",
             (gid, user.id, text, inter.user.id, now_ts()))
        await inter.response.defer(ephemeral=True, thinking=True)
        ph = statham.photos()
        png = await asyncio.to_thread(statham.render, text, random.choice(ph) if ph else None)
        return await inter.followup.send(f"✅ Тепер для {user.mention} цитат: **{len(rows) + 1}**. Ось як виглядає:",
                                         file=discord.File(io.BytesIO(png), filename="statham.png"), ephemeral=True,
                                         allowed_mentions=discord.AllowedMentions.none())
    lst = "\n".join(f"{i}. {r['text']}" for i, r in enumerate(rows, 1)) or "поки немає — бот бере загальні"
    await inter.response.send_message(f"Особисті цитати для {user.mention}:\n{lst}", ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())


@setup_group.command(name="statham-photo", description="Додати фото для мемів /statham (краще — вирізане на білому тлі)")
@app_commands.describe(image="Картинка PNG / JPG / WEBP до 8 МБ")
@app_commands.check(_need_manage)
async def setup_statham_photo(inter: discord.Interaction, image: discord.Attachment):
    if not (image.content_type or "").startswith("image/") or image.size > 8 * 1024 * 1024:
        return await inter.response.send_message("Потрібна картинка PNG / JPG / WEBP до 8 МБ.", ephemeral=True)
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        path = await asyncio.to_thread(statham.add_photo, await image.read(), image.filename)
    except Exception:  # noqa: BLE001 — бита картинка
        return await inter.followup.send("Не схоже на картинку, яку я можу відкрити 🤔", ephemeral=True)
    png = await asyncio.to_thread(statham.render, random.choice(statham.QUOTES), path)
    await inter.followup.send(f"✅ Додав. Фото в колекції: **{len(statham.photos())}**. Ось як виглядає:",
                              file=discord.File(io.BytesIO(png), filename="statham.png"), ephemeral=True)


birthday_group = app_commands.Group(name="birthday", description="Дні народження", guild_only=True)


@birthday_group.command(name="set", description="Вказати день народження — свій або (для адмінів) чужий")
@app_commands.describe(day="День (1–31)", month="Місяць",
                       year="Рік (необов'язково — тоді в привітанні буде вік)", user="Чий (за замовчуванням — твій)")
@app_commands.choices(month=MONTH_CHOICES)
async def birthday_set(inter: discord.Interaction, day: app_commands.Range[int, 1, 31], month: int,
                       year: app_commands.Range[int, 1900, 2030] | None = None, user: discord.Member | None = None):
    user = user or inter.user
    if not _can_edit(inter, user):
        return await inter.response.send_message("Чужий день народження може вказати лише адмін.", ephemeral=True)
    try:
        dt.date(year or 2000, month, day)
    except ValueError:
        return await inter.response.send_message("Такої дати не буває 🤔", ephemeral=True)
    if year and dt.date(year, month, day) > dt.datetime.now(TZ).date():
        return await inter.response.send_message("Ще не народився(-лась)? 🤔 Перевір рік.", ephemeral=True)
    await inter.response.defer()
    db.x("INSERT OR REPLACE INTO birthdays(guild_id, user_id, day, month, year, ts) VALUES(?, ?, ?, ?, ?, ?)",
         (inter.guild_id, user.id, day, month, year, now_ts()))
    today = dt.datetime.now(TZ).date()
    row = {"day": day, "month": month, "year": year}
    left = (next_bday(row, today) - today).days
    e = discord.Embed(color=0xFF69B4, title=f"🎂 {user.display_name}: {bday_label(day, month)}")
    when_ = "**сьогодні!** 🥳" if left == 0 else ("завтра!" if left == 1 else f"через {plural(left, 'день', 'дні', 'днів')}")
    e.description = (f"Записав! Наступний день народження — {when_}\n"
                     f"-# Того дня о {BDAY_HOUR}:00 бот привітає в каналі підсумків.")
    same = [r["user_id"] for r in db.q("SELECT user_id FROM birthdays WHERE guild_id=? AND day=? AND month=? AND user_id!=?",
                                       (inter.guild_id, day, month, user.id))]
    if same:
        e.add_field(name="👯 На сервері в цей день також", inline=False, value=" ".join(f"<@{u}>" for u in same))
    day_facts_fields(e, await onthisday(month, day), f"{month}-{day}-set", births=5, events=2)
    await inter.followup.send(embed=e, allowed_mentions=discord.AllowedMentions.none())


@birthday_group.command(name="remove", description="Прибрати день народження")
@app_commands.describe(user="Чий (за замовчуванням — твій)")
async def birthday_remove(inter: discord.Interaction, user: discord.Member | None = None):
    user = user or inter.user
    if not _can_edit(inter, user):
        return await inter.response.send_message("Чужий день народження може прибрати лише адмін.", ephemeral=True)
    db.x("DELETE FROM birthdays WHERE guild_id=? AND user_id=?", (inter.guild_id, user.id))
    await inter.response.send_message("Прибрав 🗑️", ephemeral=True)


@birthday_group.command(name="list", description="Найближчі дні народження на сервері")
async def birthday_list(inter: discord.Interaction):
    today = dt.datetime.now(TZ).date()
    items = upcoming_birthdays(inter.guild_id, today)
    e = discord.Embed(color=0xFF69B4, title="🎂 Найближчі дні народження")
    if not items:
        e.description = "Поки ніхто не вказав. Будь першим: `/birthday set`"
    else:
        lines = []
        for uid, d, left, age in items[:20]:
            soon = "🥳 **сьогодні!**" if left == 0 else ("⏰ завтра" if left == 1 else f"через {plural(left, 'день', 'дні', 'днів')}")
            lines.append(f"**{bday_label(d.day, d.month)}** — <@{uid}>{f' · {age}' if age else ''} · {soon}")
        e.description = "\n".join(lines)
    await inter.response.send_message(embed=e, allowed_mentions=discord.AllowedMentions.none(), **site("/birthdays", "🎂 На сайті"))


@birthday_group.command(name="facts", description="Що цікавого сталося в цей день і хто тоді народився")
@app_commands.describe(day="День (за замовчуванням — сьогодні)", month="Місяць")
@app_commands.choices(month=MONTH_CHOICES)
async def birthday_facts(inter: discord.Interaction, day: app_commands.Range[int, 1, 31] | None = None,
                         month: int | None = None):
    today = dt.datetime.now(TZ).date()
    day, month = day or today.day, month or today.month
    try:
        dt.date(2000, month, day)
    except ValueError:
        return await inter.response.send_message("Такої дати не буває 🤔", ephemeral=True)
    await inter.response.defer()
    e = discord.Embed(color=0xFF69B4, title=f"📅 {bday_label(day, month)}")
    same = [r["user_id"] for r in db.q("SELECT user_id FROM birthdays WHERE guild_id=? AND day=? AND month=?",
                                       (inter.guild_id, day, month))]
    if same:
        e.description = "🎂 На сервері цього дня народились: " + " ".join(f"<@{u}>" for u in same)
    day_facts_fields(e, await onthisday(month, day), f"{month}-{day}-{now_ts() // 600}", births=5, events=4)
    if not e.fields:
        e.description = (e.description or "") + "\nВікіпедія зараз не відповідає — спробуй трохи пізніше."
    e.set_footer(text="Факти з української Вікіпедії")
    await inter.followup.send(embed=e, allowed_mentions=discord.AllowedMentions.none())


# ─── Музика (дані пише музичний бот) ────────────────────────────────────────

MUSIC_DB = os.getenv("MUSIC_DB", "/opt/music-bot/data/plays.db")
MUSIC_PERIODS = [
    app_commands.Choice(name="тиждень", value=7),
    app_commands.Choice(name="місяць", value=30),
    app_commands.Choice(name="весь час", value=0),
]


# ─── Steam ──────────────────────────────────────────────────────────────────

LIBRARY_EVERY = 6 * 3600
GAME_RESUME = 30 * 60    # бот лежав менше пів години — гру, що триває, продовжуємо, а не починаємо заново
MAX_ACCOUNTS = 5


@tasks.loop(seconds=90)
async def steam_poll():
    """Раз на півтори хвилини: хто з прив'язаних у що грає (Steam), раз на 6 год — бібліотека з годинами."""
    links = db.q("SELECT guild_id, user_id, steam_id, library_ts, ts FROM steam_links")
    if not links:
        return
    async with httpx.AsyncClient() as client:
        try:
            info = await steam.summaries(sorted({r["steam_id"] for r in links}), client) if steam.KEY else {}
        except (httpx.HTTPError, steam.SteamError, ValueError, KeyError) as exc:
            log.warning("steam summaries failed: %s", type(exc).__name__)
            info = {}
        now = now_ts()
        steam.sync_games(db.c, links, info, now, bot.boot_last, GAME_RESUME)
        for r in links:
            if r["steam_id"] not in info or now - (r["library_ts"] or 0) < LIBRARY_EVERY:
                continue
            key = (r["guild_id"], r["user_id"], r["steam_id"])
            try:
                games = await steam.library(r["steam_id"], client)
            except (httpx.HTTPError, steam.SteamError, ValueError, KeyError) as exc:
                log.warning("steam library failed: %s", type(exc).__name__)
                continue
            steam.save_library(db.c, key, r["ts"], now, games)
        if info:
            await rustnames.refresh(db.c, client, now)


@steam_poll.before_loop
async def _steam_wait():
    await bot.wait_until_ready()


@tasks.loop(minutes=30)
async def rust_poll():
    if steam.KEY:
        async with httpx.AsyncClient() as client:
            await ruststats.sync(db.c, client, now_ts())


@rust_poll.before_loop
async def _rust_wait():
    await bot.wait_until_ready()


ACH_BATCH = 40   # ігор за один прохід (раз на 10 хв); перший прохід по всій бібліотеці займає кілька годин


def _ach_line(uid: int, game: str, news: list[dict], appid: int) -> str:
    esc_ = discord.utils.escape_markdown
    game = game.strip()
    pct = {r["api"]: r["pct"] for r in db.q("SELECT api, pct FROM steam_ach_pct WHERE appid=?", (appid,))}

    def rare(a):
        p = pct.get(a["api"])
        return f" · 💎 рідкісне: є лише в {p:.1f}% гравців" if p is not None and p < 10 else ""
    if len(news) <= 3:
        return "\n".join(f"🎮 <@{uid}> отримує досягнення **«{esc_(a['name'])}»** у грі **{esc_(game)}**{rare(a)}"
                         for a in news)
    top = min(news, key=lambda a: pct.get(a["api"], 101))
    p = pct.get(top["api"])
    tail = f" · найрідкісніше — «{esc_(top['name'])}»" + (f" ({p:.1f}% гравців)" if p is not None else "")
    return (f"🎮 <@{uid}> отримує **{plural(len(news), 'досягнення', 'досягнення', 'досягнень')}**"
            f" у грі **{esc_(game)}**{tail}")


@tasks.loop(minutes=10)
async def steam_ach_poll():
    """Досягнення в Steam: перевіряє ігри, у які людина грала відтоді, як ми дивились востаннє,
    і пише в канал досягнень про нові (старі, отримані до привʼязки, — мовчки)."""
    if not steam.KEY:
        return
    now = now_ts()
    for r in db.q("SELECT DISTINCT steam_id FROM steam_links"):
        if db.meta(f"ach_base:{r['steam_id']}") is None:
            db.set_meta(f"ach_base:{r['steam_id']}", now)   # усе, що відкрито раніше, — вже не новина
    todo = db.q("SELECT l.steam_id, l.appid, MAX(l.name) name, MAX(l.forever) forever, a.appid IS NOT NULL seen"
                " FROM steam_library l LEFT JOIN steam_ach a ON a.steam_id=l.steam_id AND a.appid=l.appid"
                " WHERE l.forever>0 AND (a.appid IS NULL OR a.forever!=l.forever)"
                " GROUP BY l.steam_id, l.appid ORDER BY seen DESC, MAX(l.forever) DESC LIMIT ?", (ACH_BATCH,))
    if not todo:
        return
    touched: set[str] = set()
    out: list[tuple[str, int, str, list, bool]] = []   # (steam_id, appid, гра, нові, щойно 100%)
    async with httpx.AsyncClient() as client:
        for t in todo:
            sid, appid = t["steam_id"], t["appid"]
            try:
                ach = await steam.achievements(sid, appid, client)
                if ach and not db.q("SELECT 1 FROM steam_app WHERE appid=?", (appid,)):
                    pct = await steam.global_pct(appid, client)
                    db.x("INSERT OR REPLACE INTO steam_app(appid, total, avg, ts) VALUES(?, ?, ?, ?)",
                         (appid, len(ach), sum(pct.values()) / len(pct) if pct else None, now))
                    db.c.executemany("INSERT OR REPLACE INTO steam_ach_pct(appid, api, pct) VALUES(?, ?, ?)",
                                     [(appid, k, v) for k, v in pct.items()])
            except httpx.HTTPError as e:
                log.warning("steam achievements failed: %s", e)
                break
            if ach is None:   # закритий профіль — спробуємо знову, коли зміниться ігровий час
                db.x("INSERT OR REPLACE INTO steam_ach(steam_id, appid, name, done, total, forever, ts)"
                     " VALUES(?, ?, ?, 0, -1, ?, ?)", (sid, appid, t["name"], t["forever"], now))
                continue
            prev = db.q("SELECT done, total FROM steam_ach WHERE steam_id=? AND appid=?", (sid, appid))
            old = {r["api"] for r in db.q("SELECT api FROM steam_ach_got WHERE steam_id=? AND appid=?", (sid, appid))}
            got = [a for a in ach if a["done"]]
            fresh = [a for a in got if a["api"] not in old]
            db.c.executemany("INSERT OR IGNORE INTO steam_ach_got(steam_id, appid, api, unlock) VALUES(?, ?, ?, ?)",
                             [(sid, appid, a["api"], a["at"]) for a in fresh])
            db.x("INSERT OR REPLACE INTO steam_ach(steam_id, appid, name, done, total, forever, ts)"
                 " VALUES(?, ?, ?, ?, ?, ?, ?)", (sid, appid, t["name"], len(got), len(ach), t["forever"], now))
            touched.add(sid)
            base = int(db.meta(f"ach_base:{sid}") or now)
            news = sorted((a for a in fresh if a["at"] >= base), key=lambda a: a["at"])
            perfect_now = bool(ach) and len(got) == len(ach) and (not prev or prev[0]["done"] != prev[0]["total"])
            if news and not is_farm(appid):
                out.append((sid, appid, t["name"], news, perfect_now and len(ach) >= 5))
            await asyncio.sleep(1)
    for sid, appid, game, news, perfect in out:
        for link in db.q("SELECT guild_id, user_id FROM steam_links WHERE steam_id=?", (sid,)):
            lines = bot.announce.setdefault(link["guild_id"], [])
            lines.append(_ach_line(link["user_id"], game, news, appid))
            if perfect:
                n = db.q("SELECT total FROM steam_ach WHERE steam_id=? AND appid=?", (sid, appid))[0]["total"]
                lines.append(f"🏆 <@{link['user_id']}> проходить **{discord.utils.escape_markdown(game.strip())}** "
                             f"на **100%** — усі {n} досягнень!")
    if touched:
        marks = ",".join("?" * len(touched))
        for link in db.q(f"SELECT DISTINCT guild_id, user_id FROM steam_links WHERE steam_id IN ({marks})",
                         tuple(touched)):
            g = bot.get_guild(link["guild_id"])
            if g:
                check_achievements(g, link["user_id"])


@steam_ach_poll.before_loop
async def _steam_ach_wait():
    await bot.wait_until_ready()


steam_group = app_commands.Group(name="steam", description="Steam: прив'язка акаунтів і статистика ігор", guild_only=True)
NO_KEY = ("🔑 Steam ще не підключений: адмін має вписати `STEAM_API_KEY` у `.env` бота "
          "(безкоштовно: https://steamcommunity.com/dev/apikey) і перезапустити бота.")


def fmt_hours(minutes: int) -> str:
    """Ігровий час — у годинах, як у Steam: «1 673 год», «45 хв»."""
    if minutes < 60:
        return f"{minutes} хв"
    return f"{minutes // 60:,} год".replace(",", "\u00a0")


def steam_links_of(gid: int, uid: int) -> list[sqlite3.Row]:
    return db.q("SELECT * FROM steam_links WHERE guild_id=? AND user_id=? ORDER BY ts", (gid, uid))


def steam_library_of(gid: int, uid: int) -> list[sqlite3.Row]:
    """Бібліотека людини з усіх її акаунтів: однакові ігри зведені разом."""
    return db.q("SELECT appid, MAX(name) name, SUM(forever) forever, SUM(two_weeks) two_weeks, COUNT(*) accounts"
                " FROM steam_library WHERE guild_id=? AND user_id=? GROUP BY appid ORDER BY forever DESC", (gid, uid))


def playing_now(gid: int, uid: int) -> sqlite3.Row | None:
    rows = db.q("SELECT name, start FROM games WHERE guild_id=? AND user_id=? AND end IS NULL ORDER BY start LIMIT 1",
                (gid, uid))
    return rows[0] if rows else None


def _can_edit(inter: discord.Interaction, user: discord.abc.User) -> bool:
    return user.id == inter.user.id or inter.user.guild_permissions.manage_guild


@steam_group.command(name="link", description="Додати Steam-акаунт — свій або (для адмінів) чужий; можна кілька")
@app_commands.describe(profile="Посилання на профіль Steam, SteamID64 або нік з посилання",
                       user="Чий акаунт (за замовчуванням — твій; чужий може прив'язати адмін)")
async def steam_link(inter: discord.Interaction, profile: str, user: discord.Member | None = None):
    user = user or inter.user
    if not _can_edit(inter, user):
        return await inter.response.send_message("🔒 Прив'язати чужий акаунт може лише адмін («Керувати сервером»).",
                                                  ephemeral=True)
    if user.bot:
        return await inter.response.send_message("Ботам Steam не потрібен 🤖", ephemeral=True)
    if not steam.KEY:
        return await inter.response.send_message(NO_KEY, ephemeral=True)
    have = steam_links_of(inter.guild_id, user.id)
    await inter.response.defer(ephemeral=True)
    async with httpx.AsyncClient() as client:
        try:
            sid = await steam.resolve(profile, client)
            info = (await steam.summaries([sid], client)).get(sid) if sid else None
        except (httpx.HTTPError, steam.SteamError) as e:
            return await inter.followup.send(f"⚠️ Steam не відповів: {e}", ephemeral=True)
    if not sid or not info:
        return await inter.followup.send(
            "Не знайшов такий профіль. Скинь посилання виду `https://steamcommunity.com/id/нік` "
            "або `https://steamcommunity.com/profiles/7656…`.", ephemeral=True)
    taken = db.q("SELECT user_id FROM steam_links WHERE guild_id=? AND steam_id=? AND user_id!=?",
                 (inter.guild_id, sid, user.id))
    if taken:
        return await inter.followup.send(f"Цей Steam уже прив'язаний до <@{taken[0]['user_id']}>. "
                                         "Спершу `/steam unlink` у нього.", ephemeral=True,
                                         allowed_mentions=discord.AllowedMentions.none())
    if sid not in {r["steam_id"] for r in have} and len(have) >= MAX_ACCOUNTS:
        return await inter.followup.send(f"У {user.mention} вже {MAX_ACCOUNTS} акаунтів — це максимум.",
                                         ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    db.x("INSERT OR REPLACE INTO steam_links(guild_id, user_id, steam_id, linked_by, ts, persona, avatar, public, library_ts)"
         " VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0)",
         (inter.guild_id, user.id, sid, inter.user.id, now_ts(), info["persona"], info["avatar"], int(info["public"])))
    n = len({r["steam_id"] for r in have} | {sid})
    warn = ("" if info["public"] else
            "\n⚠️ Профіль закритий — Steam не покаже, у що людина грає. Треба: Steam → Профіль → "
            "Редагувати → Приватність → «Інформація про ігри: Відкрита».")
    await inter.followup.send(f"✅ {user.mention} ↔ Steam **{discord.utils.escape_markdown(info['persona'])}**"
                              f" ({steam.profile_url(sid)})"
                              + (f"\nУ {user.mention} тепер {n} Steam-акаунти — час рахується разом." if n > 1 else "")
                              + f"{warn}\n-# Ігри почнуть записуватись протягом 2 хвилин.",
                              ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@steam_group.command(name="unlink", description="Відв'язати Steam: один акаунт або всі")
@app_commands.describe(user="Чий акаунт (за замовчуванням — твій)",
                       profile="Який саме (посилання / SteamID64 / нік). Без нього — усі акаунти людини")
async def steam_unlink(inter: discord.Interaction, user: discord.Member | None = None, profile: str | None = None):
    user = user or inter.user
    if not _can_edit(inter, user):
        return await inter.response.send_message("🔒 Відв'язати чужий акаунт може лише адмін.", ephemeral=True)
    have = steam_links_of(inter.guild_id, user.id)
    targets = [r["steam_id"] for r in have]
    if profile:
        p = profile.strip().lower()
        targets = [r["steam_id"] for r in have
                   if r["steam_id"] in profile or (r["persona"] or "").lower() == p or p.rstrip("/").endswith(r["steam_id"])]
        if not targets and steam.KEY:
            try:
                sid = await steam.resolve(profile)
            except (httpx.HTTPError, steam.SteamError):
                sid = None
            targets = [s for s in [sid] if s in {r["steam_id"] for r in have}]
    if not targets:
        return await inter.response.send_message("Такого прив'язаного акаунта немає. Подивись `/steam list`.", ephemeral=True)
    now = now_ts()
    for sid in targets:
        steam.unlink(db.c, (inter.guild_id, user.id, sid), now)
    await inter.response.send_message(
        f"✅ Відв'язано від {user.mention}: {plural(len(targets), 'акаунт', 'акаунти', 'акаунтів')}. "
        "Записані ігри лишаються в статистиці.", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@steam_group.command(name="list", description="Хто прив'язав Steam і хто зараз грає")
@access_check()
async def steam_list(inter: discord.Interaction):
    rows = db.q("SELECT * FROM steam_links WHERE guild_id=? ORDER BY ts", (inter.guild_id,))
    people: dict[int, list] = {}
    for r in rows:
        people.setdefault(r["user_id"], []).append(r)
    e = discord.Embed(color=0x1B2838, title=f"🎮 Steam — {plural(len(people), 'людина', 'людини', 'людей')}, "
                                            f"{plural(len(rows), 'акаунт', 'акаунти', 'акаунтів')}")
    if not steam.KEY:
        e.description = NO_KEY
    elif not rows:
        e.description = "Поки нікого. `/steam link посилання` — прив'язати свій, адмін може вказати й `@людину`."
    else:
        lines = []
        for uid, accs in people.items():
            now_g = playing_now(inter.guild_id, uid)
            acc = ", ".join(f"[{discord.utils.escape_markdown(a['persona'] or a['steam_id'])}]({steam.profile_url(a['steam_id'])})"
                            + ("" if a["public"] else " ⚠️") for a in accs)
            lines.append(f"<@{uid}> — {acc}" + (f" · 🟢 **{now_g['name']}**" if now_g else ""))
        e.description = "\n".join(lines)[:4000]
        if any(not r["public"] for r in rows):
            e.set_footer(text="⚠️ — профіль закритий: Steam не каже, у що людина грає")
    await inter.response.send_message(embed=e, ephemeral=True, **site("/games", "🎮 Ігри на сайті"))


@steam_group.command(name="games", description="У що грає людина: зараз, за 2 тижні й за весь час")
@app_commands.describe(user="Чиї ігри (за замовчуванням — твої)")
@access_check()
async def steam_games(inter: discord.Interaction, user: discord.Member | None = None):
    user = user or inter.user
    links = steam_links_of(inter.guild_id, user.id)
    if not links:
        return await inter.response.send_message(
            f"У {user.mention} не прив'язаний Steam. `/steam link посилання @людина` (адмін) або `/steam link посилання` (сам).",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    now = now_ts()
    e = discord.Embed(color=0x1B2838, title=f"🎮 {user.display_name} у Steam",
                      url=steam.profile_url(links[0]["steam_id"]))
    if links[0]["avatar"]:
        e.set_thumbnail(url=links[0]["avatar"])
    if len(links) > 1:
        e.set_footer(text="Акаунти: " + ", ".join(a["persona"] or a["steam_id"] for a in links) + " — час зведено разом")
    g = playing_now(inter.guild_id, user.id)
    if g:
        e.description = f"🟢 Зараз грає в **{g['name']}** з <t:{g['start']}:R>"
    week = sorted(per_game_time(inter.guild_id, now - 7 * DAY, now, user.id).values(), key=lambda x: -x[1])[:5]
    if week:
        e.add_field(name="За тиждень (бот бачив)", inline=False,
                    value="\n".join(f"**{n}** — {fmt_dur(t)}" for n, t in week))
    lib = steam_library_of(inter.guild_id, user.id)
    recent = sorted((r for r in lib if r["two_weeks"]), key=lambda r: -r["two_weeks"])[:5]
    if recent:
        e.add_field(name="За 2 тижні (Steam)", inline=False,
                    value="\n".join(f"**{r['name']}** — {fmt_hours(r['two_weeks'])}" for r in recent))
    if lib:
        total = sum(r["forever"] for r in lib) * 60
        e.add_field(name=f"За весь час — {fmt_hours(total // 60)} у {plural(len(lib), 'грі', 'іграх', 'іграх')}", inline=False,
                    value="\n".join(f"**{r['name']}** — {fmt_hours(r['forever'])}" for r in lib[:5])
                    + f"\n-# {fun.time_joke(total, 'total', set())}")
    if not (g or week or lib):
        e.description = ("Поки нічого не видно. " + ("Бібліотека ще завантажується (до 2 хв)."
                         if any(a["public"] for a in links) else "Профіль закритий — Steam нічого не показує."))
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/u/{user.id}", "🎮 Профіль на сайті"))


@steam_group.command(name="top", description="У що найбільше грає сервер і хто з ким грав разом")
@app_commands.describe(period="За який час (за замовчуванням — тиждень)")
@app_commands.choices(period=PERIODS)
@access_check()
async def steam_top(inter: discord.Interaction, period: int = 7):
    now = now_ts()
    since = since_for(period, now)
    games = sorted(per_game_time(inter.guild_id, since, now).values(), key=lambda x: -x[1])[:10]
    e = discord.Embed(color=0x1B2838, title=f"🎮 Ігри сервера {PERIOD_NAME.get(period, '')}")
    if not games:
        e.description = (NO_KEY if not steam.KEY else
                         "Поки ніхто не грав (або Steam-профілі закриті). Прив'язати: `/steam link`.")
        return await inter.response.send_message(embed=e, ephemeral=True)
    medals = ["🥇", "🥈", "🥉"] + [f"{i}." for i in range(4, 11)]
    e.description = "\n".join(f"{medals[i]} **{n}** — {fmt_dur(t)}" for i, (n, t) in enumerate(games))
    players = sorted(per_user_game_time(inter.guild_id, since, now).items(), key=lambda kv: -kv[1])[:5]
    if players:
        e.add_field(name="🕹️ Хто найбільше грав", inline=False,
                    value="\n".join(f"{medals[i]} <@{u}> — {fmt_dur(t)}" for i, (u, t) in enumerate(players)))
    duo = [c for c in coplay(inter.guild_id, since, now) if c[3] >= 600][:3]
    if duo:
        e.add_field(name="🤝 Грали разом", inline=False,
                    value="\n".join(f"<@{a}> + <@{b}> — **{g}**, {fmt_dur(t)}" for a, b, g, t in duo))
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/games?p={period}", "🎮 Ігри на сайті"))


# ─── Що зіграти разом ───────────────────────────────────────────────────────

CATS_BATCH = 70            # ігор за прохід (раз на 5 хв): магазин Steam пускає ~200 запитів за 5 хв
CATS_STALE = 30 * DAY      # мітки гри перевіряємо раз на місяць
WP_KINDS = {"coop": "🤝 Кооператив онлайн", "pvp": "⚔️ Онлайн PvP", "multi": "🎮 Мультиплеєр"}
WP_SHOW = 7


async def fetch_cats(appids: list[int], client: httpx.AsyncClient, pause: float = 1.2) -> int:
    """Довантажити мітки магазину для ігор; → скільки вдалося (зупиняється, коли Steam каже «зачекай»)."""
    done = 0
    for appid in appids:
        try:
            cats = await steam.categories(appid, client)
        except steam.RateLimited:
            log.info("steam store rate limit, %d done", done)
            break
        except (httpx.HTTPError, ValueError) as e:
            log.warning("steam categories failed for %s: %s", appid, e)
            break
        db.x("INSERT OR REPLACE INTO steam_cats(appid, cats, ts) VALUES(?, ?, ?)",
             (appid, None if cats is None else ",".join(map(str, cats)), now_ts()))
        done += 1
        await asyncio.sleep(pause)
    return done


@tasks.loop(minutes=5)
async def steam_cats_poll():
    """Мітки «кооп / PvP / мультиплеєр» для ігор з бібліотек — потроху, найпопулярніші спершу."""
    todo = [r["appid"] for r in db.q(
        "SELECT l.appid FROM steam_library l LEFT JOIN steam_cats c ON c.appid=l.appid"
        " WHERE c.appid IS NULL OR c.ts < ? GROUP BY l.appid"
        " ORDER BY MAX(c.appid IS NOT NULL), SUM(l.forever) DESC LIMIT ?", (now_ts() - CATS_STALE, CATS_BATCH))]
    if todo:
        async with httpx.AsyncClient(headers={"Accept-Language": "en"}) as client:
            await fetch_cats(todo, client)


@steam_cats_poll.before_loop
async def _cats_wait():
    await bot.wait_until_ready()


def game_kinds(appids) -> dict[int, str | None]:
    """appid → 'coop' / 'pvp' / 'multi' / None (одиночна або немає в магазині); невідомі ще — відсутні в словнику."""
    ids = list(appids)
    out: dict[int, str | None] = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in db.q(f"SELECT appid, cats FROM steam_cats WHERE appid IN ({','.join('?' * len(part))})", part):
            out[r["appid"]] = steam.together_kind([int(c) for c in r["cats"].split(",") if c]) if r["cats"] else None
    return out


def remote_play(appids) -> set[int]:
    ids = list(appids)
    if not ids:
        return set()
    return {r["appid"] for r in db.q(f"SELECT appid, cats FROM steam_cats WHERE appid IN ({','.join('?' * len(ids))})", ids)
            if r["cats"] and steam.remote_together([int(c) for c in r["cats"].split(",")])}


def last_together(gid: int, uids: list[int], appids) -> dict[int, int]:
    """appid → коли востаннє хоча б двоє з компанії грали в неї одночасно (≥10 хв; бот бачить лише Steam)."""
    ids = list(appids)
    if not ids or len(uids) < 2:
        return {}
    rows = db.q(f"SELECT user_id, appid, start, COALESCE(end, ?) AS end FROM games WHERE guild_id=?"
                f" AND user_id IN ({','.join('?' * len(uids))}) AND appid IN ({','.join('?' * len(ids))})",
                (now_ts(), gid, *uids, *ids))
    by: dict[int, list] = {}
    for r in rows:
        by.setdefault(r["appid"], []).append(r)
    out: dict[int, int] = {}
    for appid, rs in by.items():
        for i, x in enumerate(rs):
            for y in rs[i + 1:]:
                if x["user_id"] != y["user_id"]:
                    a, b = max(x["start"], y["start"]), min(x["end"], y["end"])
                    if b - a >= 600:
                        out[appid] = max(out.get(appid, 0), b)
    return out


@bot.tree.command(name="whatplay", description="Що зіграти разом: спільні кооп- і PvP-ігри зі Steam-бібліотек компанії")
@app_commands.describe(user1="З ким (без нікого — усі, хто з тобою у войсі)", user2="І ще хтось", user3="І ще", user4="І ще")
@app_commands.guild_only()
@access_check()
async def whatplay_cmd(inter: discord.Interaction, user1: discord.Member | None = None, user2: discord.Member | None = None,
                       user3: discord.Member | None = None, user4: discord.Member | None = None):
    esc_ = discord.utils.escape_markdown
    picked = [u for u in (user1, user2, user3, user4) if u and not u.bot]
    if picked:
        people = [inter.user] + [u for u in picked if u.id != inter.user.id]
    else:
        vs = getattr(inter.user, "voice", None)
        people = [m for m in vs.channel.members if not m.bot] if vs and vs.channel else [inter.user]
    people = list({m.id: m for m in people}.values())
    if len(people) < 2:
        return await inter.response.send_message(
            "З ким граємо? `/whatplay @друг @ще` — або зайди у войс до компанії й напиши просто `/whatplay`.", ephemeral=True)
    if not steam.KEY:
        return await inter.response.send_message(NO_KEY, ephemeral=True)
    libs = {m.id: {r["appid"]: r for r in steam_library_of(inter.guild_id, m.id)} for m in people}
    no_lib = [m for m in people if not libs[m.id]]
    have = [m for m in people if libs[m.id]]
    if len(have) < 2:
        return await inter.response.send_message(
            "Потрібно хоча б двоє з відкритою бібліотекою Steam. Без неї: "
            + ", ".join(m.mention for m in no_lib) + " — `/steam link посилання`, а в Steam → Приватність → "
            "«Інформація про ігри: Відкрита».", ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    await inter.response.defer()
    owners: dict[int, set[int]] = {}
    for m in have:
        for appid in libs[m.id]:
            owners.setdefault(appid, set()).add(m.id)
    ids = {m.id for m in have}
    shared = [a for a, o in owners.items() if o == ids]
    almost = [a for a, o in owners.items() if len(ids) >= 3 and len(o) == len(ids) - 1]
    kinds = game_kinds(owners)
    missing = sorted((a for a in shared + almost if a not in kinds),
                     key=lambda a: -sum(libs[u][a]["forever"] for u in owners[a]))
    if missing:   # довантажити найважливіше одразу, решту — фоном
        async with httpx.AsyncClient(headers={"Accept-Language": "en"}) as client:
            await fetch_cats(missing[:40], client, pause=0.2)
        kinds = game_kinds(owners)

    def hours(a: int) -> int:
        return sum(libs[u][a]["forever"] for u in owners[a])

    def recent(a: int) -> int:
        return sum(libs[u][a]["two_weeks"] for u in owners[a])

    def name(a: int) -> str:
        return esc_(next(libs[u][a]["name"] for u in owners[a]).strip())

    def ok(a: int) -> bool:
        return bool(kinds.get(a)) and not is_farm(a)

    last = last_together(inter.guild_id, list(ids), [a for a in shared + almost if ok(a)])

    def line(a: int) -> str:
        tail = f" · {fmt_hours(hours(a))} на всіх" if hours(a) >= 60 else " · ще ніхто не грав"
        if a in last:
            tail += f" · разом <t:{last[a]}:R>"
        elif recent(a):
            tail += " · 🔥 грали за 2 тижні"
        elif hours(a) >= 600:
            tail += " · 💤 давно не запускали"
        return f"**{name(a)}**{tail}"

    names = ", ".join(m.display_name for m in have)
    e = discord.Embed(color=0x1B2838, title=f"🎲 Що зіграти разом — {esc_(names)}"[:256])
    good = sorted((a for a in shared if ok(a)), key=lambda a: (-recent(a), -hours(a)))
    for kind, title in WP_KINDS.items():
        rows = [a for a in good if kinds[a] == kind]
        if rows:
            more = f"\n-# і ще {len(rows) - WP_SHOW}" if len(rows) > WP_SHOW else ""
            e.add_field(name=f"{title} · {len(rows)}", inline=False,
                        value=("\n".join(line(a) for a in rows[:WP_SHOW]) + more)[:1024])
    near = sorted((a for a in almost if ok(a)), key=lambda a: (-recent(a), -hours(a)))[:4]
    if near:
        e.add_field(name="🛒 Майже: бракує одного", inline=False, value="\n".join(
            f"**{name(a)}** — нема в <@{(ids - owners[a]).pop()}>" for a in near))
    rp = remote_play(a for a, o in owners.items() if o != ids)
    rp_list = sorted(rp - set(near), key=lambda a: -hours(a))[:3]
    if rp_list:
        e.add_field(name="🛋️ Remote Play Together (досить, щоб гра була в одного)", inline=False, value="\n".join(
            f"**{name(a)}** — є в " + ", ".join(f"<@{u}>" for u in owners[a]) for a in rp_list))
    if not e.fields:
        e.description = ("Спільних ігор для компанії не знайшлось 😢" if not missing else
                         "Ще з'ясовую, які зі спільних ігор мультиплеєрні — спробуй за кілька хвилин.")
    else:
        e.description = f"Спільних ігор: **{len(shared)}**, із них для компанії — **{len(good)}**."
    unknown = sum(1 for a in shared if a not in kinds)
    foot = []
    if unknown:
        foot.append(f"ще уточнюю мітки для {plural(unknown, 'гри', 'ігор', 'ігор')} — зазирни пізніше")
    if no_lib:
        foot.append("без бібліотеки Steam: " + ", ".join(m.display_name for m in no_lib))
    foot.append("Steam не каже, на скільки гравців гра — перевір, чи влізете всі")
    e.set_footer(text=" · ".join(foot)[:2048])
    await inter.followup.send(embed=e, allowed_mentions=discord.AllowedMentions.none())


# ─── World of Tanks ─────────────────────────────────────────────────────────

WOT_FIELDS = ("battles", "wins", "damage", "frags", "survived", "xp", "spotted")
NO_WG = ("🔑 Танки ще не підключені: адмін має вписати `WG_APP_ID` у `.env` бота "
         "(безкоштовно: https://developers.wargaming.net → My Applications → Add application) і перезапустити бота.")


async def wot_snapshot(client: httpx.AsyncClient, accs: list[int]) -> None:
    """Запам'ятати лічильники акаунтів (лише якщо зіграні нові бої) і стан по танках."""
    now = now_ts()
    info = await wot.accounts(accs, client)
    known = {r["tank_id"] for r in db.q("SELECT tank_id FROM wot_vehicles")}
    for acc, a in info.items():
        db.x("UPDATE wot_links SET nickname=? WHERE account_id=?", (a["nickname"], acc))
        last = db.q("SELECT battles,ts FROM wot_snap WHERE account_id=? ORDER BY ts DESC LIMIT 1", (acc,))
        if last and last[0]["battles"] == a["battles"] and (not a["battles"] or db.q(
                "SELECT 1 FROM wot_tank_snap WHERE account_id=? AND ts=? LIMIT 1", (acc,last[0]["ts"]))):
            continue
        try:
            tanks = await wot.tanks(acc, client)
        except (httpx.HTTPError, wot.WotError) as e:
            log.warning("wot tanks failed: %s", type(e).__name__)
            continue
        if not tanks and a["battles"]:
            continue
        prev = {r["tank_id"]: r["battles"] for r in db.q(
            "SELECT tank_id, battles FROM wot_tank_snap t WHERE account_id=? AND ts="
            "(SELECT MAX(ts) FROM wot_tank_snap WHERE account_id=t.account_id AND tank_id=t.tank_id)", (acc,))}
        if last and last[0]["battles"] == a["battles"] and all(prev.get(tid) == b for tid, (b, _) in tanks.items()):
            continue
        db.c.execute("SAVEPOINT wot_sample")
        try:
            db.x("INSERT OR REPLACE INTO wot_snap VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (acc, now, a["battles"], a["wins"], a["damage"], a["frags"], a["survived"], a["xp"], a["spotted"],
                  a["rating"], a["last_battle"]))
            db.c.executemany("INSERT OR REPLACE INTO wot_tank_snap VALUES(?, ?, ?, ?, ?)",
                             [(acc, tid, now, b, w) for tid, (b, w) in tanks.items() if prev.get(tid) != b])
        except Exception:
            db.c.execute("ROLLBACK TO wot_sample")
            raise
        finally:
            db.c.execute("RELEASE wot_sample")
        unknown = [tid for tid in tanks if tid not in known]
        if unknown:
            try:
                for tid, v in (await wot.vehicles(unknown, client)).items():
                    db.x("INSERT OR REPLACE INTO wot_vehicles VALUES(?, ?, ?, ?, ?)",
                         (tid, v["name"], v["tier"], v["type"], v["icon"]))
                    known.add(tid)
            except (httpx.HTTPError, wot.WotError) as e:
                log.warning("wot vehicles failed: %s", e)


@tasks.loop(minutes=20)
async def wot_poll():
    if not wot.APP_ID:
        return
    accs = sorted({r["account_id"] for r in db.q("SELECT account_id FROM wot_links")})
    if not accs:
        return
    async with httpx.AsyncClient() as client:
        try:
            await wot_snapshot(client, accs)
        except (httpx.HTTPError, wot.WotError) as e:
            log.warning("wot poll failed: %s", e)


@wot_poll.before_loop
async def _wot_wait():
    await bot.wait_until_ready()


def wot_links_of(gid: int, uid: int) -> list[sqlite3.Row]:
    return db.q("SELECT * FROM wot_links WHERE guild_id=? AND user_id=? ORDER BY ts", (gid, uid))


def _snap_at(acc: int, ts: int):
    rows = db.q("SELECT * FROM wot_snap WHERE account_id=? AND ts<=? ORDER BY ts DESC LIMIT 1", (acc, ts))
    return rows[0] if rows else None


def wot_period(gid: int, uid: int, since: int, now: int) -> dict | None:
    """Бої людини (з усіх її акаунтів) за період і за весь час.

    За період — різниця лічильників; якщо акаунт прив'язали пізніше за початок періоду, рахуємо від прив'язки (partial).
    """
    links = wot_links_of(gid, uid)
    if not links:
        return None
    per = dict.fromkeys(WOT_FIELDS, 0)
    total = dict.fromkeys(WOT_FIELDS, 0)
    out = {"partial": False, "rating": 0, "last_battle": 0, "bases": {}, "seen": False}
    for link in links:
        acc = link["account_id"]
        cur = _snap_at(acc, now)
        if not cur:
            continue
        out["seen"] = True
        base = None
        if since:
            base = _snap_at(acc, since)
            if not base:
                base = db.q("SELECT * FROM wot_snap WHERE account_id=? ORDER BY ts LIMIT 1", (acc,))[0]
                out["partial"] = True
        out.setdefault("battle_limits", {})[acc] = cur["battles"] - (base["battles"] if base else 0)
        out["bases"][acc] = base["ts"] if base else 0
        for f in WOT_FIELDS:
            total[f] += cur[f]
            per[f] += cur[f] - (base[f] if base else 0)
        out["rating"] = max(out["rating"], cur["rating"] or 0)
        out["last_battle"] = max(out["last_battle"], cur["last_battle"] or 0)
    out["p"], out["all"] = per, total
    return out if out["seen"] else None


def wot_tanks_period(gid: int, uid: int, period: dict) -> list[tuple[int, int, int]]:
    """(tank_id, боїв, перемог) за період — від найбільшої к-сті боїв."""
    out: dict[int, list] = {}
    for acc, base_ts in period["bases"].items():
        for r in db.q("SELECT tank_id, battles, wins FROM wot_tank_snap t WHERE account_id=? AND ts="
                      "(SELECT MAX(ts) FROM wot_tank_snap WHERE account_id=t.account_id AND tank_id=t.tank_id)", (acc,)):
            b0 = db.q("SELECT battles, wins FROM wot_tank_snap WHERE account_id=? AND tank_id=? AND ts<=? "
                      "ORDER BY ts DESC LIMIT 1", (acc, r["tank_id"], base_ts)) if base_ts else []
            db_, dw = r["battles"] - (b0[0]["battles"] if b0 else 0), r["wins"] - (b0[0]["wins"] if b0 else 0)
            if db_ > 0 and db_ <= period.get("battle_limits", {}).get(acc, db_):
                t = out.setdefault(r["tank_id"], [0, 0])
                t[0] += db_
                t[1] += dw
    return sorted(((k, v[0], v[1]) for k, v in out.items()), key=lambda x: -x[1])


def vehicle(tank_id: int) -> dict | None:
    rows = db.q("SELECT * FROM wot_vehicles WHERE tank_id=?", (tank_id,))
    return dict(rows[0]) if rows else None


def wot_line(s: dict) -> str:
    b = s["battles"]
    if not b:
        return "боїв не було"
    return (f"**{plural(b, 'бій', 'бої', 'боїв')}** · {s['wins'] * 100 / b:.1f}% перемог · "
            f"{s['damage'] / b:.0f} шкоди за бій · {s['frags'] / b:.2f} фрагів")


def wot_ranking(gid: int, since: int, now: int) -> list[tuple[int, dict]]:
    out = []
    for uid in {r["user_id"] for r in db.q("SELECT user_id FROM wot_links WHERE guild_id=?", (gid,))}:
        s = wot_period(gid, uid, since, now)
        if s and s["p"]["battles"] > 0:
            out.append((uid, s["p"]))
    return sorted(out, key=lambda x: -x[1]["battles"])


def tank_of_week(gid: int, since: int, now: int, min_battles: int = 10) -> list[tuple[int, dict, int]]:
    """Танкісти за період: (хто, статистика, бали). Бали — сума місць за вінрейтом, шкодою й фрагами за бій
    (перше місце дає найбільше), тож виграє той, хто добрий в усьому, а не лише в одному."""
    serious = [(u, s) for u, s in wot_ranking(gid, since, now) if s["battles"] >= min_battles]
    n = len(serious)
    score = {u: 0 for u, _ in serious}
    for key in ("wins", "damage", "frags"):
        for place, (u, _) in enumerate(sorted(serious, key=lambda x: -x[1][key] / x[1]["battles"])):
            score[u] += n - place
    return sorted(((u, s, score[u]) for u, s in serious), key=lambda x: (-x[2], -x[1]["wins"] / x[1]["battles"]))


def tank_short(s: dict) -> str:
    b = s["battles"]
    return f"{s['wins'] * 100 / b:.1f}% перемог · {s['damage'] / b:.0f} шкоди · {s['frags'] / b:.2f} фрагів за {plural(b, 'бій', 'бої', 'боїв')}"


wot_group = app_commands.Group(name="wot", description="World of Tanks: прив'язка акаунтів і статистика боїв", guild_only=True)


@wot_group.command(name="link", description="Прив'язати акаунт World of Tanks — свій або (для адмінів) чужий; можна кілька")
@app_commands.describe(nick="Нік у грі або посилання на профіль", user="Чий акаунт (за замовчуванням — твій)")
async def wot_link(inter: discord.Interaction, nick: str, user: discord.Member | None = None):
    user = user or inter.user
    if not _can_edit(inter, user):
        return await inter.response.send_message("🔒 Прив'язати чужий акаунт може лише адмін («Керувати сервером»).",
                                                  ephemeral=True)
    if not wot.APP_ID:
        return await inter.response.send_message(NO_WG, ephemeral=True)
    have = wot_links_of(inter.guild_id, user.id)
    await inter.response.defer(ephemeral=True)
    async with httpx.AsyncClient() as client:
        try:
            found = await wot.find(nick, client)
            if found:
                taken = db.q("SELECT user_id FROM wot_links WHERE guild_id=? AND account_id=? AND user_id!=?",
                             (inter.guild_id, found[0], user.id))
                if taken:
                    return await inter.followup.send(f"Цей акаунт уже прив'язаний до <@{taken[0]['user_id']}>.",
                                                     ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if found[0] not in {r["account_id"] for r in have} and len(have) >= MAX_ACCOUNTS:
                    return await inter.followup.send(f"У {user.mention} вже {MAX_ACCOUNTS} акаунтів — це максимум.",
                                                     ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                db.x("INSERT OR REPLACE INTO wot_links VALUES(?, ?, ?, ?, ?, ?, ?)",
                     (inter.guild_id, user.id, found[0], found[1], wot.REGION, inter.user.id, now_ts()))
                await wot_snapshot(client, [found[0]])   # точка відліку — одразу
        except (httpx.HTTPError, wot.WotError) as e:
            return await inter.followup.send(f"⚠️ Wargaming не відповів: {e}", ephemeral=True)
    if not found:
        return await inter.followup.send(f"Не знайшов гравця **{discord.utils.escape_markdown(nick)}** на сервері "
                                         f"{wot.REGION.upper()}. Перевір нік (великі й малі літери не важливі).",
                                         ephemeral=True)
    own = _snap_at(found[0], now_ts())
    links = wot_links_of(inter.guild_id, user.id)
    s = wot_period(inter.guild_id, user.id, 0, now_ts()) if len(links) > 1 else None
    others = ", ".join(discord.utils.escape_markdown(r["nickname"]) for r in links if r["account_id"] != found[0])
    await inter.followup.send(
        f"✅ {user.mention} ↔ 🪖 **{discord.utils.escape_markdown(found[1])}** (<{wot.profile_url(*found)}>)\n"
        + (f"Цей акаунт за весь час: {wot_line(dict(own))}\n" if own else "")
        + (f"У {user.mention} тепер {plural(len(links), 'акаунт', 'акаунти', 'акаунтів')} (ще {others}) — у статистиці вони сумуються: "
           f"{wot_line(s['all'])}\n-# Не той власник? `/wot unlink` і `/wot link нік @людина`.\n" if s else "")
        + "-# Статистика за тиждень рахується від цього моменту: бот запам'ятовує бої раз на 20 хв.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@wot_group.command(name="unlink", description="Відв'язати акаунт World of Tanks")
@app_commands.describe(user="Чий (за замовчуванням — твій)", nick="Який саме; без нього — усі")
async def wot_unlink(inter: discord.Interaction, user: discord.Member | None = None, nick: str | None = None):
    user = user or inter.user
    if not _can_edit(inter, user):
        return await inter.response.send_message("🔒 Відв'язати чужий акаунт може лише адмін.", ephemeral=True)
    have = wot_links_of(inter.guild_id, user.id)
    targets = [r for r in have if not nick or r["nickname"].lower() == nick.strip().lower()]
    if not targets:
        return await inter.response.send_message("Такого прив'язаного акаунта немає. Подивись `/wot list`.", ephemeral=True)
    for r in targets:
        db.x("DELETE FROM wot_links WHERE guild_id=? AND user_id=? AND account_id=?", (inter.guild_id, user.id, r["account_id"]))
    await inter.response.send_message(f"✅ Відв'язано: {', '.join(discord.utils.escape_markdown(r['nickname']) for r in targets)}.", ephemeral=True)


@wot_group.command(name="list", description="Хто прив'язав World of Tanks")
@access_check()
async def wot_list(inter: discord.Interaction):
    rows = db.q("SELECT * FROM wot_links WHERE guild_id=? ORDER BY ts", (inter.guild_id,))
    e = discord.Embed(color=0x4B5320, title=f"🪖 World of Tanks — {plural(len(rows), 'акаунт', 'акаунти', 'акаунтів')}")
    if not wot.APP_ID:
        e.description = NO_WG
    elif not rows:
        e.description = "Поки нікого. `/wot link нік` — свій, адмін може вказати й `@людину`."
    else:
        now = now_ts()
        lines = []
        for r in rows:
            snap = _snap_at(r["account_id"], now)
            last = f" · останній бій <t:{snap['last_battle']}:R>" if snap and snap["last_battle"] else ""
            lines.append(f"<@{r['user_id']}> — [{discord.utils.escape_markdown(r['nickname'])}]"
                         f"({wot.profile_url(r['account_id'], r['nickname'], r['region'])}){last}")
        e.description = "\n".join(lines)[:4000]
    await inter.response.send_message(embed=e, ephemeral=True, **site("/tanks", "🪖 Танки на сайті"))


@wot_group.command(name="stats", description="Статистика танкіста: бої, вінрейт, шкода, улюблені танки")
@app_commands.describe(user="Чия (за замовчуванням — твоя)", period="За який час (за замовчуванням — тиждень)")
@app_commands.choices(period=PERIODS)
@access_check()
async def wot_stats(inter: discord.Interaction, user: discord.Member | None = None, period: int = 7):
    user = user or inter.user
    links = wot_links_of(inter.guild_id, user.id)
    if not links:
        return await inter.response.send_message(
            f"У {user.mention} не прив'язаний World of Tanks: `/wot link нік @людина`.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    now = now_ts()
    s = wot_period(inter.guild_id, user.id, since_for(period, now), now)
    e = discord.Embed(color=0x4B5320, title=f"🪖 {user.display_name} — {', '.join(discord.utils.escape_markdown(r['nickname']) for r in links)}",
                      url=wot.profile_url(links[0]["account_id"], links[0]["nickname"], links[0]["region"]))
    if not s:
        e.description = "Дані ще завантажуються (до 20 хв)."
        return await inter.response.send_message(embed=e, ephemeral=True)
    if period:
        e.add_field(name=f"{PERIOD_NAME.get(period, '').capitalize() or 'За період'}"
                         + (" (від прив'язки)" if s["partial"] else ""), value=wot_line(s["p"]), inline=False)
    a = s["all"]
    e.add_field(name="За весь час", inline=False, value=wot_line(a)
                + (f"\nВиживання {a['survived'] * 100 / a['battles']:.1f}% · особистий рейтинг **{s['rating']}**"
                   if a["battles"] else ""))
    if len(links) > 1:
        snaps = [(r["nickname"], _snap_at(r["account_id"], now)) for r in links]
        e.add_field(name="По акаунтах (за весь час)", inline=False, value="\n".join(
            f"**{discord.utils.escape_markdown(n)}**: {wot_line(dict(sn))}" for n, sn in snaps if sn))
    tanks_ = wot_tanks_period(inter.guild_id, user.id, s)[:5]
    if tanks_:
        e.add_field(name="Улюблені танки " + ("за період" if period else "за весь час"), inline=False,
                    value="\n".join(f"**{wot.tank_label(vehicle(t), t)}** — {plural(b, 'бій', 'бої', 'боїв')}, "
                                    f"{w * 100 / b:.0f}% перемог" for t, b, w in tanks_))
    if s["last_battle"]:
        e.set_footer(text="Останній бій")
        e.timestamp = dt.datetime.fromtimestamp(s["last_battle"], dt.timezone.utc)
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/u/{user.id}?p={period}", "🪖 Профіль на сайті"))


@wot_group.command(name="top", description="Танкісти сервера: хто більше грав, у кого кращий вінрейт і шкода")
@app_commands.describe(period="За який час (за замовчуванням — тиждень)")
@app_commands.choices(period=PERIODS)
@access_check()
async def wot_top(inter: discord.Interaction, period: int = 7):
    now = now_ts()
    rank = wot_ranking(inter.guild_id, since_for(period, now), now)
    e = discord.Embed(color=0x4B5320, title=f"🪖 Танкісти {PERIOD_NAME.get(period, '')}")
    if not rank:
        e.description = NO_WG if not wot.APP_ID else "За цей період ніхто не грав (або ще немає даних — бот рахує від прив'язки)."
        return await inter.response.send_message(embed=e, ephemeral=True)
    medals = ["🥇", "🥈", "🥉"] + [f"{i}." for i in range(4, 11)]
    e.description = "\n".join(f"{medals[i]} <@{u}> — {wot_line(s)}" for i, (u, s) in enumerate(rank[:10]))
    serious = [(u, s) for u, s in rank if s["battles"]]
    if len(serious) >= 2:
        wr = max(serious, key=lambda x: x[1]["wins"] / x[1]["battles"])
        dmg = max(serious, key=lambda x: x[1]["damage"] / x[1]["battles"])
        e.add_field(name="🎯 Найкращий вінрейт",
                    value=f"<@{wr[0]}> — {wr[1]['wins'] * 100 / wr[1]['battles']:.1f}% ({plural(wr[1]['battles'], 'бій', 'бої', 'боїв')})")
        e.add_field(name="💥 Найбільша середня шкода за бій",
                    value=f"<@{dmg[0]}> — {dmg[1]['damage'] / dmg[1]['battles']:.0f} ({plural(dmg[1]['battles'], 'бій', 'бої', 'боїв')})")
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/tanks?p={period}", "🪖 Танки на сайті"))


# ─── Лічильники «за весь час» → різниця за період (PUBG, CS) ────────────────

def snap_at(table: str, idcol: str, idv, ts: int):
    rows = db.q(f"SELECT * FROM {table} WHERE {idcol}=? AND ts<=? ORDER BY ts DESC LIMIT 1", (idv, ts))
    return rows[0] if rows else None


def counter_period(table: str, idcol: str, ids: list, fields: tuple, since: int, now: int) -> dict | None:
    """Сума лічильників кількох акаунтів: p — за період (від прив'язки, якщо прив'язали пізніше), all — за весь час."""
    per, total = dict.fromkeys(fields, 0), dict.fromkeys(fields, 0)
    seen, partial = False, False
    for idv in ids:
        cur = snap_at(table, idcol, idv, now)
        if not cur:
            continue
        seen = True
        base = None
        if since:
            base = snap_at(table, idcol, idv, since)
            if not base:
                base = db.q(f"SELECT * FROM {table} WHERE {idcol}=? ORDER BY ts LIMIT 1", (idv,))[0]
                partial = True
        for f in fields:
            total[f] += cur[f] or 0
            per[f] += (cur[f] or 0) - ((base[f] or 0) if base else 0)
    return {"p": per, "all": total, "partial": partial} if seen else None


def _period_title(period: int, partial: bool) -> str:
    return (PERIOD_NAME.get(period, "").capitalize() or "За період") + (" (від прив'язки)" if partial else "")


# ─── PUBG ───────────────────────────────────────────────────────────────────

NO_PUBG = ("🔑 PUBG ще не підключений: адмін має вписати `PUBG_API_KEY` у `.env` бота "
           "(безкоштовно: https://developer.pubg.com → Get your own API key) і перезапустити бота.")


async def pubg_snapshot(client: httpx.AsyncClient, accs: list[str]) -> None:
    now = now_ts()
    for i, acc in enumerate(accs):
        if i:
            await asyncio.sleep(7)          # ліміт PUBG — 10 запитів на хвилину
        st = await pubg.lifetime(acc, client)
        if not st:
            continue
        last = db.q("SELECT rounds FROM pubg_snap WHERE account_id=? ORDER BY ts DESC LIMIT 1", (acc,))
        if last and last[0]["rounds"] == st["rounds"]:
            continue
        db.x("INSERT OR REPLACE INTO pubg_snap VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
             (acc, now, *(st[f] for f in pubg.FIELDS)))


PUBG_RECENT = 20          # «останні N матчів», як на pubg.op.gg
PUBG_MATCH_BATCH = 150    # нових матчів за прохід (ендпоінт матчів без ліміту, але кожен — ~1 МБ JSON)


async def pubg_sync_matches(client: httpx.AsyncClient, accs: list[str]) -> None:
    await pubgdata.sync(db.c, client, accs, PUBG_MATCH_BATCH)


@tasks.loop(minutes=30)
async def pubg_poll():
    if not pubg.KEY:
        return
    accs = sorted({r["account_id"] for r in db.q("SELECT account_id FROM pubg_links")})
    if accs:
        async with httpx.AsyncClient() as client:
            try:
                await pubg_snapshot(client, accs)
            except (httpx.HTTPError, pubg.PubgError, KeyError, ValueError) as exc:
                log.warning("pubg snapshot failed: %s", type(exc).__name__)
            await asyncio.sleep(7)
            try:
                await pubg_sync_matches(client, accs)
            except (httpx.HTTPError, pubg.PubgError, KeyError, ValueError) as e:
                log.warning("pubg poll failed: %s", type(e).__name__)


def pubg_avg(value):
    return f"#{value:.1f}" if value else "—"


def pubg_recent(gid: int, uid: int, n: int = PUBG_RECENT) -> dict | None:
    """Останні n матчів людини (з усіх її акаунтів): місця, середнє місце, K/D, шкода, виживання, напарники."""
    accs = [r["account_id"] for r in pubg_links_of(gid, uid)]
    if not accs:
        return None
    rows = db.q(f"SELECT * FROM pubg_matches WHERE account_id IN ({','.join('?' * len(accs))}) AND mode!='skip'"
                " ORDER BY ts DESC LIMIT ?", (*accs, n))
    if not rows:
        return None
    k = len(rows)
    wins = sum(1 for r in rows if r["place"] == 1)
    mates: dict[str, int] = {}
    for r in rows:
        for m in json.loads(r["mates"] or "[]"):
            mates[m] = mates.get(m, 0) + 1
    linked = {r["name"].lower(): r["user_id"] for r in db.q("SELECT name, user_id FROM pubg_links WHERE guild_id=?", (gid,))}
    return {"n": k, "places": [r["place"] for r in rows], "avg_place": int(sum(r["place"] or 0 for r in rows) * 10 / max(1,sum(bool(r["place"]) for r in rows)) + 0.5) / 10,   # 17.45 → 17.5, як на pubg.op.gg
            "wins": wins, "top10": sum(1 for r in rows if 1 <= (r["place"] or 0) <= 10),
            "kd": sum(r["kills"] for r in rows) / max(k - wins, 1), "damage": sum(r["damage"] for r in rows) / k,
            "survived": sum(r["survived"] for r in rows) / k, "since": rows[-1]["ts"],
            "mates": [(name, cnt, linked.get(name.lower())) for name, cnt in
                      sorted(mates.items(), key=lambda kv: -kv[1])[:5]]}


def fmt_mmss(sec: float) -> str:
    return f"{int(sec) // 60}:{int(sec) % 60:02d}"


def pubg_places_line(places: list[int]) -> str:
    """Місця для Discord: 🍗 — перемога, **жирним** — топ-10."""
    return " ".join("🍗" if p == 1 else (f"**{p}**" if p <= 10 else str(p)) if p else "–" for p in places)


@pubg_poll.before_loop
async def _pubg_wait():
    await bot.wait_until_ready()


def pubg_links_of(gid: int, uid: int) -> list[sqlite3.Row]:
    return db.q("SELECT * FROM pubg_links WHERE guild_id=? AND user_id=? ORDER BY ts", (gid, uid))


def pubg_match_stats(accs: list[str], since: int, now: int) -> dict | None:
    """Підсумок за збереженими матчами (точно за період, а не від прив'язки): лічильники як у pubg.FIELDS
    плюс середнє місце й середній час виживання."""
    if not accs:
        return None
    rows = db.q(f"SELECT place, kills, damage, survived FROM pubg_matches WHERE account_id IN ({','.join('?' * len(accs))})"
                " AND mode!='skip' AND ts>=? AND ts<=?", (*accs, since, now))
    if not rows:
        return None
    n = len(rows)
    out = dict.fromkeys(pubg.FIELDS, 0)
    out.update(rounds=n, wins=sum(r["place"] == 1 for r in rows), top10=sum(1 <= (r["place"] or 0) <= 10 for r in rows),
               kills=sum(r["kills"] for r in rows), damage=sum(r["damage"] for r in rows))
    out["avg_place"] = int(sum(r["place"] or 0 for r in rows) * 10 / max(1,sum(bool(r["place"]) for r in rows)) + 0.5) / 10
    out["avg_survived"] = sum(r["survived"] for r in rows) / n
    return out


def pubg_period(gid: int, uid: int, since: int, now: int) -> dict | None:
    """p — за період: з матчів, якщо вони є (PUBG віддає матчі за 14 днів, бот їх зберігає), інакше — різниця
    лічильників від прив'язки; all — за весь час (лічильники PUBG)."""
    accs = [r["account_id"] for r in pubg_links_of(gid, uid)]
    s = counter_period("pubg_snap", "account_id", accs, pubg.FIELDS, since, now)
    if s and since:
        first = db.q(f"SELECT MIN(ts) t FROM pubg_matches WHERE account_id IN ({','.join('?' * len(accs))})"
                     " AND mode!='skip'", accs)[0]["t"]
        if first is not None:   # матчі вже збираються — період рахуємо з них (немає матчів = 0)
            marks = ",".join("?" * len(accs))
            valid = db.q(f"SELECT COUNT(*) n FROM pubg_health WHERE account_id IN ({marks})"
                         " AND status='ok' AND last_ok>=?", (*accs, now-5400))[0]["n"]
            incomplete = valid < len(set(accs))
            matches = pubg_match_stats(accs, since, now)
            if matches or not incomplete:
                s["p"] = matches or dict.fromkeys(pubg.FIELDS, 0)
            s["unavailable"] = incomplete and not s["p"]["rounds"]
            s["partial"] = incomplete or first > since + DAY
        elif not s["p"]["rounds"]:
            s["unavailable"] = True
    return s


def pubg_kd(s: dict) -> float:
    return s["kills"] / max(s["rounds"] - s["wins"], 1)


def pubg_line(s: dict) -> str:
    n = s["rounds"]
    if not n:
        return "матчів не було"
    return (f"**{plural(n, 'матч', 'матчі', 'матчів')}** · 🍗 {s['wins']} · топ-10 {s['top10'] * 100 / n:.0f}% · "
            f"{s['kills']} кілів (K/D {pubg_kd(s):.2f}) · {s['damage'] / n:.0f} шкоди за матч")


def pubg_ranking(gid: int, since: int, now: int) -> list[tuple[int, dict]]:
    out = []
    for uid in {r["user_id"] for r in db.q("SELECT user_id FROM pubg_links WHERE guild_id=?", (gid,))}:
        s = pubg_period(gid, uid, since, now)
        if s and s["p"]["rounds"] > 0:
            out.append((uid, s["p"]))
    return sorted(out, key=lambda x: -x[1]["rounds"])


pubg_group = app_commands.Group(name="pubg", description="PUBG: прив'язка акаунтів і статистика", guild_only=True)


@pubg_group.command(name="link", description="Прив'язати акаунт PUBG (Steam) — свій або (для адмінів) чужий; можна кілька")
@app_commands.describe(nick="Нік у PUBG — точно як у грі, з великими й малими літерами", user="Чий акаунт (за замовчуванням — твій)")
async def pubg_link(inter: discord.Interaction, nick: str, user: discord.Member | None = None):
    user = user or inter.user
    if not _can_edit(inter, user):
        return await inter.response.send_message("🔒 Прив'язати чужий акаунт може лише адмін («Керувати сервером»).",
                                                  ephemeral=True)
    if not pubg.KEY:
        return await inter.response.send_message(NO_PUBG, ephemeral=True)
    have = pubg_links_of(inter.guild_id, user.id)
    await inter.response.defer(ephemeral=True)
    async with httpx.AsyncClient() as client:
        try:
            found = await pubg.find(nick, client)
            if found:
                taken = db.q("SELECT user_id FROM pubg_links WHERE guild_id=? AND account_id=? AND user_id!=?",
                             (inter.guild_id, found[0], user.id))
                if taken:
                    return await inter.followup.send(f"Цей акаунт уже прив'язаний до <@{taken[0]['user_id']}>.",
                                                     ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                if found[0] not in {r["account_id"] for r in have} and len(have) >= MAX_ACCOUNTS:
                    return await inter.followup.send(f"У {user.mention} вже {MAX_ACCOUNTS} акаунтів — це максимум.",
                                                     ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                db.x("INSERT OR REPLACE INTO pubg_links VALUES(?, ?, ?, ?, ?, ?)",
                     (inter.guild_id, user.id, found[0], found[1], inter.user.id, now_ts()))
                await pubg_snapshot(client, [found[0]])
        except (httpx.HTTPError, pubg.PubgError) as e:
            return await inter.followup.send(f"⚠️ PUBG не відповів: {e}", ephemeral=True)
    if not found:
        return await inter.followup.send(
            f"Не знайшов гравця **{discord.utils.escape_markdown(nick)}** у PUBG (Steam). "
            "Нік треба вписати **точно як у грі** — PUBG розрізняє великі й малі літери.", ephemeral=True)
    own = snap_at("pubg_snap", "account_id", found[0], now_ts())
    await inter.followup.send(
        f"✅ {user.mention} ↔ 🍗 **{discord.utils.escape_markdown(found[1])}** (<{pubg.profile_url(found[1])}>)\n"
        + (f"За весь час: {pubg_line(dict(own))}\n" if own else "")
        + "-# Статистика за тиждень рахується від цього моменту: бот запам'ятовує матчі раз на 30 хв.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@pubg_group.command(name="unlink", description="Відв'язати акаунт PUBG")
@app_commands.describe(user="Чий (за замовчуванням — твій)", nick="Який саме; без нього — усі")
async def pubg_unlink(inter: discord.Interaction, user: discord.Member | None = None, nick: str | None = None):
    user = user or inter.user
    if not _can_edit(inter, user):
        return await inter.response.send_message("🔒 Відв'язати чужий акаунт може лише адмін.", ephemeral=True)
    targets = [r for r in pubg_links_of(inter.guild_id, user.id) if not nick or r["name"].lower() == nick.strip().lower()]
    if not targets:
        return await inter.response.send_message("Такого прив'язаного акаунта немає.", ephemeral=True)
    for r in targets:
        db.x("DELETE FROM pubg_links WHERE guild_id=? AND user_id=? AND account_id=?", (inter.guild_id, user.id, r["account_id"]))
    await inter.response.send_message(
        f"✅ Відв'язано: {', '.join(discord.utils.escape_markdown(r['name']) for r in targets)}.", ephemeral=True)


@pubg_group.command(name="stats", description="PUBG: матчі, перемоги, кіли, шкода, рейтинг сезону")
@app_commands.describe(user="Чия статистика (за замовчуванням — твоя)", period="За який час")
@app_commands.choices(period=PERIODS)
async def pubg_stats(inter: discord.Interaction, user: discord.Member | None = None, period: int = 7):
    user = user or inter.user
    links = pubg_links_of(inter.guild_id, user.id)
    if not links:
        return await inter.response.send_message(f"У {user.mention} не прив'язаний PUBG: `/pubg link нік @людина`.",
                                                  ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    await inter.response.defer(ephemeral=True)
    now = now_ts()
    s = pubg_period(inter.guild_id, user.id, since_for(period, now), now)
    names = ", ".join(discord.utils.escape_markdown(r["name"]) for r in links)
    e = discord.Embed(color=0xF2A900, title=f"🍗 {user.display_name} — {names}", url=pubg.profile_url(links[0]["name"]))
    if not s:
        e.description = "Дані ще завантажуються (до 30 хв)."
        return await inter.followup.send(embed=e, ephemeral=True)
    if period:
        e.add_field(name=_period_title(period, s["partial"]), value="Дані за період ще не підтверджено." if s.get("unavailable") else pubg_line(s["p"]), inline=False)
    a = s["all"]
    extra = (f"\nХедшоти {a['headshots'] * 100 / max(a['kills'], 1):.0f}% кілів · асисти {a['assists']} · "
             f"підняв(-ла) друзів {a['revives']} · найдальший кіл {a['longest']:.0f} м") if a["rounds"] else ""
    e.add_field(name="За весь час", value=pubg_line(a) + extra, inline=False)
    rc = pubg_recent(inter.guild_id, user.id)
    if rc:
        e.add_field(name=f"🎯 Останні {plural(rc['n'], 'матч', 'матчі', 'матчів')} — середнє місце {pubg_avg(rc['avg_place'])}",
                    inline=False,
                    value=f"{pubg_places_line(rc['places'])}\n"
                          f"K/D **{rc['kd']:.2f}** · шкода **{rc['damage']:.0f}** · виживання **{fmt_mmss(rc['survived'])}**"
                          f" · топ-10 {rc['top10']} з {rc['n']}")
        if rc["mates"]:
            e.add_field(name="👥 Недавні напарники", inline=False, value="\n".join(
                (f"<@{u}> ({discord.utils.escape_markdown(nm)})" if u else discord.utils.escape_markdown(nm))
                + f" — {plural(c, 'матч', 'матчі', 'матчів')}" for nm, c, u in rc["mates"][:3]))
    if pubg.KEY:
        try:
            async with httpx.AsyncClient() as client:
                rk = await pubg.ranked(links[0]["account_id"], client)
            if rk:
                e.add_field(name="🏅 Рейтинг сезону", inline=False,
                            value=f"**{rk['tier']}** · {rk['points']} очок · {plural(rk['rounds'], 'матч', 'матчі', 'матчів')}, "
                                  f"🍗 {rk['wins']} · KDA {rk['kda']:.2f}")
        except (httpx.HTTPError, pubg.PubgError):
            pass
    await inter.followup.send(embed=e, ephemeral=True, **site(f"/u/{user.id}?p={period}", "🍗 Профіль на сайті"))


@pubg_group.command(name="top", description="PUBG: хто більше грав, у кого більше перемог і кращий K/D")
@app_commands.describe(period="За який час")
@app_commands.choices(period=PERIODS)
async def pubg_top(inter: discord.Interaction, period: int = 7):
    now = now_ts()
    rk = pubg_ranking(inter.guild_id, since_for(period, now), now)
    e = discord.Embed(color=0xF2A900, title=f"🍗 PUBG — топ {PERIOD_NAME.get(period, '')}")
    if not rk:
        e.description = NO_PUBG if not pubg.KEY else "За цей період ніхто не грав (бот рахує матчі від прив'язки)."
    else:
        e.description = "\n".join(f"{MEDALS[i] if i < 3 else f'`{i + 1}.`'} <@{u}> — {pubg_line(s)}" for i, (u, s) in enumerate(rk[:10]))
    await inter.response.send_message(embed=e, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
                                      **site(f"/pubg?p={period}", "🍗 PUBG на сайті"))


# ─── Counter-Strike 2 (Steam + FACEIT) ──────────────────────────────────────

async def cs_snapshot(client: httpx.AsyncClient, ids: list[str]) -> None:
    now = now_ts()
    for sid in ids:
        try:
            st = await cs.steam_stats(sid, client)
        except httpx.HTTPError as e:
            log.warning("cs steam stats failed: %s", e)
            st = None
        if st:
            last = db.q("SELECT matches, kills FROM cs_snap WHERE steam_id=? ORDER BY ts DESC LIMIT 1", (sid,))
            if not last or (last[0]["matches"], last[0]["kills"]) != (st["matches"], st["kills"]):
                db.x("INSERT OR REPLACE INTO cs_snap VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (sid, now, *(st[f] for f in cs.STEAM_FIELDS)))
        if not cs.FACEIT_KEY:
            continue
        try:
            f = await cs.faceit(sid, client)
        except (httpx.HTTPError, cs.CsError) as e:
            log.warning("faceit failed: %s", e)
            continue
        if f:
            last = db.q("SELECT matches, elo FROM faceit_snap WHERE steam_id=? ORDER BY ts DESC LIMIT 1", (sid,))
            if not last or (last[0]["matches"], last[0]["elo"]) != (f["matches"], f["elo"]):
                db.x("INSERT OR REPLACE INTO faceit_snap VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (sid, now, f["player_id"], f["nickname"], f["elo"], f["level"], f["matches"], f["wins"], f["kd"], f["hs"]))


@tasks.loop(minutes=30)
async def cs_poll():
    if not steam.KEY:
        return
    ids = sorted({r["steam_id"] for r in db.q("SELECT steam_id FROM steam_links")})
    if ids:
        async with httpx.AsyncClient() as client:
            await cs_snapshot(client, ids)


@cs_poll.before_loop
async def _cs_wait():
    await bot.wait_until_ready()


def cs_period(gid: int, uid: int, since: int, now: int) -> dict | None:
    """Steam-лічильники CS за період і за весь час + FACEIT (ELO зараз і зміна за період)."""
    ids = [r["steam_id"] for r in steam_links_of(gid, uid)]
    out = counter_period("cs_snap", "steam_id", ids, cs.STEAM_FIELDS, since, now) or {}
    fc = None
    for sid in ids:
        cur = snap_at("faceit_snap", "steam_id", sid, now)
        if not cur or (fc and fc["elo"] >= cur["elo"]):
            continue
        base = snap_at("faceit_snap", "steam_id", sid, since) if since else None
        if since and not base:
            base = db.q("SELECT * FROM faceit_snap WHERE steam_id=? ORDER BY ts LIMIT 1", (sid,))[0]
        fc = {**dict(cur), "d_elo": cur["elo"] - base["elo"] if base else 0,
              "d_matches": cur["matches"] - base["matches"] if base else cur["matches"],
              "d_wins": cur["wins"] - base["wins"] if base else cur["wins"]}
    if fc:
        out["faceit"] = fc
    return out or None


def cs_line(s: dict) -> str:
    n = s["matches"]
    if not n and not s["kills"]:
        return "матчів не було"
    return (f"**{plural(n, 'матч', 'матчі', 'матчів')}** · {s['matches_won'] * 100 / max(n, 1):.0f}% перемог · "
            f"K/D {s['kills'] / max(s['deaths'], 1):.2f} · HS {s['headshots'] * 100 / max(s['kills'], 1):.0f}% · MVP {s['mvps']}")


def faceit_line(f: dict, period: bool = False) -> str:
    lvl = cs.LEVEL_EMOJI.get(f["level"], "")
    d = f["d_elo"]
    delta = (f" ({'+' if d >= 0 else ''}{d} за період)" if period and (d or f["d_matches"]) else "")
    return (f"{lvl} **{f['elo']} ELO**, рівень {f['level']}{delta} · {plural(f['matches'], 'матч', 'матчі', 'матчів')}, "
            f"{f['wins'] * 100 / max(f['matches'], 1):.0f}% перемог · K/D {f['kd']:.2f} · HS {f['hs']}%")


def cs_ranking(gid: int, since: int, now: int) -> list[tuple[int, dict]]:
    out = []
    for uid in {r["user_id"] for r in db.q("SELECT user_id FROM steam_links WHERE guild_id=?", (gid,))}:
        s = cs_period(gid, uid, since, now)
        if s and (s.get("p", {}).get("matches", 0) > 0 or (s.get("faceit") or {}).get("d_matches", 0) > 0):
            out.append((uid, s))
    return sorted(out, key=lambda x: -(x[1].get("p", {}).get("matches", 0) + (x[1].get("faceit") or {}).get("d_matches", 0)))


cs_group = app_commands.Group(name="cs", description="Counter-Strike 2: статистика зі Steam і FACEIT", guild_only=True)


@cs_group.command(name="stats", description="CS2: матчі, K/D, хедшоти зі Steam і ELO з FACEIT")
@app_commands.describe(user="Чия статистика (за замовчуванням — твоя)", period="За який час")
@app_commands.choices(period=PERIODS)
async def cs_stats(inter: discord.Interaction, user: discord.Member | None = None, period: int = 7):
    user = user or inter.user
    if not steam_links_of(inter.guild_id, user.id):
        return await inter.response.send_message(
            f"У {user.mention} не прив'язаний Steam — CS2 і FACEIT бот бере звідти: `/steam link посилання @людина`.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    now = now_ts()
    s = cs_period(inter.guild_id, user.id, since_for(period, now), now)
    e = discord.Embed(color=0xDE9B35, title=f"💣 {user.display_name} — Counter-Strike 2")
    if not s:
        e.description = ("Поки нічого: у Steam закрита «Інформація про ігри» або CS ще немає, а FACEIT не знайдено. "
                         "Бот перевіряє раз на 30 хв.")
        return await inter.response.send_message(embed=e, ephemeral=True)
    if "p" in s:
        if period:
            e.add_field(name="Steam · " + _period_title(period, s["partial"]), value=cs_line(s["p"]), inline=False)
        e.add_field(name="Steam · за весь час", value=cs_line(s["all"]), inline=False)
    f = s.get("faceit")
    if f:
        e.add_field(name=f"FACEIT · {discord.utils.escape_markdown(f['nickname'])}", value=faceit_line(f, bool(period)), inline=False)
        e.url = cs.faceit_url(f["nickname"])
    elif not cs.FACEIT_KEY:
        e.set_footer(text="FACEIT ще не підключений (FACEIT_API_KEY)")
    await inter.response.send_message(embed=e, ephemeral=True, **site(f"/u/{user.id}?p={period}", "💣 Профіль на сайті"))


@cs_group.command(name="top", description="CS2: хто більше грав, найкращий K/D і рейтинг FACEIT")
@app_commands.describe(period="За який час")
@app_commands.choices(period=PERIODS)
async def cs_top(inter: discord.Interaction, period: int = 7):
    now = now_ts()
    since = since_for(period, now)
    e = discord.Embed(color=0xDE9B35, title=f"💣 CS2 — топ {PERIOD_NAME.get(period, '')}")
    rk = cs_ranking(inter.guild_id, since, now)
    lines = []
    for i, (u, s) in enumerate(rk[:10]):
        parts = [cs_line(s["p"])] if s.get("p", {}).get("matches") else []
        f = s.get("faceit")
        if f and f["d_matches"]:
            parts.append(f"FACEIT: {plural(f['d_matches'], 'матч', 'матчі', 'матчів')}, "
                         f"{'+' if f['d_elo'] >= 0 else ''}{f['d_elo']} ELO")
        lines.append(f"{MEDALS[i] if i < 3 else f'`{i + 1}.`'} <@{u}> — " + " · ".join(parts))
    e.description = "\n".join(lines) if lines else "За цей період ніхто не грав (бот рахує від прив'язки Steam)."
    elo = []
    for uid in {r["user_id"] for r in db.q("SELECT user_id FROM steam_links WHERE guild_id=?", (inter.guild_id,))}:
        f = (cs_period(inter.guild_id, uid, since, now) or {}).get("faceit")
        if f:
            elo.append((uid, f))
    if elo:
        elo.sort(key=lambda x: -x[1]["elo"])
        e.add_field(name="🏆 FACEIT ELO", inline=False, value="\n".join(
            f"{MEDALS[i] if i < 3 else f'`{i + 1}.`'} <@{u}> — {cs.LEVEL_EMOJI.get(f['level'], '')} **{f['elo']}** "
            f"(рівень {f['level']})" for i, (u, f) in enumerate(elo[:10])))
    await inter.response.send_message(embed=e, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
                                      **site(f"/cs?p={period}", "💣 CS2 на сайті"))


# ─── Безкоштовні ігри (Epic Games Store, Steam) ─────────────────────────────

FREE_EVERY = 3 * 3600
FREE_ON = os.getenv("FREE_GAMES", "1") != "0"


def free_embed(games: list[dict], title: str) -> discord.Embed:
    e = discord.Embed(color=0x2ECC71, title=title)
    for g in games[:10]:
        when_ = (f"до <t:{g['end']}:f> (<t:{g['end']}:R>)" if g["now"] and g["end"]
                 else f"з <t:{g['start']}:f>" if g["start"] else "поки триває роздача")
        platform = f" · {discord.utils.escape_markdown(g['platforms'][:80])}" if g.get("platforms") else ""
        link = f"[{g['store']}]({g['url']})" if len(g['url']) <= 200 else g['store']
        e.add_field(name=f"{'🟢' if g['now'] else '⏳'} {g['title']}"[:180], inline=False,
                    value=f"{link}{platform} · {when_}")
    img = next((g["image"] for g in games if g["now"] and g.get("image")), None)
    if img:
        e.set_image(url=img)
    e.set_footer(text="Перевір умови та доступність у своєму регіоні · /freegames")
    return e


FREE_PER_MSG = 10       # скільки ігор в одному повідомленні (free_embed показує не більше 10)
FREE_MSGS_MAX = 3       # скільки повідомлень за один цикл: решта піде в наступному (не заливаємо канал при скиданні стану)


async def free_send(channel, fresh: list[dict], posted: dict, now: int) -> int:
    """Надіслати нові безкоштовні ігри пачками й позначити опублікованими лише те, що реально відправлено.
    Збій — зупиняємось: решта (і невдала пачка) піде в наступному циклі. Повертає кількість позначених ігор."""
    done = 0
    for i in range(0, min(len(fresh), FREE_PER_MSG * FREE_MSGS_MAX), FREE_PER_MSG):
        chunk = fresh[i:i + FREE_PER_MSG]
        try:
            await channel.send(embed=free_embed(chunk, "🎁 Роздають безкоштовно"),
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            log.warning("free games send failed: %s", e)
            break
        for g in chunk:
            posted[g["id"]] = now
        done += len(chunk)
    return done


@tasks.loop(seconds=FREE_EVERY)
async def free_poll():
    if not FREE_ON:
        return
    async with httpx.AsyncClient() as client:
        games, errors = await freegames.all_free(client)
    if errors:
        log.warning("free games: %s", ", ".join(errors))
    now = now_ts()
    old_posted = json.loads(db.meta("free_posted") or "{}")
    for guild in bot.guilds:
        key = f"free_posted:{guild.id}"
        saved = db.meta(key)
        posted = json.loads(saved) if saved is not None else old_posted.copy()
        fresh = [g for g in games if g["now"] and g["id"] not in posted]
        if fresh:
            s = db.settings(guild.id)
            channel = next((ch for ch in (bot.get_channel(i) for i in ((s["free_channel"], s["summary_channel"], s["log_channel"]) if s else ()) if i)
                            if ch), None)       # канал видалили → падаємо на підсумки/журнал, а не губимо роздачу
            if not channel:
                continue
            try:
                await free_send(channel, fresh, posted, now)
            finally:       # навіть якщо збій не HTTPException (мережа, таймаут): вже надіслане не повторюємо через 3 год
                db.set_meta(key, json.dumps({k: v for k, v in posted.items() if now - v < 90 * DAY}))
            continue
        posted = {k: v for k, v in posted.items() if now - v < 90 * DAY}
        db.set_meta(key, json.dumps(posted))


@free_poll.before_loop
async def _free_wait():
    await bot.wait_until_ready()


@bot.tree.command(name="freegames", description="Які ігри зараз роздають безкоштовно")
@app_commands.guild_only()
async def freegames_cmd(inter: discord.Interaction):
    await inter.response.defer(ephemeral=True)
    async with httpx.AsyncClient() as client:
        games, errors = await freegames.all_free(client)
    games.sort(key=lambda g: (not g["now"], g["start"] or 0))
    if not games:
        text = "Зараз нічого не роздають." + (f" (не відповіли: {', '.join(errors)})" if errors else "")
        return await inter.followup.send(text, ephemeral=True)
    pages = [free_embed(games[i:i + 10], "🎁 Безкоштовні ігри") for i in range(0, len(games), 10)]
    if errors:
        pages[0].description = f"-# Не вдалося перевірити: {', '.join(errors)}"
    # Discord дозволяє до 10 embed на повідомлення та до 6000 символів у них сумарно.
    # Надсилаємо кожну сторінку окремо, щоб довгі назви не перевищили загальний ліміт.
    for page in pages:
        await inter.followup.send(embed=page, ephemeral=True)


MUSIC_BOT_IDS: set[int] = set()     # боти сервера (сайт заповнює зі списку учасників); їхні «відтворення» — це пастка «10й», а не музика
MUSIC_SKIP_URL = "SXzesmRa8y0"       # «Страшный крик звук» із пастки «10й» (TRAP_SONG в adminbot) — у статистику не йде


def music_q(sql: str, params=()) -> list[sqlite3.Row]:
    """Читання бази музичного бота (лише читання; немає бази — порожньо).
    Із статистики прибрано: відтворення від ботів (пастка «10й» вмикає музику від імені YTBMSC) і крик із пастки."""
    if not os.path.exists(MUSIC_DB):
        return []
    ids = set(MUSIC_BOT_IDS)
    try:
        ids |= {m.id for g in bot.guilds for m in g.members if m.bot}
    except Exception:  # noqa: BLE001 — у процесі сайту бот не запущений
        pass
    cond = "url NOT LIKE ?" + (" AND user_id NOT IN (" + ",".join("?" * len(ids)) + ")" if ids else "")
    n = len(re.findall(r"\bFROM plays\b", sql))
    if n:
        sql = re.sub(r"\bFROM plays\b", f"FROM (SELECT * FROM plays WHERE {cond}) AS plays", sql)
        params = (f"%{MUSIC_SKIP_URL}%", *sorted(ids)) * n + tuple(params)
    try:
        c = sqlite3.connect(f"file:{MUSIC_DB}?mode=ro", uri=True, timeout=3)
        c.row_factory = sqlite3.Row
        try:
            return c.execute(sql, params).fetchall()
        finally:
            c.close()
    except sqlite3.Error as e:
        log.warning("music db: %s", e)
        return []


def music_plays_by_user(gid: int, since: int, now: int) -> dict[int, int]:
    return {r[0]: r[1] for r in music_q(
        "SELECT user_id, COUNT(*) FROM plays WHERE guild_id=? AND started>=? AND started<=? GROUP BY user_id",
        (gid, since, now))}


def clean_md(text: str, limit: int = 60) -> str:
    text = (text or "").replace("[", "(").replace("]", ")").replace("*", "").replace("`", "'").replace("_", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


music_group = app_commands.Group(name="music", description="Статистика музичного бота", guild_only=True)


@music_group.command(name="top", description="Найпопулярніші треки й виконавці")
@app_commands.describe(period="За який час")
@app_commands.choices(period=MUSIC_PERIODS)
async def music_top(inter: discord.Interaction, period: int = 30):
    gid, now = inter.guild_id, now_ts()
    since = since_for(period, now)
    p = (gid, since)
    tracks = music_q("SELECT title, url, COUNT(*) n FROM plays WHERE guild_id=? AND started>=?"
                     " GROUP BY url ORDER BY n DESC, MAX(started) DESC LIMIT 10", p)
    artists = music_q("SELECT uploader, COUNT(*) n FROM plays WHERE guild_id=? AND started>=? AND uploader != ''"
                      " GROUP BY uploader ORDER BY n DESC LIMIT 5", p)
    total = music_q("SELECT COUNT(*), COALESCE(SUM(played), 0), COALESCE(SUM(skipped), 0)"
                    " FROM plays WHERE guild_id=? AND started>=?", p)
    e = discord.Embed(color=ACCENT, title=f"🎵 Музика {PERIOD_NAME.get(period, '')}")
    if not tracks:
        e.description = "Музичний бот ще нічого не грав (або дані ще не збираються)."
        return await inter.response.send_message(embed=e)
    n, played, skipped = total[0]
    e.description = (f"**{plural(n, 'трек', 'треки', 'треків')}** · **{fmt_dur(played)}** музики · "
                     f"скіпнуто {skipped}")
    joke = fun.time_joke(played, "music")
    if joke:
        e.description += f"\n> {joke}"
    e.add_field(name="🔥 Треки", inline=False, value="\n".join(
        f"`{i:>2}.` [{clean_md(r['title'])}]({r['url']}) · ×{r['n']}" for i, r in enumerate(tracks, 1))[:1024])
    if artists:
        e.add_field(name="🎤 Виконавці / канали", inline=False, value="\n".join(
            f"{clean_md(r['uploader'], 40)} · ×{r['n']}" for r in artists))
    await inter.response.send_message(embed=e, allowed_mentions=discord.AllowedMentions.none(), **site("/music", "🎵 Музика на сайті"))


@music_group.command(name="dj", description="Хто головний діджей сервера")
@app_commands.describe(period="За який час")
@app_commands.choices(period=MUSIC_PERIODS)
async def music_dj(inter: discord.Interaction, period: int = 30):
    gid, now = inter.guild_id, now_ts()
    since = since_for(period, now)
    rows = music_q("SELECT user_id, COUNT(*) n, COALESCE(SUM(played), 0) t, COALESCE(SUM(skipped), 0) s"
                   " FROM plays WHERE guild_id=? AND started>=? GROUP BY user_id ORDER BY n DESC LIMIT 10", (gid, since))
    e = discord.Embed(color=ACCENT, title=f"🎧 Діджеї {PERIOD_NAME.get(period, '')}")
    if not rows:
        e.description = "Ще ніхто нічого не вмикав."
    else:
        medals = ["🥇", "🥈", "🥉"] + [f"`{i}.`" for i in range(4, 11)]
        e.description = "\n".join(
            f"{medals[i]} <@{r['user_id']}> — {plural(r['n'], 'трек', 'треки', 'треків')} · {fmt_dur(r['t'])}"
            + (f" · скіпнули {r['s']}" if r["s"] else "")
            for i, r in enumerate(rows))
        e.set_footer(text="«скіпнули» — скільки його треків вимкнули до кінця")
    await inter.response.send_message(embed=e, allowed_mentions=discord.AllowedMentions.none(), **site("/music", "🎵 Музика на сайті"))


# ─── /vs і /wrapped ─────────────────────────────────────────────────────────

VS_CATS = [   # (назва, значення, формат) — більше = перемога
    ("⏱️ Час у войсі", lambda s: s["w"].total, fmt_dur),
    ("🚪 Заходів", lambda s: s["w"].visits, str),
    ("🏃 Найдовша сесія", lambda s: s["w"].longest, fmt_dur),
    ("🦇 Нічні посиденьки", lambda s: s["w"].night, fmt_dur),
    ("🐓 Ранкові посиденьки", lambda s: s["w"].morning, fmt_dur),
    ("🥔 Частка часу в муті", lambda s: s["w"].muted / s["w"].total if s["w"].total else 0,
     lambda v: f"{round(v * 100)}%"),
    ("📺 Стрім", lambda s: s["w"].stream, fmt_dur),
    ("🍯 Різних людей поруч", lambda s: len(s["w"].friends), str),
    ("🧟 Онлайн у Discord", lambda s: s["w"].online, fmt_dur),
    ("🎧 Поставлено треків", lambda s: s["w"].tracks, str),
    ("🔥 Стрік зараз", lambda s: s["streak"], lambda v: plural(v, "день", "дні", "днів")),
    ("🏅 Досягнень", lambda s: s["ach"], str),
]


def vs_verdict(diff: int, loser: str) -> str:
    if diff == 0:
        return "Нічия. Ви однаково дивні 🤝"
    if diff <= 2:
        return f"Перемога на зубах. {loser}, реванш наступного тижня?"
    if diff <= 4:
        return f"Впевнена перемога. {loser}, час підтягуватись 💪"
    return f"Розгром. {loser}, можеш іти торкатись трави 🌱"


@bot.tree.command(name="vs", description="Дуель статистики: ти проти когось (або двоє інших)")
@app_commands.describe(opponent="Суперник", other="Замість тебе — ще одна людина",
                       period="За який час (за замовчуванням — місяць)")
@app_commands.choices(period=PERIODS)
@app_commands.guild_only()
async def vs_cmd(inter: discord.Interaction, opponent: discord.Member, other: discord.Member | None = None,
                 period: int = 30):
    a, b = (other or inter.user), opponent
    if a.id == b.id:
        return await inter.response.send_message("Дуель із самим собою? Ти й так перемагаєш 🙃", ephemeral=True)
    now = now_ts()
    data = week_data(inter.guild, now, period or 3650)
    sa = {"w": data.get(a.id, Week()), "streak": user_streak(inter.guild_id, a.id)[0], "ach": len(earned(inter.guild_id, a.id))}
    sb = {"w": data.get(b.id, Week()), "streak": user_streak(inter.guild_id, b.id)[0], "ach": len(earned(inter.guild_id, b.id))}
    score_a = score_b = 0
    lines = []
    for name, get, fmt in VS_CATS:
        va, vb = get(sa), get(sb)
        if not va and not vb:
            continue
        if fmt(va) == fmt(vb):  # 25% проти 25% — нічия, навіть якщо сирі числа трохи різні
            mark = f"{fmt(va)} · {fmt(vb)} 🤝"
        elif va > vb:
            score_a += 1
            mark = f"👑 **{fmt(va)}** · {fmt(vb)}"
        elif vb > va:
            score_b += 1
            mark = f"{fmt(va)} · **{fmt(vb)}** 👑"
        else:
            mark = f"{fmt(va)} · {fmt(vb)} 🤝"
        lines.append(f"{name}\n{mark}")
    e = discord.Embed(color=ACCENT, title=f"⚔️ {a.display_name} vs {b.display_name} · {PERIOD_NAME[period]}")
    if not lines:
        e.description = "Обидва ще не засвітились у войсі. Дуель скасовано 😴"
        return await inter.response.send_message(embed=e)
    e.description = f"-# ліворуч {a.mention}, праворуч {b.mention}\n\n" + "\n".join(lines)
    if score_a == score_b:
        result = f"🤝 **Нічия {score_a}:{score_b}**"
    else:
        win, lose = (a, b) if score_a > score_b else (b, a)
        result = f"🏆 **{max(score_a, score_b)}:{min(score_a, score_b)} — перемагає {win.mention}**"
    e.add_field(name="Рахунок", inline=False, value=(
        f"{result}\n-# {vs_verdict(abs(score_a - score_b), (b if score_a > score_b else a).display_name)}"))
    await inter.response.send_message(embed=e, allowed_mentions=discord.AllowedMentions.none())


WRAP_PERIODS = [
    app_commands.Choice(name="місяць", value=30),
    app_commands.Choice(name="рік", value=365),
    app_commands.Choice(name="весь час", value=0),
]
WRAP_COLORS = [0xFF4D6D, 0xF39C12, 0x2ECC71, 0x3498DB, 0x9B59B6, 0x1ABC9C, 0xE67E22, 0x5865F2]


def archetype(w: Week) -> RoleDef:
    by_key = {d.key: d for d in ROLE_DEFS}
    t = max(w.total, 1)
    if w.night / t >= 0.25:
        return by_key["vampire"]
    if w.morning / t >= 0.25:
        return by_key["petushok"]
    if w.muted / t >= 0.5:
        return by_key["potato"]
    if w.stream / t >= 0.2:
        return by_key["monitor"]
    if w.visits >= 10 and w.total / w.visits < 300:
        return by_key["ghost"]
    if w.switches > w.visits:
        return by_key["squirrel"]
    if len(w.friends) >= 5:
        return by_key["sticky"]
    return by_key["sofa"]


@bot.tree.command(name="wrapped", description="Твій підсумок у стилі Spotify Wrapped")
@app_commands.describe(user="Чий підсумок (за замовчуванням — твій)", period="За який час")
@app_commands.choices(period=WRAP_PERIODS)
@app_commands.guild_only()
async def wrapped_cmd(inter: discord.Interaction, user: discord.Member | None = None, period: int = 30):
    user = user or inter.user
    g, gid, now = inter.guild, inter.guild_id, now_ts()
    since = since_for(period, now)
    label = {30: "місяця", 365: "року", 0: "за весь час"}[period]
    rows = session_rows(gid, since, now, user.id)
    if not rows:
        return await inter.response.send_message(
            f"🎁 У {user.display_name} ще немає історії у войсі {PERIOD_NAME.get(period, '')} — нема що загортати.",
            allowed_mentions=discord.AllowedMentions.none())
    w = week_data(g, now, period or 3650).get(user.id, Week())
    total = sum(clip(r, since, now) for r in rows)
    span = now - max(since, min(r["start"] for r in rows))
    slides: list[tuple[str, str]] = []
    wrap_used: set = set()

    slides.append((f"🎁 {user.display_name} · Wrapped {label}", (
        f"Твій час у войсі — **{fmt_dur(total)}**.\n"
        f"{fun.time_joke(total, 'total', wrap_used)}\n{fun.time_joke(total, 'total', wrap_used)}\n"
        f"Або **{round(total * 100 / max(span, 1))}%** усього часу відтоді, як бот тебе помітив.\n"
        f"-# {plural(w.visits or len(rows), 'захід', 'заходи', 'заходів')} у войс")))

    days = per_day(rows, since, now)
    hours, wdays = spread(rows, since, now)
    best_day, best_secs = max(days.items(), key=lambda kv: kv[1])
    h = max(range(24), key=hours.__getitem__)
    slides.append(("🗓️ Коли ти живеш", (
        f"Найактивніший день — **{best_day.strftime('%d.%m.%Y')}**: {fmt_dur(best_secs)} у войсі.\n"
        f"Улюблений день тижня — **{WEEKDAYS[max(range(7), key=wdays.__getitem__)]}**, "
        f"пікова година — **{h:02d}:00**.")))

    pairs = overlaps(session_rows(gid, since, now), since, now)
    mine = sorted(((b if a == user.id else a, t) for (a, b), t in pairs.items() if user.id in (a, b)),
                  key=lambda kv: kv[1], reverse=True)[:3]
    if mine:
        rest = "\n".join(f"{i}. <@{u}> — {fmt_dur(t)}" for i, (u, t) in enumerate(mine[1:], 2))
        slides.append(("🤝 Твої люди", (
            f"Найбільше часу у войсі разом із <@{mine[0][0]}> — **{fmt_dur(mine[0][1])}**." + (f"\n{rest}" if rest else ""))))

    by_ch: dict[int, int] = {}
    for r in rows:
        by_ch[r["channel_id"]] = by_ch.get(r["channel_id"], 0) + clip(r, since, now)
    ch, ch_t = max(by_ch.items(), key=lambda kv: kv[1])
    slides.append(("📍 Твоє місце", (
        f"Улюблений канал — <#{ch}>: **{round(ch_t * 100 / max(total, 1))}%** твого часу.\n"
        f"-# каналів за цей час: {len(by_ch)}")))

    joins = db.q("SELECT ts FROM events WHERE guild_id=? AND user_id=? AND kind='join' AND ts>=?", (gid, user.id, since))
    if joins:
        def lateness(ts: int) -> int:  # хвилин після 05:00 — що більше, то «пізніше»
            d = dt.datetime.fromtimestamp(ts, TZ)
            return (d.hour * 60 + d.minute - 300) % 1440
        late = max((j["ts"] for j in joins), key=lateness)
        ld = dt.datetime.fromtimestamp(late, TZ)
        slides.append(("🌙 Найпізніший захід", f"**{ld.strftime('%H:%M')}**, {ld.strftime('%d.%m')}. Спати? Не чули."))

    arch = archetype(w)
    slides.append(("🎭 Твій архетип", f"**{arch.name}**\n-# {arch.joke}"))

    got = [ach_label(ACH_BY_KEY[r["key"]]) for r in db.q(
        "SELECT key FROM achievements WHERE guild_id=? AND user_id=? AND ts>=? AND fake=0 ORDER BY ts", (gid, user.id, since))
        if r["key"] in ACH_BY_KEY]
    if got:
        slides.append(("🏅 Досягнення", f"Отримано **{len(got)}**: " + " · ".join(got)))

    mus = music_q("SELECT title, url, uploader FROM plays WHERE guild_id=? AND user_id=? AND started>=?", (gid, user.id, since))
    if mus:
        cnt: dict[str, list] = {}
        for m in mus:
            cnt.setdefault(m["url"], [m["title"], 0])[1] += 1
        url, (title, n) = max(cnt.items(), key=lambda kv: kv[1][1])
        slides.append(("🎧 Твоя музика", (
            f"Треків від тебе: **{len(mus)}**.\n"
            f"Трек {label} — [{clean_md(title)}]({url}) (×{n}).")))

    embeds = []
    for i, (title, text) in enumerate(slides[:10]):
        e = discord.Embed(color=WRAP_COLORS[i % len(WRAP_COLORS)], title=title, description=text)
        if i == 0:
            e.set_thumbnail(url=user.display_avatar.url)
        embeds.append(e)
    await inter.response.send_message(embeds=embeds, allowed_mentions=discord.AllowedMentions.none())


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
    f"• {SUMMARY_WHEN.capitalize()} (Київ) — **тижневий підсумок**: топ, пікова година, модерація.\n"
    "• Поки бот вимкнений — нічого не рахується. Історії до появи бота на сервері немає."
)
HELP_STATS = (
    "### 📊 Статистика · 🔒 потрібен доступ\n"
    "`/stats [@людина]` — графік по днях, загальний час, заходи, найдовша сесія, улюблені канали, % з вимкненим мікро, "
    "стріми, що з людиною робили модератори і що робила вона\n"
    "`/top` — хто найбільше сидить\n"
    "`/online` — хто зараз у голосових і з якого часу\n"
    "`/forecast` — 🔮 о котрій сьогодні найімовірніше будуть люди\n"
    "`/history [@людина] [кількість]` — останні події\n"
    "`/activity [@людина]` — графік: у які години й дні тижня найактивніше\n"
    "`/moderation` — хто кого викидав, перекидав, глушив\n"
    "`/summary` — підсумок по серверу (як щотижневий)\n"
    "-# Графіки показують `/stats`, `/activity`, `/summary`. "
    "У більшості команд можна вибрати період: 24 години · тиждень · місяць · весь час."
)
HELP_SETUP = (
    "### 🔧 Налаштування · потрібне право «Керувати сервером»\n"
    "`/setup log-channel [#канал]` — куди писати журнал; без каналу бот створить закритий **#voice-logs**\n"
    "`/setup role-add @роль` — дати ролі доступ до статистики (і бот відкриє їй журнал)\n"
    "`/setup role-remove @роль` — забрати доступ\n"
    "`/setup summary-channel [#канал]` — публічний канал для підсумку, ролей і досягнень; без каналу бот створить **#статистика**\n"
    "`/setup achievements-channel [#канал]` — досягнення й рекорди окремо; без каналу бот створить **#досягнення**\n"
    "`/setup statham-channel [#канал]` — канал для `/statham`; `/setup statham-photo` — додати фото для мемів; "
    "`/setup statham-quote @людина текст` — особисті цитати саме для неї\n"
    "`/setup show` — поточні налаштування й чи вистачає ботові прав"
)
HELP_ROLES = (
    "### 🎭 Ролі тижня\n"
    f"{SUMMARY_EVERY.capitalize()} бот дивиться на останні 7 днів і роздає {plural(len(ROLE_DEFS), 'роль', 'ролі', 'ролей')} лідерам: 🛋️ Диван Войсович, 🪖 Танкіст тижня, "
    "🦇 Вампір без пульсу, 🐓 Пєтушок, 🥔 Мовчазна картопля, 🩴 Тапок правосуддя та інші. "
    "Одна роль — одна людина, але в людини може бути кілька ролей.\n"
    "`/roles list` — хто що носить і за що · `/roles optout` — не брати участь\n"
    "`/roles enable` · `/roles disable` — для адмінів · `/roles refresh` 🔒 — перерахувати ролі зараз"
)
HELP_ACH = (
    "### 🏅 Досягнення · 🔥 стріки · 🏆 рекорди · ⭐ рівні\n"
    f"Усього {len(ACHIEVEMENTS)} досягнень, зокрема приховані. "
    f"💎 Платина — за {len(legend_keys())} досягнень поза категоріями Steam, «Кінозал» і «Ганьба». Рівень росте від часу у войсі. "
    "Стрік — скільки днів поспіль ти проводиш у войсі хоча б хвилину. Бот оголошує нові рекорди сервера.\n"
    "`/achievements [@людина]` · `/records` — бачать усі"
)
HELP_FUN = (
    "### 🎉 Для всіх (крім 🔒)\n"
    f"`/leaderboard` — топ-3 по кожному показнику з приколами ({SUMMARY_EVERY} — сам)\n"
    "`/vs @людина` — дуель по 12 категоріях із вердиктом\n"
    "`/wrapped [@людина]` — твій підсумок місяця / року у слайдах\n"
    "`/music top` · `/music dj` — що найчастіше грало і хто ставить найбільше\n"
    "`/steam link` — прив'язати Steam (можна кілька, адмін — і за інших); `/steam games` 🔒 · `/steam top` 🔒 — у що грають\n"
    "`/whatplay [@люди]` 🔒 — що зіграти разом: спільні кооп- і PvP-ігри (без людей — усі з твого войсу)\n"
    "`/wot link нік` — прив'язати World of Tanks; `/wot stats` 🔒 · `/wot top` 🔒 — бої, вінрейт, шкода, улюблені танки\n"
    "`/pubg link нік` — прив'язати PUBG; `/pubg stats` · `/pubg top` — матчі, перемоги, K/D, рейтинг сезону\n"
    "`/cs stats` · `/cs top` — CS2 зі Steam (K/D, HS, матчі) і FACEIT (ELO, рівень) — береться з прив'язаного Steam\n"
    "`/freegames` — що зараз роздають безкоштовно в Epic Games і Steam (нові роздачі бот постить сам)\n"
    "`/statham [@людина]` — підбадьорити мемною мудрістю від (не) Джейсона Стейтема (у каналі #💪・стейтем)\n"
    "`/birthday set` — твій день народження: у цей день бот привітає, розкаже, хто ще народився цього дня "
    "і що тоді сталося; `/birthday list` — найближчі, `/birthday facts` — факти про будь-який день\n"
    "-# У тижневому підсумку — 💞 пара тижня."
)
HELP_ACCESS = (
    "-# 🔒 — лише для адмінів, людей з правом «Керувати сервером» і ролей з доступом (`/setup role-add`).\n"
    "-# Увесь канал бачить відповіді на `/leaderboard`, `/vs`, `/wrapped`, `/achievements`, `/records`, "
    "`/roles list`, `/music`, `/whatplay`, `/statham`, `/birthday`. Решту бачиш лише ти."
)


class MonHelpLayout(discord.ui.LayoutView):
    def __init__(self, sections: list[str]):
        super().__init__(timeout=None)
        items: list[discord.ui.Item] = []
        for text in sections:
            if items:
                items.append(discord.ui.Separator())
            items.append(discord.ui.TextDisplay(text))
        self.add_item(discord.ui.Container(*items, accent_color=ACCENT))


def monhelp_views() -> list[MonHelpLayout]:
    """Довідка не влазить в одне повідомлення (ліміт тексту 4000): ділимо між розділами."""
    pages: list[list[str]] = [[]]
    size = 0
    for section in (HELP_INTRO, HELP_WHAT, HELP_HOW, HELP_STATS, HELP_ROLES, HELP_ACH, HELP_FUN, HELP_SETUP,
                    HELP_ACCESS):
        for part in chunk_lines(section.split("\n"), LAYOUT_MAX):
            # 15 розділів — це 29 елементів із роздільниками; ліміт Discord — 40 на повідомлення
            if pages[-1] and (size + len(part) > LAYOUT_MAX or len(pages[-1]) >= 15):
                pages.append([])
                size = 0
            pages[-1].append(part)
            size += len(part)
    return [MonHelpLayout(p) for p in pages]


@bot.tree.command(name="monhelp", description="Що робить бот-монітор і як ним користуватись")
@app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
async def monhelp_cmd(inter: discord.Interaction):
    first, *rest = monhelp_views()
    await inter.response.send_message(view=first, ephemeral=True)
    for view in rest:
        await inter.followup.send(view=view, ephemeral=True)


# ─── Кіно ───────────────────────────────────────────────────────────────────
# Пошук на Толоці (Jackett) → qBittorrent у контейнері kino → кіно-воркер перепаковує у HLS → сайт.
# Додавати й дивитись може лише роль кіноклубу (або адмін). Місце обмежене KINO_LIMIT_GB.

KINO_SCHEMA = """
CREATE TABLE IF NOT EXISTS kino_items(
    id INTEGER PRIMARY KEY, guild_id INTEGER, hash TEXT, title TEXT, year INTEGER, kind TEXT,
    tmdb_id INTEGER, poster TEXT, overview TEXT, release TEXT, size INTEGER DEFAULT 0, files TEXT,
    added_by INTEGER, ts INTEGER, state TEXT, pct REAL DEFAULT 0, speed INTEGER DEFAULT 0, eta INTEGER DEFAULT 0,
    error TEXT, channel_id INTEGER, msg_id INTEGER, ready_ts INTEGER, last_watch INTEGER, meta TEXT,
    seeding INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS kino_items_guild ON kino_items(guild_id, state);
CREATE TABLE IF NOT EXISTS kino_login(
    token TEXT PRIMARY KEY, uid INTEGER, code TEXT, ts INTEGER, state TEXT, ip TEXT);
CREATE TABLE IF NOT EXISTS kino_watch(
    uid INTEGER, item_id INTEGER, n INTEGER, pos REAL, dur REAL, ts INTEGER,
    PRIMARY KEY(uid, item_id, n));
"""
db.c.executescript(KINO_SCHEMA)
for _col in ("kino_channel INTEGER", "kino_role INTEGER", "free_channel INTEGER"):
    try:
        db.c.execute(f"ALTER TABLE settings ADD COLUMN {_col}")
    except sqlite3.OperationalError:
        pass
kinorecs.init(db)
try:
    db.c.execute("ALTER TABLE kino_items ADD COLUMN pick TEXT")   # серіал із сайту/посилання: список серій на вибір
except sqlite3.OperationalError:
    pass
# src — сторінка роздачі на Толоці; voices — озвучки з її опису (JSON, по порядку доріжок);
# auto_new — самі докачувати нові серії з тієї ж сторінки; grp — один серіал з кількох торентів (оновлена роздача)
for _col in ("src TEXT", "voices TEXT", "auto_new INTEGER DEFAULT 0", "grp TEXT", "stage TEXT"):
    try:
        db.c.execute(f"ALTER TABLE kino_items ADD COLUMN {_col}")
    except sqlite3.OperationalError:
        pass

KINO_CHANNEL_NAME = "🎬кінозал"
KINO_ROLE_NAME = "🍿 Кіноклуб"
KINO_COLOR = 0xC6EF5F
KINO_MAX_GB = kino_engine.MAX_GB   # одна роздача не більша (env KINO_MAX_GB)
KINO_ACTIVE = kino_auto_state.BUSY_STATES
KINO_SHOWN: dict[int, tuple[float, float]] = {}   # id → (відсоток, коли востаннє оновили картку)
kino_qbit: kino.Qbit | None = None


def qbit() -> kino.Qbit:
    global kino_qbit
    if kino_qbit is None:
        kino_qbit = kino.Qbit()
    return kino_qbit


def kino_role(g: discord.Guild) -> discord.Role | None:
    s = db.settings(g.id)
    return g.get_role(s["kino_role"]) if s and s["kino_role"] else None


def kino_allowed(m: discord.Member) -> bool:
    if m.guild_permissions.manage_guild:
        return True
    r = kino_role(m.guild)
    return bool(r and r in m.roles)


def kino_item(iid: int) -> sqlite3.Row | None:
    r = db.q("SELECT * FROM kino_items WHERE id=?", (iid,))
    return r[0] if r else None


def kino_set(iid: int, **kw) -> None:
    db.x(f"UPDATE kino_items SET {', '.join(k + '=?' for k in kw)} WHERE id=?", (*kw.values(), iid))


def kino_new_eps(it: sqlite3.Row) -> str:
    """«S02E05, S02E06» для запису, який бот завів сам, коли на Толоці вийшли нові серії (grp ставить лише kino_auto_new)."""
    if it["kind"] != "series" or not it["grp"]:
        return ""
    try:
        files = json.loads(it["files"] or "[]")
    except ValueError:
        return ""
    eps = sorted({(f.get("season") or 1, f["episode"]) for f in files if isinstance(f, dict) and f.get("episode")})
    shown = [f"S{s_:02d}E{e_:02d}" for s_, e_ in eps]
    return ", ".join(shown[:6]) + (f" і ще {len(shown) - 6}" if len(shown) > 6 else "")


def kino_bar(p: float, n: int = 16) -> str:
    k = round(max(0.0, min(1.0, p)) * n)
    return "▰" * k + "▱" * (n - k)


def kino_embed(it: sqlite3.Row) -> discord.Embed:
    name = it["title"] + (f" ({it['year']})" if it["year"] else "")
    st = it["state"]
    e = discord.Embed(color=KINO_COLOR, title=("📺 " if it["kind"] == "series" else "🎬 ") + name)
    if it["poster"]:
        e.set_thumbnail(url=it["poster"])
    who = f"додав(-ла) <@{it['added_by']}>"
    size = kino.gb(it["size"]) if it["size"] else "?"
    if st in ("meta", "choosing"):
        e.description = f"⏳ Готую торент… · {who}"
    elif st == "downloading":
        if (it["speed"] or 0) < 0:                          # speed=-1 — торент на паузі в qBittorrent
            try:
                mine = (it["hash"] or "") in json.loads(db.meta("seed_paused") or "[]")
            except (ValueError, KeyError, IndexError):
                mine = False
            why = kino.PAUSE_TEXT[("hold" if db.meta("seed_hold") == "1" else "auto") if mine else "qbit"][0]   # ті самі тексти, що на сайті
            e.description = (f"⏸ **На паузі** · {who}\n`{kino_bar(it['pct'])}` **{it['pct'] * 100:.0f}%**\n"
                             f"-# {size} · {why}")
        else:
            left = f"лишилось {fmt_dur(it['eta'])}" if 0 < (it["eta"] or 0) < 8640000 else "час ще рахую…"
            e.description = (f"⬇️ **Качається** · {who}\n`{kino_bar(it['pct'])}` **{it['pct'] * 100:.0f}%**\n"
                             f"-# {size} · {(it['speed'] or 0) / 2**20:.1f} МБ/с · {left}".replace(".", ",", 1))
    elif st == "processing":
        phase = it["stage"]
        name = {"queued": "Очікує в черзі", "probing": "Перевіряю відео", "video": "Готую відео і звук",
                "subtitles": "Обробляю субтитри", "intro": "Шукаю заставки", "outro": "Шукаю кінцеві титри"}.get(phase, "Готую до перегляду")
        e.description = f"🔧 **{name}** · {who}"
        if phase != "queued":                               # у черзі ще нічого не рахується
            e.description += f"\n`{kino_bar(it['pct'] or 0)}` **{(it['pct'] or 0) * 100:.0f}%**"
        if (it["eta"] or 0) > 0:                            # 0 — воркер ще не знає (або він старий і не рахує)
            e.description += f"\n-# лишилось приблизно {fmt_dur(max(it['eta'], 60))}"
    elif st == "ready":
        e.description = f"✅ **Готово — можна дивитись!** · {who}\n-# {size}"
        if it["overview"]:
            e.add_field(name="Про що", value=it["overview"][:400], inline=False)
    elif st == "error":
        e.color = 0xFF8A7A
        e.description = f"❌ **Не вийшло:** {it['error'] or 'невідома помилка'}\n-# {who}"
    elif st == "removed":
        e.color = 0x9D978B
        e.description = "🗑️ Видалено (звільняли місце або видалили вручну)."
    fresh = kino_new_eps(it) if st in ("downloading", "processing", "ready") else ""
    if fresh and e.description:
        e.description += f"\n-# 🆕 Нові серії: {fresh}"
    if it["release"]:
        e.set_footer(text=it["release"][:200])
    return e


def kino_watch_view(it: sqlite3.Row) -> discord.ui.View | None:
    if it["state"] != "ready" or not WEB_URL.startswith("https://") or not os.getenv("KINO_SITE"):
        return None
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="▶️ Дивитись", url=f"{WEB_URL}/kino/{it['id']}"))
    return v


async def kino_refresh_msg(iid: int) -> None:
    it = kino_item(iid)
    if not it or not it["channel_id"] or not it["msg_id"]:
        return
    ch = bot.get_channel(it["channel_id"])
    if not ch:
        return
    try:
        msg = ch.get_partial_message(it["msg_id"])
        await msg.edit(embed=kino_embed(it), view=kino_watch_view(it))
    except discord.HTTPException as e:
        log.warning("kino msg edit %s: %s", iid, e)


async def kino_post(g: discord.Guild, iid: int) -> None:
    s = db.settings(g.id)
    ch = bot.get_channel(s["kino_channel"]) if s and s["kino_channel"] else None
    it = kino_item(iid)
    if not ch or not it:
        return
    msg = await ch.send(embed=kino_embed(it), allowed_mentions=discord.AllowedMentions.none())
    kino_set(iid, channel_id=ch.id, msg_id=msg.id)


async def kino_disk() -> int:
    async with httpx.AsyncClient() as c:
        d = await kino.worker("GET", "/disk", c)
    return d["downloads"] + d["library"]


async def kino_make_room(g: discord.Guild, need: int) -> None:
    """Перевірка місця. Самі нічого не видаляємо — kino.NoSpace з посиланням на вибір (/kino/space)."""
    await kino_engine.make_room(db, g.id, need)


async def kino_remove(iid: int, announce: bool = True) -> None:
    if not kino_item(iid):
        return
    await kino_engine.remove(db, iid)             # невдале прибирання файлів він запамʼятає й повторить
    if announce:
        await kino_refresh_msg(iid)


KINO_CLEAN: dict = {"task": None}


async def kino_clean_run() -> None:
    try:
        await kino_engine.cleanup_pending(db)
    except Exception:  # noqa: BLE001
        log.exception("kino cleanup")


def kino_abandon(iid: int, message: str) -> None:
    """Автоматичне завершення без видалення торента чи завантажених даних."""
    it = kino_item(iid)
    if not it:
        return
    kino_set(iid, state="error", error=message, auto_new=0, seeding=1 if it["hash"] else 0)


async def fetch_torrent(link: str) -> tuple[bytes | None, str | None]:
    """Посилання з Jackett → вміст .torrent (або magnet, якщо Jackett віддає перенаправлення на magnet)."""
    if link.startswith("magnet:"):
        return None, link
    async with httpx.AsyncClient(follow_redirects=False) as c:
        r = await c.get(link, timeout=60)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location", "").startswith("magnet:"):
            return None, r.headers["location"]
        if r.status_code != 200 or not r.content.startswith(b"d"):
            raise kino.KinoError(f"не вдалося взяти торент ({r.status_code})")
        return r.content, None


async def kino_start(inter: discord.Interaction, *, title: str, year: int | None, kind: str, tmdb: dict | None,
                     release: str, size: int, link: str | None = None, torrent: bytes | None = None,
                     magnet: str | None = None, src: str | None = None, voices: list[str] | None = None) -> None:
    """Додати роздачу: перевірити місце, віддати qBittorrent (на паузі), дочекатись списку файлів, далі — вибір/старт."""
    g = inter.guild
    if size and size > KINO_MAX_GB * 2**30:
        return await inter.followup.send(f"✋ Роздача {kino.gb(size)} — забагато (максимум {KINO_MAX_GB:g} ГБ). "
                                         "Пошукай легшу версію.", ephemeral=True)
    try:
        await kino_make_room(g, size)
    except kino.NoSpace as e:
        return await inter.followup.send(f"{e}\nАбо через `/кіно видалити`. Потім додай ще раз.", ephemeral=True)
    if link and not torrent and not magnet:
        torrent, magnet = await fetch_torrent(link)
    if not tmdb:                                 # TMDB не знайшов за запитом — пробуємо за назвою роздачі
        async with httpx.AsyncClient() as c:
            tmdb = await kino_engine.find_tmdb(release, c)
        if tmdb:
            title, year = tmdb["title"], tmdb.get("year") or year
        else:                                    # за сторінкою Толоки: назву, рік і вид лишаємо, як вибрала людина
            tmdb = await kino_engine.find_by_page(db, src, release)
            if tmdb and tmdb["kind"] != kind:
                tmdb = None
    iid = db.x("INSERT INTO kino_items(guild_id, title, year, kind, tmdb_id, poster, overview, release, size, added_by,"
               " ts, state, src, voices) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (g.id, title, year, kind, (tmdb or {}).get("id"), (tmdb or {}).get("poster"),
                (tmdb or {}).get("overview"), release, size, inter.user.id, now_ts(), "meta", src,
                json.dumps(voices, ensure_ascii=False) if voices else None))
    if kino.parse_release(release)["too_big_res"]:
        db.set_meta(f"allow4k:{iid}", "1")        # 4K свідомо, з попередженням (без цього воркер його не візьме)
    tag = f"k{iid}"
    try:
        await qbit().add(torrent=torrent, url=magnet, tag=tag, paused=True)
        t = None
        for _ in range(90):                     # magnet: до 3 хв на список файлів
            t = await qbit().by_tag(tag)
            if t and t.get("hash") and await qbit().metadata_ready(t["hash"]):
                break
            await asyncio.sleep(2)
        else:
            raise kino.KinoError("торент не дав списку файлів (немає сідів?)")
        files = await qbit().files(t["hash"])
    except (kino.KinoError, httpx.HTTPError) as e:
        kino_set(iid, state="error", error=str(e)[:300])
        t = await qbit().by_tag(tag) if kino_qbit else None
        if t and t.get("hash"):
            kino_set(iid, hash=t["hash"], seeding=1)
        return await inter.followup.send(f"❌ {e}", ephemeral=True)
    kino_set(iid, hash=t["hash"])
    lay = kino.layout(files)
    if not lay["videos"]:
        kino_abandon(iid, "У роздачі немає відео. Роздачу збережено.")
        return await inter.followup.send("❌ У цій роздачі немає відеофайлів.", ephemeral=True)
    if any(kino.RE_4K.search(v["name"]) for v in lay["videos"]):
        db.set_meta(f"allow4k:{iid}", "1")        # у назві роздачі не було, а файли — 4K
        if not kino.parse_release(release)["too_big_res"]:
            await inter.followup.send(kino.warn_2k("2160p"), ephemeral=True)
    if kino.warn_2k(release):
        await inter.followup.send(kino.warn_2k(release), ephemeral=True)
    if lay["series"]:
        kino_set(iid, state="choosing", kind="series")
        view = SeasonPick(iid, lay)
        return await inter.followup.send(view.text(), view=view, ephemeral=True)
    vids = sorted(lay["videos"], key=lambda v: -v["size"])
    chosen = [v for v in vids if v["size"] >= vids[0]["size"] * 0.35][:4]   # CD1/CD2 — кілька частин
    if not size:        # свій .torrent чи magnet: розмір відомий лише тепер, ще нічого не качалось
        need = sum(v["size"] for v in chosen)
        no = None
        if need > KINO_MAX_GB * 2**30:
            no = f"✋ Роздача {kino.gb(need)} — забагато (максимум {KINO_MAX_GB:g} ГБ). Пошукай легшу версію."
        else:
            try:
                await kino_make_room(g, need)
            except kino.NoSpace as e:
                no = f"{e}\nАбо через `/кіно видалити`. Потім додай ще раз."
        if no:
            await kino_engine.remove(db, iid)
            kino_set(iid, state="error", error=no.split("\n")[0][:300])
            return await inter.followup.send(no, ephemeral=True)
    await kino_go(inter, iid, files, chosen)


async def kino_go(inter: discord.Interaction, iid: int, files: list[dict], chosen: list[dict]) -> None:
    """Вибрані відео (і субтитри поруч) — качати, решту пропустити. Пост у кінозал."""
    it = kino_item(iid)
    keep = {v["index"] for v in chosen}
    dirs = {os.path.dirname(v["name"]) for v in chosen}
    for i, f in enumerate(files):
        if f["name"].lower().endswith(kino.SUB_EXT) and any(f["name"].startswith(d) for d in dirs):
            keep.add(f.get("index", i))
    skip = [f.get("index", i) for i, f in enumerate(files) if f.get("index", i) not in keep]
    size = sum(f["size"] for i, f in enumerate(files) if f.get("index", i) in keep)
    await qbit().set_prio(it["hash"], skip, 0)
    await qbit().resume(it["hash"])
    order = sorted(chosen, key=lambda v: (v.get("season") or 0, v.get("episode") or 0, v["name"]))
    kino_set(iid, state="downloading", size=size, files=json.dumps(
        [{"name": v["name"], "season": v.get("season"), "episode": v.get("episode")} for v in order], ensure_ascii=False))
    await kino_post(inter.guild, iid)
    await inter.followup.send(f"✅ Поставив качатись: **{it['title']}** · {kino.gb(size)}. Прогрес — у кінозалі.",
                              ephemeral=True)


class SeasonPick(discord.ui.View):
    """Серіал: які сезони, а в кожному — усі серії чи вибрані."""

    def __init__(self, iid: int, lay: dict):
        super().__init__(timeout=3600)
        self.iid, self.lay = iid, lay
        self.auto = bool((kino_item(iid) or {"src": None})["src"])   # є сторінка на Толоці — нові серії качаємо самі
        self.seasons = list(lay["seasons"])
        self.picked: dict[int, list[int] | None] = {}     # сезон → None (усі) або номери серій (1-based у списку)
        opts = [discord.SelectOption(label="Усі сезони", value="all", emoji="📺")]
        for s in self.seasons[:24]:
            eps = lay["seasons"][s]
            opts.append(discord.SelectOption(label=f"Сезон {s}", value=str(s),
                                             description=f"{len(eps)} серій · {kino.gb(sum(e['size'] for e in eps))}"))
        sel = discord.ui.Select(placeholder="Які сезони качати?", options=opts, min_values=1, max_values=len(opts))
        sel.callback = self.on_seasons
        self.add_item(sel)

    def text(self) -> str:
        it = kino_item(self.iid)
        return (f"📺 **{it['title']}** — у роздачі {len(self.seasons)} сез., {len(self.lay['videos'])} серій. "
                "Вибери сезони:")

    async def on_seasons(self, inter: discord.Interaction):
        vals = inter.data["values"]
        chosen = self.seasons if "all" in vals else [int(v) for v in vals]
        self.picked = {s: None for s in chosen}
        await inter.response.edit_message(content=self.summary(), view=EpisodePick(self))

    def chosen_files(self) -> list[dict]:
        out = []
        for s, eps in self.picked.items():
            lst = self.lay["seasons"][s]
            out += lst if eps is None else [lst[i - 1] for i in eps if 0 < i <= len(lst)]
        return out

    def summary(self) -> str:
        parts = []
        for s, eps in self.picked.items():
            n = len(self.lay["seasons"][s])
            parts.append(f"S{s}: " + ("усі серії" if eps is None else ", ".join(map(str, eps)) or "нічого"))
        size = sum(f["size"] for f in self.chosen_files())
        auto = ("\n🔁 Нові серії, що з'являться в цій роздачі на Толоці, бот докачає сам." if self.auto else "")
        return f"📺 **Вибрано:** {' · '.join(parts)}\n**{len(self.chosen_files())} серій · {kino.gb(size)}**{auto}\n" \
               "-# Для кожного сезону можна лишити «усі серії» або вибрати окремі. Потім — «Качати»."


class EpisodePick(discord.ui.View):
    def __init__(self, sp: SeasonPick):
        super().__init__(timeout=3600)
        self.sp = sp
        for s in list(sp.picked)[:4]:                     # у повідомленні — до 5 рядів
            eps = sp.lay["seasons"][s]
            if len(eps) <= 24:
                opts = [discord.SelectOption(label=f"Сезон {s}: усі серії", value="all", default=True)]
                for i, e in enumerate(eps, 1):
                    opts.append(discord.SelectOption(label=f"S{s} · серія {e['episode'] or i}", value=str(i),
                                                     description=os.path.basename(e["name"])[:90]))
                sel = discord.ui.Select(placeholder=f"Сезон {s}: серії", options=opts, min_values=1,
                                        max_values=len(opts))
                sel.callback = self.make_cb(s)
                self.add_item(sel)
            else:
                b = discord.ui.Button(label=f"Сезон {s}: вписати серії", style=discord.ButtonStyle.secondary)
                b.callback = self.make_modal(s, len(eps))
                self.add_item(b)
        go = discord.ui.Button(label="⬇️ Качати", style=discord.ButtonStyle.success)
        go.callback = self.on_go
        self.add_item(go)
        if (kino_item(sp.iid) or {"src": None})["src"]:
            self.auto_btn = discord.ui.Button(style=discord.ButtonStyle.secondary)
            self.auto_btn.callback = self.on_auto
            self.paint_auto()
            self.add_item(self.auto_btn)

    def paint_auto(self) -> None:
        self.auto_btn.label = ("☑️" if self.sp.auto else "⬜") + " Нові серії — качати самі"

    async def on_auto(self, inter: discord.Interaction):
        self.sp.auto = not self.sp.auto
        self.paint_auto()
        await inter.response.edit_message(content=self.sp.summary(), view=self)

    def make_cb(self, s: int):
        async def cb(inter: discord.Interaction):
            vals = inter.data["values"]
            self.sp.picked[s] = None if "all" in vals else sorted(int(v) for v in vals)
            for item in self.children:                    # показати у списку саме те, що вибрано
                if isinstance(item, discord.ui.Select) and item.placeholder == f"Сезон {s}: серії":
                    for o in item.options:
                        o.default = (o.value == "all") if "all" in vals else (o.value in vals)
            await inter.response.edit_message(content=self.sp.summary(), view=self)
        return cb

    def make_modal(self, s: int, n: int):
        async def cb(inter: discord.Interaction):
            await inter.response.send_modal(RangesModal(self, s, n))
        return cb

    async def on_go(self, inter: discord.Interaction):
        chosen = self.sp.chosen_files()
        if not chosen:
            return await inter.response.send_message("Нічого не вибрано 🙂", ephemeral=True)
        total = sum(f["size"] for f in chosen)     # свій серіальний торент міг бути більший за ліміт цілком
        if total > KINO_MAX_GB * 2**30:
            return await inter.response.send_message(
                f"✋ Вибрано {kino.gb(total)} — максимум {KINO_MAX_GB:g} ГБ за раз. Вибери менше серій.", ephemeral=True)
        await inter.response.edit_message(content=self.sp.summary() + "\n⏳ Ставлю качатись…", view=None)
        it = kino_item(self.sp.iid)
        try:
            await kino_make_room(inter.guild, sum(f["size"] for f in chosen))
        except kino.NoSpace as e:             # запис лишається «на виборі»: звільнять місце — вибрати можна ще раз
            return await inter.followup.send(f"{e}\nПотім вибери серії на сайті: {WEB_URL}/kino/manage/{self.sp.iid}",
                                             ephemeral=True)
        try:
            files = await qbit().files(it["hash"])
            kino_set(self.sp.iid, auto_new=1 if self.sp.auto else 0)
            await kino_go(inter, self.sp.iid, files, chosen)
        except (kino.KinoError, httpx.HTTPError) as e:
            kino_abandon(self.sp.iid, str(e)[:300])
            await inter.followup.send(f"❌ {e}", ephemeral=True)


class RangesModal(discord.ui.Modal, title="Які серії качати"):
    eps = discord.ui.TextInput(label="Номери серій", placeholder="наприклад: 1-5, 8, 10", max_length=200)

    def __init__(self, view: EpisodePick, season: int, n: int):
        super().__init__()
        self.view, self.season, self.n = view, season, n
        self.eps.label = f"Сезон {season}: серії (усього {n})"

    async def on_submit(self, inter: discord.Interaction):
        nums = kino.parse_ranges(str(self.eps.value), self.n)
        self.view.sp.picked[self.season] = nums or None
        await inter.response.edit_message(content=self.view.sp.summary(), view=self.view)


class TitlePick(discord.ui.View):
    """«Можливо, ти мав на увазі…» — варіанти з TMDB."""

    def __init__(self, options: list[dict]):
        super().__init__(timeout=3600)
        self.options = options
        sel = discord.ui.Select(placeholder="Вибери фільм чи серіал", options=[
            discord.SelectOption(label=f"{o['title']} ({o['year'] or '?'})"[:100], value=str(i),
                                 emoji="📺" if o["kind"] == "series" else "🎬",
                                 description=(o["original"] if o["original"] != o["title"] else o["overview"])[:100] or None)
            for i, o in enumerate(options)])
        sel.callback = self.on_pick
        self.add_item(sel)

    async def on_pick(self, inter: discord.Interaction):
        o = self.options[int(inter.data["values"][0])]
        await inter.response.edit_message(content=f"🔎 Шукаю роздачі: **{o['title']}** ({o['year'] or '?'})…", view=None)
        await kino_releases(inter, o["title"], o)


class ReleasePick(discord.ui.View):
    def __init__(self, title: str, tmdb: dict | None, rels: list[kino.Release]):
        super().__init__(timeout=3600)
        self.title, self.tmdb, self.rels = title, tmdb, rels
        opts = []
        for i, r in enumerate(rels[:20]):
            vt = kino.voices_text(r.voices)
            opts.append(discord.SelectOption(
                label=f"{' · '.join(r.tags)} · {kino.gb(r.size)} · {r.seeders}🌱"[:100], value=str(i),
                description=(f"🎙 {vt} · {r.title}" if vt else r.title)[:100], emoji="⭐" if i == 0 else None))
        sel = discord.ui.Select(placeholder="Вибери роздачу (⭐ — найкраща для браузера)", options=opts)
        sel.callback = self.on_pick
        self.add_item(sel)

    async def on_pick(self, inter: discord.Interaction):
        r = self.rels[int(inter.data["values"][0])]
        await inter.response.edit_message(content=f"⏳ Беру торент: `{r.title[:150]}`…", view=None)
        t = self.tmdb or {}
        kind = t.get("kind") or ("series" if r.series else "movie")
        try:
            await kino_start(inter, title=t.get("title") or self.title, year=t.get("year") or r.year, kind=kind,
                             tmdb=self.tmdb, release=r.title, size=r.size, link=r.link,
                             src=f"https://toloka.to/t{kino.toloka_id(r.details)}" if kino.toloka_id(r.details) else None,
                             voices=r.voices)
        except (kino.KinoError, httpx.HTTPError) as e:
            await inter.followup.send(f"❌ {e}", ephemeral=True)


async def kino_releases(inter: discord.Interaction, query: str, tmdb: dict | None) -> None:
    """Пошук роздач на Толоці (українська й оригінальна назви) → меню вибору."""
    queries = [query]
    if tmdb and tmdb.get("original") and tmdb["original"].lower() != query.lower():
        queries.append(tmdb["original"])
    want_year = tmdb.get("year") if tmdb else None
    found: dict[str, kino.Release] = {}
    async with httpx.AsyncClient() as c:
        for q in queries:
            try:
                for r in await kino.search(q, c, want_year):
                    found.setdefault(r.title, r)
            except (kino.KinoError, httpx.HTTPError, ET.ParseError) as e:
                return await inter.followup.send(f"❌ Пошук на Толоці не вдався: {e}", ephemeral=True)
    rels = [r for r in found.values() if not r.is3d and r.size <= KINO_MAX_GB * 2**30]
    if tmdb and tmdb.get("kind") == "movie":
        rels = [r for r in rels if not r.series]
    if want_year:
        rels = [r for r in rels if not r.year or abs(r.year - want_year) <= 1 or r.series]
    rels.sort(key=lambda r: -r.score)
    async with httpx.AsyncClient() as c:            # озвучки (студії) з опису роздач — для перших у списку
        await kino.fetch_voices(rels, c, 15)
    skipped = len(found) - len(rels)
    if not rels:
        return await inter.followup.send(
            f"😕 На Толоці не знайшов підходящих роздач для **{query}**"
            + (f" (сховав {skipped}: 3D, завеликі або інший рік)" if skipped else "") + ".", ephemeral=True)
    note = f"\n-# Сховав {skipped}: 3D, понад {KINO_MAX_GB:g} ГБ або інший рік." if skipped else ""
    if any(r.too_big_res for r in rels[:25]):
        note += "\n-# ⚠️ 4K довго качається і в браузері чи на слабкому ТВ може гальмувати — тоді дивись у VLC."
    if any(r.is2k for r in rels[:25]):
        note += "\n-# 2K бери з позначкою H.265 — він удвічі легший і не гальмуватиме на кількох."
    if any(r.voices for r in rels):
        note += "\n-# 🎙 — озвучки (студії) з опису роздачі на Толоці."
    await inter.followup.send(
        f"🍿 **{(tmdb or {}).get('title') or query}** — {len(rels)} роздач."
        + note, view=ReleasePick(query, tmdb, rels), ephemeral=True)


kino_group = app_commands.Group(name="кіно", description="Кінозал: пошук і завантаження фільмів", guild_only=True)


async def kino_guard(inter: discord.Interaction) -> bool:
    if not kino.configured():
        await inter.response.send_message("Кінозал ще не налаштований на сервері.", ephemeral=True)
        return False
    if not isinstance(inter.user, discord.Member) or not kino_allowed(inter.user):
        r = kino_role(inter.guild)
        await inter.response.send_message(
            f"🔒 Кінозал — лише для ролі {r.mention if r else '(ще не створена: `/setup kino`)'}.", ephemeral=True)
        return False
    return True


@kino_group.command(name="знайти", description="Знайти фільм чи серіал на Толоці й поставити качатись")
@app_commands.describe(назва="Як називається (можна з опечатками, українською чи англійською)")
async def kino_find(inter: discord.Interaction, назва: str):
    if not await kino_guard(inter):
        return
    await inter.response.defer(ephemeral=True, thinking=True)
    q = назва.strip()[:100]
    async with httpx.AsyncClient() as c:
        try:
            options = await kino.tmdb_search(q, c)
        except httpx.HTTPError:
            options = []
    if not options:                                       # без TMDB — шукаємо одразу на Толоці
        return await kino_releases(inter, q, None)
    exact = [o for o in options if q.lower() in (o["title"].lower(), o["original"].lower())]
    if len(exact) == 1:
        return await kino_releases(inter, exact[0]["title"], exact[0])
    head = "🔎 Ось що знайшов" if exact else f"🤔 Точно «{q}» не знайшов. Можливо, ти мав на увазі"
    await inter.followup.send(head + ":", view=TitlePick(options), ephemeral=True)


@kino_group.command(name="додати", description="Додати свій торент: файл .torrent або magnet-посилання")
@app_commands.describe(файл="Файл .torrent", magnet="Або magnet-посилання", назва="Як назвати (необов'язково)")
async def kino_add(inter: discord.Interaction, файл: discord.Attachment | None = None, magnet: str | None = None,
                   назва: str | None = None):
    if not await kino_guard(inter):
        return
    if not файл and not (magnet or "").startswith("magnet:"):
        return await inter.response.send_message("Додай файл .torrent або magnet-посилання.", ephemeral=True)
    await inter.response.defer(ephemeral=True, thinking=True)
    data = await файл.read() if файл else None
    if data is not None and (not data.startswith(b"d") or len(data) > 5 * 2**20):
        return await inter.followup.send("Це не схоже на .torrent файл.", ephemeral=True)
    title = назва or (файл.filename.rsplit(".", 1)[0] if файл else "") or "Без назви"
    if magnet and not назва:
        m = re.search(r"[?&]dn=([^&]+)", magnet)
        if m:
            title = httpx.QueryParams("x=" + m.group(1))["x"]
    meta = kino.parse_release(title)
    clean = re.split(r"[\(\[]|\b(19|20)\d{2}\b|\b\d{3,4}p\b", title)[0].replace(".", " ").strip() or title
    try:
        await kino_start(inter, title=clean[:100], year=meta["year"], kind="series" if meta["series"] else "movie",
                         tmdb=None, release=title, size=0, torrent=data, magnet=magnet)
    except (kino.KinoError, httpx.HTTPError) as e:
        await inter.followup.send(f"❌ {e}", ephemeral=True)


STATE_ICON = {"meta": "⏳", "choosing": "🤔", "downloading": "⬇️", "processing": "🔧", "ready": "✅", "error": "❌"}


@kino_group.command(name="список", description="Що є в кінозалі й що качається")
async def kino_list(inter: discord.Interaction):
    if not await kino_guard(inter):
        return
    rows = db.q("SELECT * FROM kino_items WHERE guild_id=? AND state!='removed' ORDER BY id DESC LIMIT 25",
                (inter.guild_id,))
    lines = []
    for r in rows:
        year = f" ({r['year']})" if r["year"] else ""
        size = kino.gb(r["size"]) if r["size"] else "?"
        pct = f" · {r['pct'] * 100:.0f}%" if r["state"] in ("downloading", "processing") else ""
        lines.append(f"{STATE_ICON.get(r['state'], '•')} **{r['title']}**{year} · {size}{pct}")
    try:
        used = await kino_disk()
        disk = f"💾 Зайнято {kino.gb(used)} з {kino.LIMIT_GB:.0f} ГБ"
    except (kino.KinoError, httpx.HTTPError):
        disk = ""
    e = discord.Embed(color=KINO_COLOR, title="🎬 Кінозал", description="\n".join(lines) or "Поки порожньо. `/кіно знайти`")
    if disk:
        e.set_footer(text=disk)
    await inter.response.send_message(embed=e, ephemeral=True, **site("/kino", "🎬 Кінозал на сайті"))


async def kino_ac(inter: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    rows = db.q("SELECT id, title, year, state FROM kino_items WHERE guild_id=? AND state!='removed'"
                " AND title LIKE ? ORDER BY id DESC LIMIT 25", (inter.guild_id, f"%{current}%"))
    return [app_commands.Choice(name=f"{STATE_ICON.get(r['state'], '')} {r['title']} ({r['year'] or '?'})"[:100],
                                value=r["id"]) for r in rows]


@kino_group.command(name="видалити", description="Видалити фільм чи скасувати завантаження")
@app_commands.describe(фільм="Що видалити")
@app_commands.autocomplete(фільм=kino_ac)
async def kino_delete(inter: discord.Interaction, фільм: int):
    if not await kino_guard(inter):
        return
    it = kino_item(фільм)
    if not it or it["guild_id"] != inter.guild_id or it["state"] == "removed":
        return await inter.response.send_message("Такого немає.", ephemeral=True)
    if it["added_by"] != inter.user.id and not inter.user.guild_permissions.manage_guild:
        return await inter.response.send_message("Видалити може той, хто додав, або адмін.", ephemeral=True)
    await inter.response.defer(ephemeral=True)
    await kino_remove(фільм)
    await inter.followup.send(f"🗑️ Видалено: **{it['title']}**.", ephemeral=True)


@setup_group.command(name="kino", description="Кінозал: створити канал 🎬кінозал і роль 🍿 Кіноклуб (або вказати свої)")
@app_commands.describe(channel="Готовий канал (інакше створю #🎬кінозал)", role="Готова роль (інакше створю 🍿 Кіноклуб)")
@app_commands.check(_need_manage)
async def setup_kino(inter: discord.Interaction, channel: discord.TextChannel | None = None,
                     role: discord.Role | None = None):
    g = inter.guild
    await inter.response.defer(ephemeral=True)
    try:
        if role is None:
            role = kino_role(g) or await g.create_role(name=KINO_ROLE_NAME, colour=discord.Colour(0xC6EF5F),
                                                       mentionable=True, reason=f"/setup kino від {inter.user}")
        if channel is None:
            s = db.settings(g.id)
            channel = bot.get_channel(s["kino_channel"]) if s and s["kino_channel"] else None
        if channel is None:
            overwrites = {
                g.default_role: discord.PermissionOverwrite(view_channel=False),
                role: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
                g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True),
            }
            channel = await g.create_text_channel(KINO_CHANNEL_NAME, overwrites=overwrites,
                                                  topic="Кінозал: /кіно знайти <назва> — бот скачає, а фільм з'явиться на сайті",
                                                  reason=f"/setup kino від {inter.user}")
    except discord.HTTPException as e:
        return await inter.followup.send(f"❌ Не вийшло: {getattr(e, 'text', '') or e}. "
                                         "Мені потрібні права «Керувати ролями» й «Керувати каналами».", ephemeral=True)
    db.set_setting(g.id, "kino_channel", channel.id)
    db.set_setting(g.id, "kino_role", role.id)
    await inter.followup.send(
        f"✅ Кінозал: {channel.mention}, доступ — {role.mention}.\n"
        f"Видай роль тим, хто дивитиметься. Додавати: `/кіно знайти назва`.", ephemeral=True)


FREE_CHANNEL_NAME = "🎁безкоштовні-ігри"


@setup_group.command(name="free-games", description="Канал безкоштовних ігор: створю #🎁безкоштовні-ігри, де пише лише бот")
@app_commands.describe(channel="Готовий канал (інакше створю #🎁безкоштовні-ігри)")
@app_commands.check(_need_manage)
async def setup_free_games(inter: discord.Interaction, channel: discord.TextChannel | None = None):
    g = inter.guild
    await inter.response.defer(ephemeral=True)
    try:
        if channel is None:
            s = db.settings(g.id)
            channel = bot.get_channel(s["free_channel"]) if s and s["free_channel"] else None
        # читати можуть усі, писати — лише бот (і ті, кому адмін сам дасть право)
        if channel is None:       # права одразу при створенні: без «відкритого» каналу, якщо щось піде не так
            channel = await g.create_text_channel(
                FREE_CHANNEL_NAME,
                overwrites={
                    g.default_role: discord.PermissionOverwrite(send_messages=False, send_messages_in_threads=False,
                                                                create_public_threads=False, create_private_threads=False),
                    g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True),
                },
                topic="Безкоштовні ігри з Epic Games і Steam. Пише лише бот; питання й обговорення — в інших каналах",
                reason=f"/setup free-games від {inter.user}")
            db.set_setting(g.id, "free_channel", channel.id)
        else:
            # set_permissions(**поля) ЗАМІНЮЄ весь overwrite цілі: приватний канал (view_channel=False для @everyone)
            # став би видимим усім. Тому беремо наявний overwrite й міняємо в ньому лише потрібні поля.
            ow_all = channel.overwrites_for(g.default_role)
            ow_all.update(send_messages=False, send_messages_in_threads=False,
                          create_public_threads=False, create_private_threads=False)
            await channel.set_permissions(g.default_role, overwrite=ow_all, reason=f"/setup free-games від {inter.user}")
            ow_me = channel.overwrites_for(g.me)
            ow_me.update(view_channel=True, send_messages=True, embed_links=True)
            await channel.set_permissions(g.me, overwrite=ow_me, reason=f"/setup free-games від {inter.user}")
    except discord.HTTPException as e:
        return await inter.followup.send(f"❌ Не вийшло: {getattr(e, 'text', '') or e}. "
                                         "Мені потрібні права «Керувати каналами» й «Керувати дозволами».", ephemeral=True)
    db.set_setting(g.id, "free_channel", channel.id)
    await inter.followup.send(f"✅ Безкоштовні ігри тепер у {channel.mention}: писати там може лише бот. "
                              "Нові роздачі бот постить сам, актуальний список — `/freegames`.", ephemeral=True)


@bot.listen("on_interaction")
async def kino_login_button(inter: discord.Interaction):
    """Кнопки «Так, це я / Ні» з ЛС — вхід у кінозал на телефоні чи телевізорі (запит створює сайт)."""
    if inter.type != discord.InteractionType.component:
        return
    cid = str((inter.data or {}).get("custom_id", ""))
    if not cid.startswith("kinologin:"):
        return
    _, verdict, token = (cid.split(":", 2) + ["", ""])[:3]
    rows = db.q("SELECT * FROM kino_login WHERE token=?", (token,))
    r = rows[0] if rows else None
    if verdict == "no":   # «Ні» (навіть запізніле): сайт 10 хв не приймає нових запитів на цю людину
        db.set_meta(f"kino_login_no:{inter.user.id}", now_ts())
    paused = " Нових запитів не буде 10 хвилин." if verdict == "no" else ""
    if not r or r["uid"] != inter.user.id:
        text = "⌛ Цей запит уже недійсний." + paused
    elif r["state"] != "pending" or now_ts() - r["ts"] > 180:
        text = "⌛ Запит уже застарів." + paused if paused else "⌛ Запит застарів — спробуй увійти ще раз."
    elif verdict == "ok":
        db.x("UPDATE kino_login SET state='ok' WHERE token=?", (token,))
        text = f"✅ Вхід у кінозал підтверджено (код {r['code']}). Приємного перегляду!"
    else:
        db.x("UPDATE kino_login SET state='no' WHERE token=?", (token,))
        text = "🚫 Вхід відхилено. Нових запитів не буде 10 хвилин, навіть від тебе. Якщо таке повторюється — скажи адміну."
    try:
        await inter.response.edit_message(content=text, view=None)
    except discord.HTTPException:
        pass


class LinkPick(discord.ui.View):
    """Серіал, доданий посиланням: усі серії одразу або вибір на сайті."""

    def __init__(self, iid: int, count: int):
        super().__init__(timeout=3600)
        self.iid = iid
        go = discord.ui.Button(label=f"⬇️ Усі серії ({count})", style=discord.ButtonStyle.success)
        go.callback = self.on_all
        self.add_item(go)
        if WEB_URL.startswith("https://") and os.getenv("KINO_SITE"):
            self.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="🎯 Вибрати серії на сайті",
                                            url=f"{WEB_URL}/kino/manage/{iid}"))

    async def on_all(self, inter: discord.Interaction):
        if not isinstance(inter.user, discord.Member) or not kino_allowed(inter.user):
            return await inter.response.send_message("🔒 Лише для кіноклубу.", ephemeral=True)
        it = kino_item(self.iid)
        if not it or it["state"] != "choosing":
            return await inter.response.edit_message(content="⌛ Уже не актуально (вибрали на сайті чи прибрано).",
                                                     view=None)
        await inter.response.edit_message(content=f"⏳ **{it['title']}** — ставлю всі серії…", view=None)
        try:
            pick = json.loads(it["pick"] or "[]")
            size = await kino_engine.start(db, self.iid, [p["index"] for p in pick], announce=False)
        except (kino.KinoError, httpx.HTTPError, ValueError) as e:
            return await inter.edit_original_response(content=f"❌ {e}")
        await inter.edit_original_response(content=f"✅ Качаю всі серії: **{it['title']}** · {kino.gb(size)}")
        await kino_post(inter.guild, self.iid)


# ─── Хто зараз дивиться: статус бота і «приєднатись» у каналі кінозалу ─────

DEFAULT_ACTIVITY = discord.Activity(type=discord.ActivityType.watching, name="голосові канали · /monhelp")
LIVE_MIN_AGE = 60                  # с: повідомляємо, коли перегляд триває хоча б хвилину (не просто відкрили сторінку)
LIVE_STALE = 90                    # с: сайт оновлює запис кожні ~20 с; старіше — кімнати вже нема
KINO_LIVE: dict[tuple[int, int], dict] = {}   # (item, серія) → {msg, uids, started}; копія в meta live_card:*
LIVE_CARD = "live_card:"           # картка переживає рестарт бота: meta live_card:<item>:<серія>
LIVE_REUSE = 30 * 60               # с: старішу після простою картку не оживляємо, а закриваємо
LIVE_GIVE_UP = 3600                # с: стільки пробуємо закрити картку, якщо Discord не відповідає
_DISCORD_DOWN = (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, OSError)
_presence = [""]
# У профілі тільки постійне посилання. Старі автопідписи могли накопичитися після рестартів.
_bio = {"done": False, "ts": None}


def kino_profile_text(description: str) -> str:
    base = re.sub(r"(?m)^🎬 (?:Зараз дивляться [^\n]* — приєднуйся: https?://\S+/kino/\d+\?n=\d+|Кінозал: https?://\S+/kino)\s*$",
                  "", description).rstrip()
    text = (base + "\n\n" if base else "") + f"🎬 Кінозал: {WEB_URL}/kino"
    return text if len(text) <= 400 else base


async def kino_bio() -> None:
    if not WEB_URL or _bio["done"] or (_bio["ts"] is not None and time.monotonic() - _bio["ts"] < 60):
        return
    _bio["ts"] = time.monotonic()
    try:
        app_ = await bot.application_info()
        text = kino_profile_text(app_.description or "")
        if (app_.description or "") != text:
            await app_.edit(description=text)
        _bio["done"] = True
    except Exception:  # noqa: BLE001 — профіль не головне
        log.warning("bot bio update failed", exc_info=True)


def kino_ep_label(it: sqlite3.Row, n: int) -> str:
    if it["kind"] != "series":
        return ""
    try:
        f = next((f for f in json.loads(it["meta"] or "{}").get("files", []) if f.get("n") == n), None)
    except ValueError:
        f = None
    s_, e_ = kino.episode_of(f.get("src", "")) if f else (None, None)
    return f"S{s_ or 1:02d}E{e_:02d}" if e_ and s_ else (f"серія {e_}" if e_ else "")


def live_view(iid: int, n: int, voice_url: str | None = None) -> discord.ui.View | None:
    if not WEB_URL:
        return None
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="👀 Приєднатись", url=f"{WEB_URL}/kino/{iid}?n={n}"))
    if voice_url:
        v.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label="🎧 У голосовий", url=voice_url))
    return v


def live_voice_url(g: discord.Guild, uids: list[int]) -> str | None:
    """Голосовий канал, де зараз сидить більшість глядачів (посилання відкриває його в Діскорді)."""
    chans = [m.voice.channel.id for u in uids if (m := g.get_member(u)) and m.voice and m.voice.channel]
    if not chans:
        return None
    return f"https://discord.com/channels/{g.id}/{max(set(chans), key=chans.count)}"


def live_embed(r, ep: str, names: str, n: int, mins: int, done: bool = False) -> discord.Embed:
    """Картка «Зараз дивляться» / «Подивились»: постер, опис, хто, як давно, на паузі чи йде."""
    title = r["title"] + (f" · {ep}" if ep else "")
    e = discord.Embed(color=0x57F287 if done else KINO_COLOR,
                      title=("✅ Подивились: " if done else "🍿 Зараз дивляться: ") + title[:200])
    ov = (r["overview"] or "").strip()
    if ov:
        e.description = "*" + discord.utils.escape_markdown(ov[:180].rstrip()) + ("…" if len(ov) > 180 else "") + "*"
    e.add_field(name=("👥 Дивились" if done else f"👥 Дивляться ({n})"), value=(names or "—")[:1000], inline=False)
    # поки йде — відносний час, який Діскорд оновлює сам; по закінченню — точна тривалість
    e.add_field(name="⏱ Тривалість" if done else "⏱ Почали",
                value=fmt_dur(mins * 60) if done or not r["started"] else f"<t:{int(r['started'])}:R>", inline=True)
    if not done:
        e.add_field(name="Стан", value="▶️ іде" if r["playing"] else "⏸ пауза", inline=True)
        e.set_footer(text="Місце ще є — тисни «Приєднатись»")
    url = r["poster"]
    if url and url.startswith("/") and WEB_URL:
        url = WEB_URL.rstrip("/") + url
    if url and url.startswith("https://"):
        e.set_thumbnail(url=url)
    return e


def names_of(g: discord.Guild, uids: list[int]) -> str:
    return ", ".join(discord.utils.escape_markdown(m.display_name if (m := g.get_member(u)) else "хтось") for u in uids)


def live_save(key: tuple[int, int], st: dict) -> None:
    if st["msg"] is None:
        return
    try:
        db.set_meta(f"{LIVE_CARD}{key[0]}:{key[1]}", json.dumps({
            "cid": st["msg"].channel.id, "mid": st["msg"].id, "gid": st["g"].id, "started": st["started"],
            "seen": st["seen"], "all": sorted(st["all"]), "ep": st["ep"], "what": st["what"],
            "r": {k: st["r"].get(k) for k in ("title", "overview", "poster", "started", "playing")}}))
    except sqlite3.Error:                      # цикл не має вмерти через зайняту базу
        log.warning("live card save failed %s", key, exc_info=True)


def live_forget(key: tuple[int, int]) -> None:
    KINO_LIVE.pop(key, None)
    try:
        db.x("DELETE FROM meta WHERE key=?", (f"{LIVE_CARD}{key[0]}:{key[1]}",))
    except sqlite3.Error:
        log.warning("live card delete failed %s", key, exc_info=True)


async def live_finish(key: tuple[int, int], st: dict, end: int, now: int) -> None:
    """Перетворити картку на «Подивились». Discord лежить — лишаємо й пробуємо на наступному колі."""
    if st["msg"] is not None:
        try:
            mins = max(1, (end - st["started"]) // 60)
            names = names_of(st["g"], sorted(st["all"]))
            await st["msg"].edit(content=None, embed=live_embed(st["r"], st["ep"], names, len(st["all"]), mins, done=True),
                                 view=None, allowed_mentions=discord.AllowedMentions.none())
        except (discord.NotFound, discord.Forbidden):
            log.info("live card %s: повідомлення видалене або недоступне", key)
        except _DISCORD_DOWN:
            log.warning("live final edit failed %s", key, exc_info=True)
            if now - st.setdefault("failed", now) < LIVE_GIVE_UP:
                return
        except Exception:  # noqa: BLE001
            log.exception("live final edit failed %s", key)
    live_forget(key)


async def live_restore(now: int) -> None:
    """Підняти картки, надіслані до рестарту, щоб не плодити другу й не лишати вічне «Зараз дивляться»."""
    for row in db.q("SELECT key, value FROM meta WHERE key LIKE ?", (LIVE_CARD + "%",)):
        try:
            item, n = (int(x) for x in row["key"][len(LIVE_CARD):].split(":"))
            if (item, n) in KINO_LIVE:
                continue
            d = json.loads(row["value"])
            g = bot.get_guild(d["gid"])
            if not g or g.unavailable:
                continue                              # сервер ще не піднявся — спробуємо пізніше
            ch = bot.get_channel(d["cid"])
            st = {"msg": ch.get_partial_message(d["mid"]) if ch else None, "uids": None, "all": set(d["all"]),
                  "started": d["started"], "seen": d["seen"], "what": d["what"], "g": g, "r": d["r"], "ep": d["ep"],
                  "playing": None, "vurl": None, "edited": 0,
                  # сайт міг перезапуститись разом із ботом: даємо кімнаті час зʼявитись знову
                  "grace": now + LIVE_STALE}
        except (ValueError, KeyError, TypeError, AttributeError):
            log.warning("live card: зіпсований запис %s", row["key"])
            db.x("DELETE FROM meta WHERE key=?", (row["key"],))
            continue
        if ch is None:                                # канал видалили
            live_forget((item, n))
            continue
        KINO_LIVE[(item, n)] = st
        if now - st["seen"] > LIVE_REUSE:
            await live_finish((item, n), st, st["seen"], now)


@tasks.loop(seconds=30)
async def kino_live_loop():
    now = now_ts()
    try:
        rows = db.q("SELECT l.*, k.title, k.kind, k.meta, k.guild_id, k.poster, k.overview FROM kino_live l JOIN kino_items k ON k.id=l.item_id "
                    "WHERE l.ts>?", (now - LIVE_STALE,))
        await live_restore(now)
    except sqlite3.Error:
        log.warning("kino live: база недоступна", exc_info=True)
        return                       # не знаємо, хто дивиться, — картки не чіпаємо
    alive = set()
    for r in rows:
        key = (r["item_id"], r["n"])
        alive.add(key)
        uids = json.loads(r["uids"] or "[]")
        g = bot.get_guild(r["guild_id"])
        if not g:
            continue
        ep = kino_ep_label(r, r["n"])
        what = f"**{discord.utils.escape_markdown(r['title'])}**" + (f" · {ep}" if ep else "")
        st = KINO_LIVE.get(key)
        if st is not None:
            r = {**dict(r), "started": st["started"]}      # та сама картка — той самий початок
        try:
            emb = live_embed(r, ep, names_of(g, uids), len(uids), 1)
        except Exception:  # noqa: BLE001 — одна дивна кімната не має зупиняти цикл
            log.exception("live_embed failed")
            continue
        if st is None:
            if now - (r["started"] or now) < LIVE_MIN_AGE or not r["playing"]:
                continue
            s_ = db.settings(g.id)
            ch = bot.get_channel(s_["kino_channel"]) if s_ and s_["kino_channel"] else None
            if not ch:
                continue
            try:
                vurl = live_voice_url(g, uids)
                msg = await ch.send(embed=emb, view=live_view(r["item_id"], r["n"], vurl),
                                    allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                continue
            KINO_LIVE[key] = {"msg": msg, "uids": set(uids), "all": set(uids), "started": r["started"] or now,
                              "what": what, "g": g, "r": dict(r), "ep": ep, "playing": r["playing"], "vurl": vurl, "edited": now,
                              "seen": now}
            live_save(key, KINO_LIVE[key])
        else:
            st["all"].update(uids)               # хто хоч раз був — потрапить у підсумок
            st["seen"] = now
            st["r"] = dict(r)
            st.pop("grace", None)
            st.pop("failed", None)
        if st is not None and now - st["edited"] >= 45 and (
                set(uids) != st["uids"] or r["playing"] != st["playing"] or live_voice_url(g, uids) != st["vurl"]):
            st["edited"] = now                    # не частіше разу на 45 с: інакше впираємось у ліміт Діскорда (429)
            st["uids"] = set(uids)
            st["vurl"] = live_voice_url(g, uids)
            st["playing"] = r["playing"]
            if st["msg"] is not None:
                try:
                    await st["msg"].edit(embed=emb, view=live_view(r["item_id"], r["n"], st["vurl"]),
                                         allowed_mentions=discord.AllowedMentions.none())
                except discord.NotFound:          # видалили руками — вдруге в цьому перегляді не постимо
                    st["msg"] = None
                except discord.HTTPException:
                    st["uids"] = None             # не вийшло — спробуємо ще раз
        if st is not None:
            live_save(key, st)
    for key in [k for k in KINO_LIVE if k not in alive]:          # кімната закрилась
        st = KINO_LIVE[key]
        if now < st.get("grace", 0):
            continue
        # після рестарту кінець перегляду — коли кімнату бачили востаннє, а не зараз
        await live_finish(key, st, st["seen"] if "grace" in st or "failed" in st else now, now)
    # статус бота: найбільша кімната
    best = max(rows, key=lambda r: len(json.loads(r["uids"] or "[]")), default=None)
    if best:
        k = len(json.loads(best["uids"] or "[]"))
        ep = kino_ep_label(best, best["n"])
        name = f"🍿 {best['title']}{' ' + ep if ep else ''} · {plural(k, 'глядач', 'глядачі', 'глядачів')}"[:120]
    else:
        name = ""
    if name != _presence[0]:
        _presence[0] = name
        try:
            await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=name)
                                      if name else DEFAULT_ACTIVITY)
        except Exception:  # noqa: BLE001
            log.exception("presence update failed")
    await kino_bio()


@kino_live_loop.before_loop
async def _kino_live_wait():
    await bot.wait_until_ready()


# ─── Музичний чат: посилання в каналі MUSIC_CHAT заграє без команди (потрібен KINO_READ_CHAT=1) ─

MUSIC_CHAT = os.getenv("MUSIC_CHAT", "music")
MUSIC_HINT = ("🎵 Музика: встав сюди посилання на YouTube, YouTube Music, SoundCloud чи Spotify, "
              "і воно заграє без команди. Спершу зайди в голосовий канал. /play теж працює.")
_NO_PINGS = discord.AllowedMentions.none()


def music_channel(g: discord.Guild) -> discord.TextChannel | None:
    return discord.utils.get(g.text_channels, name=MUSIC_CHAT)


async def ensure_music_hint(g: discord.Guild) -> None:
    """Одне закріплене повідомлення бота в каналі MUSIC_CHAT. Id у meta music_hint:<gid> як «канал:повідомлення»:
    є — оновлюємо текст, зникло — надсилаємо знову."""
    ch = music_channel(g)
    if ch is None:
        return
    key = f"music_hint:{g.id}"
    view = site_view("/music", "🎵 Музика на сайті")
    msg = None
    saved = db.meta(key)
    if saved:
        try:
            cid, mid = (int(x) for x in saved.split(":"))
        except ValueError:
            cid = mid = 0
        if cid == ch.id and mid:
            try:
                msg = await ch.fetch_message(mid)
                await msg.edit(content=MUSIC_HINT, view=view, allowed_mentions=_NO_PINGS)
            except discord.NotFound:
                msg = None
    if msg is None:
        msg = await ch.send(MUSIC_HINT, **({"view": view} if view else {}), allowed_mentions=_NO_PINGS)
        db.set_meta(key, f"{ch.id}:{msg.id}")
    if not msg.pinned:
        try:
            await msg.pin(reason="підказка музичного чату")
        except discord.Forbidden:
            log.info("music hint: no manage_messages in #%s (%s) — pin skipped", ch.name, g.id)
        except discord.HTTPException as e:
            log.warning("music hint: pin failed in %s: %s", g.id, e)


@bot.listen("on_message")
async def music_link_drop(msg: discord.Message):
    """Усе повідомлення = одне посилання на музику в каналі MUSIC_CHAT → той самий /play музичного бота, що й сайт."""
    if (msg.author.bot or not msg.guild or not bot.intents.message_content
            or getattr(msg.channel, "name", None) != MUSIC_CHAT or not musiccontrol.chat_link(msg.content)):
        return
    try:
        note = await msg.reply("⏳ Шукаю трек…", mention_author=False)
    except discord.HTTPException:
        log.warning("music chat: can't reply in %s", msg.channel.id)
        return
    try:
        res = await musiccontrol.play_from_chat(msg.author.id, msg.guild.id, msg.content)
    except Exception:  # noqa: BLE001 — людині відповідаємо в будь-якому разі
        log.exception("music chat: play failed")
        res = {"ok": False, "text": musiccontrol.error_text("offline")}
    try:
        if res["ok"]:
            await note.edit(content="🎶 " + res["text"], view=site_view("/music", "🎵 Музика на сайті"),
                            allowed_mentions=_NO_PINGS)
        else:
            await note.edit(content="⚠ " + res["text"], delete_after=60, allowed_mentions=_NO_PINGS)
    except discord.HTTPException:
        log.warning("music chat: can't edit reply in %s", msg.channel.id)


# ─── «Хочу подивитись X» у каналі кінозалу (потрібен Message Content Intent: KINO_READ_CHAT=1) ─

RE_WANT = re.compile(r"^\s*(?:хочу|хочеться|давайте?|го|може)\s+(?:по)?(?:див\w*|глян\w*)\s+(.{2,80}?)\s*[?!.]*$",
                     re.I)


class WantView(discord.ui.View):
    def __init__(self, query: str):
        super().__init__(timeout=6 * 3600)
        self.query = query

    @discord.ui.button(label="🔎 Знайти на Толоці", style=discord.ButtonStyle.primary)
    async def find(self, inter: discord.Interaction, _b: discord.ui.Button):
        await kino_find.callback(inter, self.query)


@bot.listen("on_message")
async def kino_want(msg: discord.Message):
    if msg.author.bot or not msg.guild or not kino.configured() or not bot.intents.message_content:
        return
    s_ = db.settings(msg.guild.id)
    if not (s_ and s_["kino_channel"] == msg.channel.id) or kino_engine.find_link(msg.content):
        return
    m = RE_WANT.match(msg.content or "")
    if not m:
        return
    q = m.group(1).strip(" «»\"'")
    if len(q) < 2:
        return
    await msg.reply(f"🍿 Знайти **{discord.utils.escape_markdown(q)}** на Толоці? Можна одразу качати "
                    f"або додати в 🕓 «Мій список» на сайті.", view=WantView(q), mention_author=False)


@bot.listen("on_message")
async def kino_link_drop(msg: discord.Message):
    """Посилання (magnet, Толока, .torrent) або .torrent-файл у кінозалі, у ЛС чи з @mon → качати."""
    if msg.author.bot or not kino.configured():
        return
    if msg.guild is None:
        g = next((x for x in bot.guilds if x.get_member(msg.author.id)), None)
        member = g.get_member(msg.author.id) if g else None
    else:
        g = msg.guild
        s = db.settings(g.id)
        here = bool(s and s["kino_channel"] == msg.channel.id)
        if not here and not (bot.user and bot.user in msg.mentions):
            return
        member = msg.author if isinstance(msg.author, discord.Member) else None
    link = kino_engine.find_link(msg.content)
    att = next((a for a in msg.attachments if a.filename.lower().endswith(".torrent")), None)
    if not (link or att) or not g:
        return
    if not member or not kino_allowed(member):
        r = kino_role(g)
        return await msg.reply(f"🔒 Додавати фільми може лише {r.name if r else 'кіноклуб'}.", mention_author=False)
    note = await msg.reply("⏳ Беру роздачу…", mention_author=False)
    try:
        async with httpx.AsyncClient() as c:
            if att:
                if att.size > 10_000_000:
                    raise kino.KinoError("завеликий .torrent")
                data = await att.read()
                src = {"torrent": data, "magnet": None, "release": kino_engine.torrent_info(data)["name"]}
            else:
                src = await kino_engine.resolve(link, c)
        iid = await kino_engine.add(db, g.id, member.id, src)
        await note.edit(content=f"⏳ **{kino_item(iid)['title']}** — чекаю список файлів…")
        res = await kino_engine.finish(db, iid, announce=False)
    except (kino.KinoError, httpx.HTTPError) as e:
        return await note.edit(content=f"❌ {e}")
    except (ValueError, KeyError, IndexError):
        return await note.edit(content="❌ Це не схоже на .torrent.")
    it = kino_item(iid)
    if res["state"] == "error":
        await note.edit(content=f"❌ {res['error']}")
    elif res["state"] == "choosing":
        await note.edit(content=f"📺 **{it['title']}** — у роздачі {res['count']} серій. Качати все чи вибрати?",
                        view=LinkPick(iid, res["count"]))
    else:
        await note.edit(content=f"✅ Поставив качатись: **{it['title']}** · {kino.gb(it['size'])}. Прогрес — у кінозалі.")
        await kino_post(g, iid)


KINO_FRESH: set[int] = set()     # роздачі, чию картку вже оновили після старту бота
KINO_RECS = {"busy": False}


async def kino_recs_weekly() -> None:
    """П'ятниця, вечір: свіжі поради «що подивитись» (є на Толоці з українською) — у канал кінозалу."""
    KINO_RECS["busy"] = True
    try:
        for g in bot.guilds:
            s = db.settings(g.id)
            ch = bot.get_channel(s["kino_channel"]) if s and s["kino_channel"] else None
            last = db.q("SELECT ts FROM kino_recs_post WHERE guild_id=?", (g.id,))
            if not ch or (last and time.time() - last[0]["ts"] < 6 * 86400):
                continue
            db.x("INSERT OR REPLACE INTO kino_recs_post(guild_id, ts) VALUES(?,?)", (g.id, int(time.time())))
            try:
                await kinorecs.refresh(db, g.id)
            except (httpx.HTTPError, kino.KinoError, ValueError) as e:
                log.warning("kino recs: %s", e)
                continue
            rows = [r for r in kinorecs.club(db, g.id) if r["rel"]][:5]
            if not rows:
                continue
            lines = []
            for r in rows:
                rel = json.loads(r["rel"])
                why = json.loads(r["because"] or "[]")
                vt = kino.voices_text(rel.get("voices"))
                lines.append(f"{'📺' if r['kind'] == 'series' else '🎬'} **{r['title']}**"
                             + (f" ({r['year']})" if r["year"] else "") + f" · ★ {r['rating']}".replace(".", ",")
                             + (f"\n-# бо сподобалось: {', '.join(why[:2])}" if why else "")
                             + f"\n-# {rel.get('tags') or ''} · {kino.gb(rel.get('size') or 0)}" + (f" · 🎙 {vt}" if vt else ""))
            emb = discord.Embed(title="💡 Що подивитись цього тижня", url=f"{WEB_URL}/kino/recs" if WEB_URL else None,
                                description="\n\n".join(lines)[:4000], color=KINO_COLOR)
            emb.set_footer(text="Підібрано за вашими оцінками й переглядами · усе є на Толоці з українською. "
                                "Додати в «Мій список» — на сайті.")
            try:
                await ch.send(embed=emb)
            except discord.HTTPException as e:
                log.warning("kino recs post: %s", e)
    finally:
        KINO_RECS["busy"] = False


KINO_AUTO_EVERY = 2 * 3600       # як часто перевіряти сторінки серіалів з автоскачуванням
KINO_AUTO = {"last": 0.0, "busy": False}
KINO_AUTO_SEEN: dict[int, str] = {}         # запис → назва роздачі, яку вже перевірили (нових серій не було)
KINO_AUTO_WARNED: dict[int, float] = {}     # запис → коли востаннє писали «нова серія, але нема місця»


def kino_have_eps(it) -> set[tuple[int, int]]:
    """(сезон, серія), які вже є або качаються в цьому серіалі (з усіх його записів)."""
    have = set()
    for x in kino_engine.group_items(db, it, ("ready", "downloading", "processing")):
        names = [f.get("src", "") for f in json.loads(x["meta"] or "{}").get("files", [])]
        names += [f.get("name", "") for f in json.loads(x["files"] or "[]")]
        for nm in names:
            s_, e_ = kino.episode_of(nm)
            if e_:
                have.add((s_ or 1, e_))
    return have


def kino_auto_requests() -> dict[str, str]:
    """Запити з сайту («Перевірити нові серії зараз»), яких бот ще не обробив: група серіалу → значення ключа."""
    prefix = kino_auto_state.REQUEST_PREFIX
    n = len(prefix)
    return {r["key"][n:]: r["value"] for r in db.q("SELECT key, value FROM meta WHERE substr(key, 1, ?)=?", (n, prefix))}


async def kino_auto_new(force: dict[str, str] | None = None) -> None:
    """Серіали з «нові серії — качати самі»: сторінку на Толоці оновили (нова назва роздачі) → беремо новий .torrent
    і качаємо лише ті серії, яких у нас ще нема. Новий запис — у тій самій групі (одна картка в каталозі).
    force — запит з сайту («Перевірити нові серії зараз»): лише ці групи, і назву роздачі не порівнюємо, а дивимось у сам .torrent."""
    rows = db.q("SELECT * FROM kino_items WHERE auto_new=1 AND state='ready' AND src IS NOT NULL")
    async with httpx.AsyncClient() as c:
        for it in rows:
            grp = kino_engine.group_key(it)
            if force is not None and grp not in force:
                continue
            if db.q(f"SELECT 1 FROM kino_items WHERE (grp=? OR hash=?) AND state IN {KINO_ACTIVE}", (grp, grp)):
                if force is not None:
                    kino_auto_state.mark_try(db, grp, "skipped")  # сайт покаже, що запит не загубився
                continue                                          # у цьому серіалі вже щось качається
            t = kino.toloka_id(it["src"])
            title = None
            try:
                try:
                    info = await kino.worker("POST", "/toloka_info", c, json={"t": t})
                except kino.KinoError as e:
                    if str(e) != "login":
                        raise
                    await kino.search("кіно", c)                  # Jackett перелогіниться на Толоці
                    info = await kino.worker("POST", "/toloka_info", c, json={"t": t})
                title = info.get("title") or ""
                if not title:
                    kino_auto_state.fail(db, it["id"], it["src"])
                    continue
                if force is None and (title == it["release"] or KINO_AUTO_SEEN.get(it["id"]) == title):
                    kino_auto_state.write(db, it["id"], it["src"], title, "unchanged")
                    continue
                # назва на Толоці буває інша, ніж збережена в нас: якщо всі названі в ній серії вже є, файл не берем
                if force is None and kino_auto_state.title_covered(title, kino_have_eps(it)):
                    kino_auto_state.write(db, it["id"], it["src"], title, "have_all")
                    continue
                kino_auto_state.write(db, it["id"], it["src"], title, "checking")
                src = await kino_engine.resolve(it["src"], c)
                h = kino_engine.torrent_info(src["torrent"])["hash"]
                if any(x["hash"] == h for x in kino_engine.group_items(db, it, ("ready", "downloading", "processing"))):
                    KINO_AUTO_SEEN[it["id"]] = title
                    kino_auto_state.write(db, it["id"], it["src"], title, "same_torrent")
                    continue
                have = kino_have_eps(it)
                last = max(have, default=(0, 0))     # лише ті, що вийшли після останньої нашої (старі сезони,
                new = set()                          # які свідомо не качали, не чіпаємо)
                for nm in kino_engine.torrent_files(src["torrent"]):
                    s_, e_ = kino.episode_of(nm)
                    if kino.is_video(nm) and e_ and (s_ or 1, e_) > last and (s_ or 1, e_) not in have:
                        new.add((s_ or 1, e_))
                if not new:
                    KINO_AUTO_SEEN[it["id"]] = title
                    kino_auto_state.write(db, it["id"], it["src"], title, "no_new", [])
                    continue
                eps = [f"S{s_:02d}E{e_:02d}" for s_, e_ in sorted(new)]
                kino_auto_state.write(db, it["id"], it["src"], title, "found", eps)
                src["grp"] = grp
                tm = {"id": it["tmdb_id"], "poster": it["poster"], "overview": it["overview"], "title": it["title"],
                      "year": it["year"], "kind": "series"}
                iid = None
                try:
                    iid = await kino_engine.add(db, it["guild_id"], it["added_by"], src, tm)
                    res = await kino_engine.finish(db, iid, announce=False)
                    if res.get("state") != "choosing":
                        raise kino.KinoError(res.get("error") or "не вийшло взяти список серій")
                    pick = json.loads(kino_item(iid)["pick"] or "[]")
                    chosen = [p["index"] for p in pick if p.get("episode") and ((p.get("season") or 1), p["episode"]) in new]
                    if not chosen:
                        kino_abandon(iid, "Не знайдено нових серій у списку файлів. Оригінал збережено.")
                        KINO_AUTO_SEEN[it["id"]] = title
                        continue
                    await kino_engine.start(db, iid, chosen, announce=True, auto=True)
                except kino.NoSpace as e:
                    kino_auto_state.write(db, it["id"], it["src"], title, "no_space", eps)
                    if iid and kino_item(iid) and kino_item(iid)["state"] in KINO_ACTIVE:
                        kino_abandon(iid, "Недостатньо місця для нових серій. Роздачу збережено.")
                    if time.time() - KINO_AUTO_WARNED.get(it["id"], 0) > 86400:
                        KINO_AUTO_WARNED[it["id"]] = time.time()
                        ch = bot.get_channel(it["channel_id"] or 0)
                        if ch:
                            try:
                                await ch.send(f"🔁 Вийшли нові серії **{it['title']}**, але бракує місця. {e}\n"
                                              f"Звільни: {WEB_URL}/kino/space — я спробую ще раз.",
                                              allowed_mentions=discord.AllowedMentions.none())
                            except discord.HTTPException:
                                pass
                    continue
                # перевіряти далі — новий запис (у ньому вже нова назва роздачі)
                db.x("UPDATE kino_items SET auto_new=0 WHERE id!=? AND (grp=? OR (grp IS NULL AND hash=?))", (iid, grp, grp))
                kino_auto_state.write(db, iid, it["src"], title, "started", eps)
                log.info("kino auto: %s — нові серії %s → k%s", it["title"], sorted(new), iid)
            except (kino.KinoError, httpx.HTTPError, ValueError, KeyError) as e:
                kino_auto_state.fail(db, it["id"], it["src"], "refused" if kino_auto_state.is_refusal(str(e)) else "error")
                log.warning("kino auto %s: %s", it["id"], e)


async def kino_auto_run(force: dict[str, str] | None = None) -> None:
    KINO_AUTO["busy"] = True
    started, failed = int(time.time()), False
    try:
        await kino_auto_new(force)
    except Exception:
        failed = True
        log.exception("kino auto")
    finally:
        KINO_AUTO["busy"] = False
        for grp, val in (force or {}).items():      # запит виконано (або не вдалось — результат у kino_auto_checks)
            tried = kino_auto_state.last_try(db, grp)
            if not tried or tried["ts"] < started:  # час спроби потрібен сайту для паузи між перевірками, і коли вона невдала
                kino_auto_state.mark_try(db, grp, "error" if failed else "done")
            db.x("DELETE FROM meta WHERE key=? AND value=?", (kino_auto_state.REQUEST_PREFIX + grp, val))


SEED_BTNS = {"keep3": ("Лишити на 3 дні", discord.ButtonStyle.primary),
             "keep7": ("Лишити на 7 днів", discord.ButtonStyle.primary),
             "drop": ("Прибрати зараз", discord.ButtonStyle.danger)}


class SeedBtn(discord.ui.DynamicItem[discord.ui.Button], template=r"seedk:(?P<act>keep3|keep7|drop):(?P<h>[0-9a-fA-F]{40,64})"):
    """Кнопка під попередженням «роздачу приберемо за 12 год». Працює і після перезапуску бота."""

    def __init__(self, act: str, h: str):
        label, style = SEED_BTNS[act]
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"seedk:{act}:{h}"))
        self.act, self.h = act, h

    @classmethod
    async def from_custom_id(cls, inter: discord.Interaction, item: discord.ui.Button, match: re.Match):
        return cls(match["act"], match["h"])

    async def callback(self, inter: discord.Interaction):
        if not (isinstance(inter.user, discord.Member) and kino_allowed(inter.user)):
            return await inter.response.send_message("🔒 Це можуть лише учасники кіноклубу.", ephemeral=True)
        base = (inter.message.content or "").split("\n\n")[0]
        await inter.response.defer()                      # qBittorrent може відповідати довше за 3 с
        try:
            if self.act == "drop":
                kept = await kino_engine.drop_seed(db, self.h)
                tail = "🗑 Роздачу прибрано" + (", у кінозалі фільм лишається." if kept else ", файли видалено.")
            else:
                days = 3 if self.act == "keep3" else 7
                async with kino_engine._seed_action_lock:
                    if not any(t.get("hash") == self.h and kino_engine.SEED_TAG in (t.get("tags") or "").split(", ")
                               for t in await kino_engine.qbit().all()):
                        raise kino.KinoError("цієї роздачі вже немає")
                    until = kino_engine.seed_keep(db, self.h, days)
                tail = f"✅ Лишаю до <t:{until}:d>. Перед наступним автоматичним прибиранням знову попереджу."
        except kino.KinoError as e:
            tail = f"ℹ️ {e}"
        except httpx.HTTPError:
            return await inter.followup.send("⚠️ Не вдалося зв'язатися з торент-клієнтом. Спробуй ще раз за хвилину.",
                                             ephemeral=True)
        await inter.edit_original_response(
            content=f"{base}\n\n{tail}\n-# {discord.utils.escape_markdown(inter.user.display_name)}", view=None)


async def seed_film_embed(w: dict) -> discord.Embed | None:
    """Картка фільму (назва, посилання, постер) під попередженням про прибирання роздачі; без даних — None."""
    try:
        meta = await asyncio.wait_for(kino_engine.seed_meta(db, w.get("tid"), w["title"]), 20)
        film = kino_engine.seed_film(meta, w.get("tid"), w["title"])
    except Exception as e:  # noqa: BLE001 — картка другорядна, попередження мусить піти й без неї
        log.warning("seed film card: %s", e)
        return None
    if not film["url"] and not film["poster"]:
        return None
    name = (film["title"] or w["title"]) + (f" ({film['year']})" if film["year"] else "")
    e = discord.Embed(color=KINO_COLOR, title="🎬 " + name[:240], url=film["url"] or None)
    if film["poster"]:
        e.set_thumbnail(url=film["poster"])
    return e


async def seed_warn_send(gid: int) -> None:
    """Перед автоматичним прибиранням будь-якої роздачі — запит у кіноканал."""
    if not kino_engine.SEED_ON:
        return
    g = bot.get_guild(gid)
    s = db.settings(gid)
    ch = g.get_channel(s["kino_channel"]) if g and s and s["kino_channel"] else None
    if not ch:
        log.info("seed warn: кіноканал не налаштований — попереджень про роздачі не буде")
        return
    for w in await kino_engine.seed_warnings(db):
        title = discord.utils.escape_markdown(w["title"])[:100]
        after = "У кінозалі фільм лишається." if w["kept"] else "Фільму в кінозалі немає, тож файли теж зникнуть."
        v = discord.ui.View(timeout=None)
        for act in SEED_BTNS:
            v.add_item(SeedBtn(act, w["hash"]))
        film = await seed_film_embed(w)                 # мережа — до блокування кнопок
        async with kino_engine._seed_action_lock:
            # Кнопку могли натиснути, поки черга повідомлень очікувала на відправку.
            if (kino_engine.seed_notice_deadline(db, w["hash"], w["added"]) or
                    int(db.meta(f"seedkeep:{w['hash']}") or 0) > time.time() + kino_engine.SEED_WARN_H * 3600):
                continue
            if not any(t.get("hash") == w["hash"] and int(t.get("added_on") or 0) == w["added"]
                       and kino_engine.SEED_TAG in (t.get("tags") or "").split(", ")
                       for t in await kino_engine.qbit().all()):
                continue
            sent = await ch.send(f"🌱 **{title}** — планую прибрати з роздачі не раніше ніж через 12 годин, "
                          f"якщо нічого не натиснеш. Причина: {w['reason']}. "
                          f"Віддали {kino.gb(w['uploaded'])}. {after}\n\nЩо робимо?", view=v,
                          **({"embed": film} if film else {}),
                          allowed_mentions=discord.AllowedMentions.none())
            # Лише після успішної доставки. За помилки Discord наступний цикл спробує ще раз.
            db.set_meta(f"seednotice:{w['hash']}", json.dumps(
                {"added": w["added"], "until": int(time.time()) + kino_engine.SEED_WARN_H * 3600 + 1,
                 "reason": w["reason"], "message_id": getattr(sent, "id", None)}))


@tasks.loop(hours=3)
async def autoseed_loop():
    """Автороздача популярного з Толоки (до 20 ГБ) — для рейтингу акаунта кіноклубу."""
    gid = next((g.id for g in bot.guilds), None)
    if not gid:
        return
    try:
        await seed_warn_send(gid)
    except Exception:                                  # попередження ніколи не мусить гальмувати саму автороздачу
        log.exception("seed warn")
    try:
        for line in await kino_engine.autoseed(db, gid):
            log.info("%s", line)
    except (kino.KinoError, httpx.HTTPError, ValueError) as e:
        log.warning("autoseed: %s", e)


@autoseed_loop.before_loop
async def _autoseed_wait():
    await bot.wait_until_ready()
    await asyncio.sleep(120)


@tasks.loop(seconds=15)
async def kino_loop():
    """Прогрес завантажень, передача у воркер, готовність, роздача й прибирання оригіналів."""
    if not kino.configured():
        return
    if not KINO_AUTO["busy"] and bot.is_ready() and (asked := kino_auto_requests()):
        KINO_AUTO["busy"] = True                            # «Перевірити нові серії зараз» з сайту: перевіряємо лише ці серіали
        asyncio.create_task(kino_auto_run(asked))
    elif not KINO_AUTO["busy"] and time.monotonic() - KINO_AUTO["last"] > KINO_AUTO_EVERY and bot.is_ready():
        KINO_AUTO["last"] = time.monotonic()
        asyncio.create_task(kino_auto_run())                # нові серії — у фоні, щоб не гальмувати прогрес
    nowk = dt.datetime.now(TZ)
    if nowk.weekday() == 4 and nowk.hour >= 18 and not KINO_RECS["busy"] and bot.is_ready() and kino.TMDB_TOKEN:
        last = db.q("SELECT MIN(ts) AS t FROM kino_recs_post")
        if not last or not last[0]["t"] or time.time() - last[0]["t"] > 6 * 86400:
            asyncio.create_task(kino_recs_weekly())
    if KINO_CLEAN["task"] is None or KINO_CLEAN["task"].done():   # недоприбрані файли видалених — окремо, щоб
        KINO_CLEAN["task"] = asyncio.create_task(kino_clean_run())  # мовчазний воркер не гальмував прогрес
    # вибір релізу/серій кинули на півдорозі (вікно вибору живе годину) — прибрати, щоб можна було почати знову
    for it in db.q("SELECT id FROM kino_items WHERE state IN ('meta','choosing') AND ts<?", (now_ts() - 75 * 60,)):
        kino_abandon(it["id"], "Час вибору минув. Спробуй додати роздачу ще раз.")
    # почали з сайту — опублікувати картку в кінозалі
    for it in db.q("SELECT id, guild_id FROM kino_items WHERE channel_id=-1"):
        kino_set(it["id"], channel_id=None)
        g = bot.get_guild(it["guild_id"])
        if g:
            try:
                await kino_post(g, it["id"])
            except discord.HTTPException as e:
                log.warning("kino post %s: %s", it["id"], e)
    rows = db.q("SELECT * FROM kino_items WHERE state IN ('downloading','processing') OR seeding=1")
    if not rows:
        return
    try:
        torrents = {t["hash"]: t for t in await qbit().all()}
    except (kino.KinoError, httpx.HTTPError) as e:
        log.warning("kino qbit: %s", e)
        return
    async with httpx.AsyncClient() as c:
        for it in rows:
            it = kino_item(it["id"]) or it           # поки чекали на попередні, запис могли видалити
            t = torrents.get(it["hash"] or "")
            try:
                if it["state"] == "downloading":
                    if not t:
                        kino_set(it["id"], state="error", error="торент зник з qBittorrent")
                    elif t["state"] in ("error", "missingFiles"):
                        kino_set(it["id"], state="error", error=f"qBittorrent: {t['state']}")
                    elif t["progress"] >= 1 or t["state"] in ("uploading", "stalledUP", "queuedUP", "pausedUP",
                                                                 "stoppedUP", "forcedUP"):
                        await kino.worker("POST", "/prepare", c, json={"id": f"k{it['id']}", "files": kino_files(it, t),
                                                                              "big": True})   # 4K дозволено: воркер не відмовляє за розміром кадру
                        if (kino_item(it["id"]) or it)["state"] == "removed":   # видалили, поки відповідав воркер
                            await kino_engine.remove(db, it["id"])
                            continue
                        kino_set(it["id"], state="processing", pct=0, seeding=1, stage="queued", error=None,
                                 speed=0, eta=0)     # швидкість і час закачки тут уже ні до чого
                    else:
                        # картку в Discord оновлюємо, коли з минулого показу набіг 1% або минула хвилина
                        # (порівнювати з минулою перевіркою не можна: на великій роздачі за 15 с — 0,1%)
                        shown_pct, shown_ts = KINO_SHOWN.get(it["id"], (-1.0, 0.0))
                        paused = t["state"] in ("pausedDL", "stoppedDL")        # speed=-1 — позначка «на паузі» для сайту (kinoweb.item_status)
                        kino_set(it["id"], pct=t["progress"], speed=-1 if paused else t["dlspeed"], eta=0 if paused else t["eta"])
                        if abs(t["progress"] - shown_pct) < 0.01 and time.monotonic() - shown_ts < 60:
                            continue
                        KINO_SHOWN[it["id"]] = (t["progress"], time.monotonic())
                elif it["state"] == "processing":
                    st = await kino.worker("GET", f"/status?id=k{it['id']}", c)
                    if (kino_item(it["id"]) or it)["state"] == "removed":   # видалили, поки відповідав воркер
                        continue
                    if st.get("state") == "done":
                        kino_set(it["id"], state="ready", pct=1, ready_ts=now_ts(), stage=None,
                                 meta=json.dumps(st.get("meta") or {}, ensure_ascii=False))
                        g = bot.get_guild(it["guild_id"])
                        ch = bot.get_channel(it["channel_id"] or 0)
                        if g and ch:
                            sk = sorted({x["label"] for f in (st.get("meta") or {}).get("files", [])
                                         for x in f.get("skipped_audio") or []})
                            note = (f"\n-# 🔇 Без доріжок: {', '.join(sk)} — їх звук довелось би перестискати, "
                                    "а українська й так у порядку.") if sk else ""
                            fresh = kino_new_eps(it)
                            try:      # нема доступу до каналу — не валимо весь цикл кінозалу
                                one = bool(fresh) and ", " not in fresh and " і ще" not in fresh
                                await ch.send(f"<@{it['added_by']}> 🎬 **{it['title']}** — "
                                              + ((f"нова серія ({fresh}) готова!" if one else f"нові серії ({fresh}) готові!")
                                                 if fresh else "готовий!") + note,
                                              reference=ch.get_partial_message(it["msg_id"]) if it["msg_id"] else None,
                                              mention_author=False)
                            except discord.HTTPException as e:
                                log.warning("kino ready msg %s: %s", it["id"], e)
                    elif st.get("state") == "error":
                        # Оригінал потрібен для повторної підготовки, не видаляємо його при помилці воркера.
                        kino_set(it["id"], state="error", error=st.get("error"), stage="failed_processing")
                    elif st.get("state") == "unknown":            # воркер перезапускався — повторити
                        await kino.worker("POST", "/prepare", c, json={"id": f"k{it['id']}", "files": kino_files(it, t),
                                                                              "big": True})   # 4K дозволено: воркер не відмовляє за розміром кадру
                        continue
                    else:
                        new = (st.get("pct") or 0) / 100
                        phase = st.get("phase") or st.get("state")
                        if phase not in ("queued", "probing", "video", "subtitles", "intro", "outro"):
                            phase = None
                        eta, shown = int(st.get("eta") or 0), it["eta"] or 0      # старий воркер eta не дає
                        # картку чіпаємо, коли: +3%, новий етап або оцінка помітно змінилась (зʼявилась, зникла,
                        # на хвилину й на пʼяту частину)
                        if (abs(new - (it["pct"] or 0)) < 0.03 and phase == it["stage"]
                                and bool(eta) == bool(shown) and abs(eta - shown) < max(60, shown / 5)):
                            continue
                        kino_set(it["id"], pct=new, stage=phase, eta=eta)
                if it["seeding"] and it["state"] in ("ready", "error", "removed"):
                    # оригінал роздаємо завжди, поки фільм у кінозалі; зупиняють вручну (/kino/space),
                    # коли треба місце
                    # Збій або перезапуск не є дозволом видаляти оригінальну роздачу.
                    # Прибираємо тільки облік вже відсутнього торента.
                    done = not t and not kino_engine.being_readded(db, it["hash"])
                    if (t and it["state"] == "error" and it["stage"] != "failed_processing"
                            and (t.get("progress") or 0) <= 0 and now_ts() - (it["ts"] or 0) > 3600
                            and not kino_engine.torrent_shared(db, it["hash"], it["id"])):
                        # Покинута спроба без жодного скачаного байта: торент нічого не зберігає — знімаємо без файлів.
                        await qbit().delete(it["hash"], files=False)
                        done = True
                    if done:
                        kino_set(it["id"], seeding=0)
                    elif bot.is_ready() and it["id"] not in KINO_FRESH:   # раз після старту (кеш каналів уже є): картка могла застрягнути на «качається»
                        KINO_FRESH.add(it["id"])
                        await kino_refresh_msg(it["id"])
                    continue
            except (kino.KinoError, httpx.HTTPError, ValueError) as e:
                log.warning("kino item %s: %s", it["id"], e)
                continue
            await kino_refresh_msg(it["id"])


def kino_files(it, t) -> list[str]:
    """Шляхи файлів для воркера: тека торента (докачані серії лежать у теці попереднього запису)."""
    folder = os.path.basename(((t or {}).get("save_path") or "").rstrip("/")) or f"k{it['id']}"
    return [f"{folder}/{f['name']}" for f in json.loads(it["files"] or "[]")]


# ─── Фонові задачі: одна помилка не має зупиняти їх до рестарту ─────────────

def keep_running(loop: tasks.Loop) -> None:
    """Несподівана помилка в задачі: записати з трасуванням і запустити задачу знову.

    Бібліотека сама повторює лише мережеві збої, на решті цикл завершується назавжди. Пауза перед
    перезапуском не коротша за крок циклу, а після кількох збоїв поспіль росте: 30 с, 60 с, … до 15 хв."""
    step = (loop.hours or 0) * 3600 + (loop.minutes or 0) * 60 + (loop.seconds or 0)   # з time= тут 0
    fails = 0

    @loop.error
    async def restart_later(exc: BaseException) -> None:
        nonlocal fails
        fails = 1 if loop.current_loop else fails + 1     # були вдалі кроки — лічимо збої спочатку
        delay = max(step, min(30 * 2 ** min(fails - 1, 5), 900))
        log.error("фонова задача %s впала, перезапуск через %d с", loop.coro.__name__, delay, exc_info=exc)
        # стара задача завершиться з тією ж помилкою: вона вже в журналі, asyncio не має повторювати її
        asyncio.current_task().add_done_callback(lambda t: t.cancelled() or t.exception())
        await asyncio.sleep(delay)
        loop.restart()


for _obj in [*vars(srvmon).values(), *globals().values()]:
    if isinstance(_obj, tasks.Loop):
        keep_running(_obj)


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
