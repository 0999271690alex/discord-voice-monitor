"""Бот-адмін: окремий малий бот для керування сервером і модерації.

Що вміє:
  • /status — що працює: бот mon, сайт, музичний бот, кіно-воркер, qBittorrent, Jackett, Tailscale, пам'ять і диск.
  • /restart — перезапустити сервіс (з підтвердженням кнопкою); /logs — останні рядки журналу. Лише власник(и).
  • /clear, /mute, /unmute, /slowmode — модерація (кому дозволено — вирішують права Discord).
  • #ролі — панель кнопок: 📊 Статист і 🍿 Кінолох люди беруть самі (доступ дає сайт, див. web.py).
  • /role give|take — видати/забрати роль (лише власник, без небезпечних ролей).
  • #вітання — вітає новачків окремо від #загальний (і туди ж системні повідомлення Discord).
  • Антиспам: флуд, однакові повідомлення, масові згадки → тайм-аут і прибирання.
  • Журнал у закритий канал #адмін: видалені/змінені повідомлення, вхід/вихід, ролі, канали, бани, тайм-аути — і хто це зробив.

Запуск: systemd-сервіс voicemon-admin від окремого користувача adminbot (deploy/adminbot-setup.sh).
Налаштування (/etc/adminbot.env): ADMIN_TOKEN — токен цього бота; ADMIN_OWNER_IDS — хто може керувати сервером
(через кому; за замовчуванням — власник Discord-сервера); ADMIN_CHANNEL — назва каналу журналу (адмін).
Решту (адреса воркера, qBittorrent, Jackett, сайту) бере з .env бота mon.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import random
import re
import shutil
import time
from collections import defaultdict, deque

import discord
import httpx
from discord import app_commands

log = logging.getLogger("adminbot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

TOKEN = os.getenv("ADMIN_TOKEN", "")
OWNERS = {int(x) for x in re.findall(r"\d+", os.getenv("ADMIN_OWNER_IDS", ""))}
CHANNEL_NAME = os.getenv("ADMIN_CHANNEL", "адмін")
WORKER_URL = os.getenv("KINO_WORKER_URL", "").rstrip("/")
WORKER_TOKEN = os.getenv("KINO_WORKER_TOKEN", "")
QBIT_URL = os.getenv("QBIT_URL", "").rstrip("/")
JACKETT_URL = os.getenv("JACKETT_URL", "").rstrip("/")
WEB_URL = os.getenv("WEB_URL", "").rstrip("/")

# сервіс → (назва, systemd-юніт або None для воркера на CT102)
SERVICES = {
    "mon": ("🤖 Бот mon", "voicemon"),
    "web": ("🌐 Сайт", "voicemon-web"),
    "music": ("🎵 Музичний бот", "musicbot"),
    "worker": ("🎬 Кіно-воркер (CT102)", None),
    "admin": ("🛡️ Бот-адмін", "voicemon-admin"),
}
SYSTEMCTL = "/usr/bin/systemctl"
COLOR = 0x5865F2
RED, GREEN, ORANGE = 0xE74C3C, 0x2ECC71, 0xE67E22

# антиспам
FLOOD_N, FLOOD_S = 6, 6            # 6 повідомлень за 6 с
DUP_N, DUP_S = 4, 30               # 4 однакових за 30 с
MENTIONS_MAX = 6                   # згадок людей в одному повідомленні
SPAM_TIMEOUT = dt.timedelta(minutes=5)

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.moderation = True
bot = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
tree = app_commands.CommandTree(bot)
recent: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=20))
punished: dict[tuple[int, int], float] = {}


# ─── Допоміжне ──────────────────────────────────────────────────────────────

def is_owner(user: discord.abc.User, guild: discord.Guild | None) -> bool:
    return user.id in OWNERS or (not OWNERS and guild is not None and user.id == guild.owner_id)


async def run(*cmd: str, timeout: float = 20) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        return 124, "таймаут"
    return p.returncode or 0, out.decode(errors="replace")


async def unit_state(unit: str) -> tuple[str, int | None]:
    """(active/failed/…, коли запущено — unix-час або None)."""
    _, out = await run(SYSTEMCTL, "show", unit, "-p", "ActiveState", "-p", "ActiveEnterTimestampMonotonic")
    kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    mono = int(kv.get("ActiveEnterTimestampMonotonic") or 0)
    since = int(time.time() - (time.monotonic() - mono / 1e6)) if mono else None
    return kv.get("ActiveState", "?"), since


async def http_alive(c: httpx.AsyncClient, url: str, **kw) -> tuple[bool, dict | None]:
    """Чи відповідає (будь-яка HTTP-відповідь крім 5xx) і JSON, якщо є."""
    if not url:
        return False, None
    try:
        r = await c.get(url, timeout=6, **kw)
    except httpx.HTTPError:
        return False, None
    try:
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else None
    except ValueError:
        data = None
    return r.status_code < 500, data


async def worker(c: httpx.AsyncClient, method: str, path: str, **kw) -> httpx.Response | None:
    if not WORKER_URL:
        return None
    try:
        return await c.request(method, WORKER_URL + path, timeout=8,
                               headers={"Authorization": f"Bearer {WORKER_TOKEN}"}, **kw)
    except httpx.HTTPError:
        return None


def gb(n: float) -> str:
    return f"{n / 2**30:.1f} ГБ".replace(".", ",")


def admin_channel(guild: discord.Guild) -> discord.TextChannel | None:
    return discord.utils.get(guild.text_channels, name=CHANNEL_NAME)


async def ensure_channel(guild: discord.Guild) -> None:
    """Закритий канал журналу: бачать лише адміни (у кого право «Адміністратор») і цей бот."""
    if admin_channel(guild):
        return
    try:
        await guild.create_text_channel(
            CHANNEL_NAME, reason="Журнал бота-адміна",
            topic="Журнал модерації й стан сервера (бот-адмін). Бачать лише адміни.",
            overwrites={guild.default_role: discord.PermissionOverwrite(view_channel=False),
                        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                              embed_links=True, attach_files=True)})
        log.info("створив #%s у %s", CHANNEL_NAME, guild.name)
    except discord.HTTPException as e:
        log.warning("не вдалось створити #%s: %s", CHANNEL_NAME, e)


async def journal(guild: discord.Guild, text: str, color: int = COLOR, *, title: str | None = None) -> None:
    e = discord.Embed(description=text[:4000], color=color, timestamp=discord.utils.utcnow())
    if title:
        e.title = title
    await journal_embed(guild, e)


async def journal_embed(guild: discord.Guild, e: discord.Embed) -> None:
    ch = admin_channel(guild)
    if not ch:
        return
    try:
        await ch.send(embed=e)
    except discord.HTTPException:
        pass


def role_change_embed(e: discord.AuditLogEntry) -> discord.Embed:
    """Зміна ролей людини — картка: хто, що додали/зняли, ким і чому. Ролі за досягнення — як нагорода."""
    g = e.guild
    tid = getattr(e.target, "id", 0)
    member = g.get_member(tid) if tid else None
    added = [r for r in (getattr(e.after, "roles", []) or [])]
    removed = [r for r in (getattr(e.before, "roles", []) or [])]
    added = [g.get_role(r.id) or r for r in added]
    removed = [g.get_role(r.id) or r for r in removed]
    actor = e.user or (discord.Object(e.user_id) if e.user_id else None)
    actor_name = getattr(actor, "display_name", None) or getattr(actor, "name", None) or "хтось"
    name = member.display_name if member else str(getattr(e.target, "name", "") or tid)
    avatar = member.display_avatar.url if member else None

    def rname(r) -> str:
        return getattr(r, "name", None) or f"<@&{r.id}>"

    def rcolor(rs) -> int | None:
        for r in rs:
            c = getattr(getattr(r, "color", None), "value", 0)
            if c:
                return c
        return None
    ach = (e.reason or "").strip().lower().startswith("ролі за досягнення")
    if ach:
        if added and removed:
            title = "⬆️ Нова сходинка за досягнення"
            desc = (f"<@{tid}> піднімається: ~~{', '.join(rname(r) for r in removed)}~~ → "
                    f"**{', '.join(rname(r) for r in added)}**")
        elif added:
            title = "🏆 Нова роль за досягнення"
            desc = f"<@{tid}> отримує " + ", ".join(f"**{rname(r)}**" for r in added)
        else:
            title = "📉 Роль за досягнення знята"
            desc = f"<@{tid}> більше не " + ", ".join(f"**{rname(r)}**" for r in removed)
        em = discord.Embed(title=title, description=desc, color=rcolor(added) or 0xF1C40F,
                           timestamp=discord.utils.utcnow())
        em.set_footer(text=f"видав {actor_name} · автоматично за досягнення")
    else:
        color = GREEN if added and not removed else RED if removed and not added else ORANGE
        em = discord.Embed(title="🎭 Ролі змінено", description=f"Кому: <@{tid}>", color=color,
                           timestamp=discord.utils.utcnow())
        if added:
            em.add_field(name="➕ Додано", value="\n".join(f"<@&{r.id}>" for r in added)[:1000], inline=True)
        if removed:
            em.add_field(name="➖ Знято", value="\n".join(f"<@&{r.id}>" for r in removed)[:1000], inline=True)
        em.add_field(name="👮 Хто", value=who(actor), inline=False)
        if e.reason:
            em.add_field(name="📝 Причина", value=e.reason[:1000], inline=False)
    em.set_author(name=name, icon_url=avatar)
    if avatar:
        em.set_thumbnail(url=avatar)
    return em


def who(u: discord.abc.User | discord.Object | None) -> str:
    if u is None:
        return "хтось"
    return f"<@{u.id}>" + (f" ({u})" if isinstance(u, (discord.User, discord.Member)) else "")


def quote(text: str, n: int = 900) -> str:
    text = (text or "").strip()
    if not text:
        return "_(без тексту)_"
    text = text[:n] + ("…" if len(text) > n else "")
    return "\n".join("> " + line for line in text.splitlines())


# ─── Керування сервером (лише власник) ──────────────────────────────────────

owner_only = app_commands.default_permissions(administrator=True)


@tree.command(name="status", description="Що працює на сервері: боти, сайт, кіно, пам'ять і диск")
@owner_only
@app_commands.guild_only()
async def status_cmd(inter: discord.Interaction):
    if not is_owner(inter.user, inter.guild):
        return await inter.response.send_message("Це лише для власника сервера.", ephemeral=True)
    await inter.response.defer(ephemeral=True, thinking=True)
    lines, bad = [], 0
    for key, (name, unit) in SERVICES.items():
        if unit:
            st, since = await unit_state(unit)
            ok = st == "active"
            lines.append(f"{'🟢' if ok else '🔴'} {name} — {'працює' if ok else st}"
                         + (f" · з <t:{since}:R>" if ok and since else ""))
            bad += not ok
    async with httpx.AsyncClient() as c:
        r = await worker(c, "GET", "/health")
        if r is not None and r.status_code == 200:
            h = r.json()
            extra = " · 🎞️ перекодовує" if h.get("encoding") else ""
            extra += f" · черга {h['queue']}" if h.get("queue") else ""
            extra += f" · вільно {gb(h['free'])}" if h.get("free") else ""
            up = f" · з <t:{int(time.time() - h['up'])}:R>" if h.get("up") else ""
            lines.append(f"🟢 {SERVICES['worker'][0]} — працює{up}{extra}")
        else:
            lines.append(f"🔴 {SERVICES['worker'][0]} — не відповідає")
            bad += 1
        for name, url in (("🧲 qBittorrent", QBIT_URL + "/api/v2/app/version" if QBIT_URL else ""),
                          ("🔎 Jackett", JACKETT_URL + "/UI/Login" if JACKETT_URL else "")):
            ok, _ = await http_alive(c, url)
            lines.append(f"{'🟢' if ok else '🔴'} {name} — {'відповідає' if ok else 'не відповідає'}")
            bad += not ok
        ok, _ = await http_alive(c, "http://127.0.0.1:8080/healthz")
        pub, _ = await http_alive(c, WEB_URL + "/healthz") if WEB_URL.startswith("https") else (ok, None)
        lines.append(f"{'🟢' if pub else '🔴'} 🌍 Сайт з інтернету (Tailscale Funnel) — "
                     f"{'доступний' if pub else 'НЕ доступний'}")
        bad += not pub
    st, _ = await unit_state("tailscaled")
    lines.append(f"{'🟢' if st == 'active' else '🔴'} 🔐 Tailscale — {'працює' if st == 'active' else st}")
    bad += st != "active"
    mem = dict(line.split(":", 1) for line in open("/proc/meminfo"))
    total, avail = (int(mem[k].split()[0]) * 1024 for k in ("MemTotal", "MemAvailable"))
    disk = shutil.disk_usage("/")
    load = os.getloadavg()[0]
    up = float(open("/proc/uptime").read().split()[0])
    e = discord.Embed(title="🛡️ Стан сервера", color=GREEN if not bad else RED, description="\n".join(lines))
    e.add_field(name="🧠 Пам'ять", value=f"{gb(total - avail)} з {gb(total)}")
    e.add_field(name="💾 Диск", value=f"вільно {gb(disk.free)} з {gb(disk.total)}")
    e.add_field(name="⚙️ Навантаження", value=f"{load:.2f}".replace(".", ","))
    e.set_footer(text=f"Контейнер бота працює {int(up // 86400)} д {int(up % 86400 // 3600)} год")
    await inter.followup.send(embed=e, ephemeral=True)


class Confirm(discord.ui.View):
    def __init__(self, user_id: int, label: str, style=discord.ButtonStyle.danger):
        super().__init__(timeout=60)
        self.user_id, self.ok = user_id, None
        self.go.label = label
        self.go.style = style

    async def interaction_check(self, inter: discord.Interaction) -> bool:
        return inter.user.id == self.user_id

    @discord.ui.button(label="Так")
    async def go(self, inter: discord.Interaction, _b):
        self.ok = True
        await inter.response.defer()
        self.stop()

    @discord.ui.button(label="Скасувати", style=discord.ButtonStyle.secondary)
    async def no(self, inter: discord.Interaction, _b):
        self.ok = False
        await inter.response.defer()
        self.stop()


SERVICE_CHOICES = [app_commands.Choice(name=v[0], value=k) for k, v in SERVICES.items()]


@tree.command(name="restart", description="Перезапустити сервіс (з підтвердженням)")
@app_commands.describe(service="Що перезапустити")
@app_commands.choices(service=SERVICE_CHOICES)
@owner_only
@app_commands.guild_only()
async def restart_cmd(inter: discord.Interaction, service: app_commands.Choice[str]):
    if not is_owner(inter.user, inter.guild):
        return await inter.response.send_message("Це лише для власника сервера.", ephemeral=True)
    name, unit = SERVICES[service.value]
    warn = {"mon": "\n-# Якщо хтось саме вибирає реліз у Discord — його кнопки перестануть працювати.",
            "music": "\n-# Музика зупиниться, чергу треба буде запустити знову.",
            "admin": "\n-# Я сам перезапущусь і повернусь за кілька секунд."}.get(service.value, "")
    force = False
    if service.value == "web":
        _, jl = await run("journalctl", "-u", "voicemon-web", "--since", "-3 min", "--no-pager")
        if re.search(r"api/pos|m3u8|/ws/|/sw/|m4s", jl or ""):
            warn = "\n⚠️ **Хтось зараз дивиться кіно** — перезапуск обірве перегляд."
            force = True
    if service.value == "worker":
        async with httpx.AsyncClient() as c:
            r = await worker(c, "GET", "/health")
        if r is not None and r.status_code == 200 and r.json().get("encoding"):
            warn = "\n⚠️ **Зараз іде перекодування** — перезапуск його обірве, і фільм доведеться готувати знову."
            force = True
    view = Confirm(inter.user.id, "Перезапустити примусово" if force else "Перезапустити")
    await inter.response.send_message(f"Перезапустити **{name}**?{warn}", view=view, ephemeral=True)
    await view.wait()
    if not view.ok:
        return await inter.edit_original_response(content="Скасовано.", view=None)
    await inter.edit_original_response(content=f"⏳ Перезапускаю {name}…", view=None)
    await journal(inter.guild, f"🔄 {who(inter.user)} перезапускає **{name}**", ORANGE)
    if unit:
        rc, out = await run("sudo", "-n", SYSTEMCTL, "restart", unit, timeout=60)
        if rc:
            return await inter.edit_original_response(content=f"❌ Не вийшло: ```{out[-1500:]}```")
        await asyncio.sleep(4)
        st, _ = await unit_state(unit)
        ok = st == "active"
    else:
        async with httpx.AsyncClient() as c:
            r = await worker(c, "POST", "/restart", json={"force": force})
            if r is None or r.status_code != 200:
                return await inter.edit_original_response(
                    content="❌ Воркер не відповів." if r is None else f"❌ Воркер відмовив ({r.status_code}).")
            ok = False
            for _ in range(15):
                await asyncio.sleep(2)
                h = await worker(c, "GET", "/health")
                if h is not None and h.status_code == 200 and h.json().get("up", 99) < 60:
                    ok = True
                    break
    msg = f"✅ {name} перезапущено, працює." if ok else f"❌ {name} після перезапуску не піднявся — глянь /logs."
    await inter.edit_original_response(content=msg)
    await journal(inter.guild, msg, GREEN if ok else RED)


@tree.command(name="logs", description="Останні рядки журналу сервісу")
@app_commands.describe(service="Чий журнал", lines="Скільки рядків (за замовчуванням 30)")
@app_commands.choices(service=[c for c in SERVICE_CHOICES if c.value != "worker"])
@owner_only
@app_commands.guild_only()
async def logs_cmd(inter: discord.Interaction, service: app_commands.Choice[str],
                   lines: app_commands.Range[int, 5, 300] = 30):
    if not is_owner(inter.user, inter.guild):
        return await inter.response.send_message("Це лише для власника сервера.", ephemeral=True)
    await inter.response.defer(ephemeral=True, thinking=True)
    _, out = await run("journalctl", "-u", SERVICES[service.value][1], "-n", str(lines), "--no-pager",
                       "-o", "short-iso")
    out = re.sub(r"(?i)(token|key|secret|pass)\w*=\S+", r"\1=***", out)   # раптом щось таке потрапило в журнал
    if len(out) <= 1850:
        await inter.followup.send(f"**{SERVICES[service.value][0]}**```\n{out or '(порожньо)'}\n```", ephemeral=True)
    else:
        import io
        await inter.followup.send(f"**{SERVICES[service.value][0]}** — {lines} рядків", ephemeral=True,
                                  file=discord.File(io.BytesIO(out.encode()), filename=f"{service.value}.log"))


# ─── Модерація ──────────────────────────────────────────────────────────────

DURATIONS = {"5m": ("5 хвилин", 5), "10m": ("10 хвилин", 10), "1h": ("1 годину", 60), "6h": ("6 годин", 360),
             "1d": ("1 добу", 1440), "1w": ("1 тиждень", 10080)}


@tree.command(name="clear", description="Видалити останні повідомлення в цьому каналі")
@app_commands.describe(amount="Скільки (1–100)", user="Лише від цієї людини")
@app_commands.default_permissions(manage_messages=True)
@app_commands.guild_only()
async def clear_cmd(inter: discord.Interaction, amount: app_commands.Range[int, 1, 100],
                    user: discord.Member | None = None):
    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        kw = {"check": (lambda m: m.author.id == user.id)} if user else {}
        gone = await inter.channel.purge(limit=amount if not user else 300, reason=f"/clear від {inter.user}", **kw)
    except discord.HTTPException as e:
        return await inter.followup.send(f"❌ Не вийшло: {e}", ephemeral=True)
    if user:
        gone = gone[:amount]
    await inter.followup.send(f"🧹 Видалено {len(gone)}.", ephemeral=True)
    await journal(inter.guild, f"🧹 {who(inter.user)} видаляє **{len(gone)}** повідомл. у {inter.channel.mention}"
                  + (f" від {who(user)}" if user else ""))


@tree.command(name="mute", description="Тайм-аут: людина не пише й не говорить певний час")
@app_commands.describe(user="Кого", duration="На скільки", reason="Причина (побачить у журналі)")
@app_commands.choices(duration=[app_commands.Choice(name=v[0], value=k) for k, v in DURATIONS.items()])
@app_commands.default_permissions(moderate_members=True)
@app_commands.guild_only()
async def mute_cmd(inter: discord.Interaction, user: discord.Member, duration: app_commands.Choice[str],
                   reason: str | None = None):
    name, minutes = DURATIONS[duration.value]
    try:
        await user.timeout(dt.timedelta(minutes=minutes), reason=f"{inter.user}: {reason or 'без причини'}")
    except discord.HTTPException as e:
        return await inter.response.send_message(
            f"❌ Не вийшло ({e.text or e}). Моя роль має бути вище за ролі цієї людини.", ephemeral=True)
    await inter.response.send_message(f"🔇 {user.mention} у тайм-ауті на {name}.", ephemeral=True)


@tree.command(name="unmute", description="Зняти тайм-аут")
@app_commands.default_permissions(moderate_members=True)
@app_commands.guild_only()
async def unmute_cmd(inter: discord.Interaction, user: discord.Member):
    try:
        await user.timeout(None, reason=f"зняв {inter.user}")
    except discord.HTTPException as e:
        return await inter.response.send_message(f"❌ Не вийшло: {e.text or e}", ephemeral=True)
    await inter.response.send_message(f"🔊 З {user.mention} знято тайм-аут.", ephemeral=True)


@tree.command(name="slowmode", description="Повільний режим у цьому каналі (0 — вимкнути)")
@app_commands.describe(seconds="Пауза між повідомленнями однієї людини, с")
@app_commands.default_permissions(manage_channels=True)
@app_commands.guild_only()
async def slowmode_cmd(inter: discord.Interaction, seconds: app_commands.Range[int, 0, 21600]):
    try:
        await inter.channel.edit(slowmode_delay=seconds, reason=f"/slowmode від {inter.user}")
    except discord.HTTPException as e:
        return await inter.response.send_message(f"❌ Не вийшло: {e.text or e}", ephemeral=True)
    await inter.response.send_message("🐢 Повільний режим вимкнено." if not seconds
                                      else f"🐢 Повільний режим: {seconds} с.", ephemeral=True)
    await journal(inter.guild, f"🐢 {who(inter.user)}: повільний режим у {inter.channel.mention} — "
                  + (f"{seconds} с" if seconds else "вимкнено"))


# ─── Ролі (лише власник) ────────────────────────────────────────────────────

# Ролі з такими правами бот не видає й не забирає — лише вручну в налаштуваннях сервера
DANGEROUS = discord.Permissions(administrator=True, ban_members=True, kick_members=True, manage_guild=True,
                                manage_roles=True, manage_channels=True, manage_webhooks=True,
                                moderate_members=True, mention_everyone=True)


def role_problem(guild: discord.Guild, role: discord.Role) -> str | None:
    if role.is_default():
        return "@everyone є в усіх — її не видають."
    if role.managed:
        return "Цією роллю керує Discord або інший бот (бустери, боти) — її не можна видати вручну."
    if role.permissions.value & DANGEROUS.value:
        bad = [n for n, v in role.permissions if v and getattr(DANGEROUS, n)]
        return f"Роль має небезпечні права ({', '.join(bad)}). Таку видавай лише вручну в налаштуваннях сервера."
    if role >= guild.me.top_role:
        return "Роль стоїть вище за мою — перетягни мою роль вище в налаштуваннях сервера."
    return None


role_group = app_commands.Group(name="role", description="Видати або забрати роль (лише власник)",
                                guild_only=True, default_permissions=discord.Permissions(administrator=True))


async def _role_change(inter: discord.Interaction, user: discord.Member, role: discord.Role, give: bool):
    if not is_owner(inter.user, inter.guild):
        return await inter.response.send_message("Це лише для власника сервера.", ephemeral=True)
    if (p := role_problem(inter.guild, role)):
        return await inter.response.send_message("❌ " + p, ephemeral=True)
    if (role in user.roles) == give:
        return await inter.response.send_message(
            f"У {user.mention} {'вже є' if give else 'й так нема'} ролі {role.mention}.", ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
    try:
        if give:
            await user.add_roles(role, reason=f"/role від {inter.user}")
        else:
            await user.remove_roles(role, reason=f"/role від {inter.user}")
    except discord.HTTPException as e:
        return await inter.response.send_message(f"❌ Не вийшло: {e.text or e}", ephemeral=True)
    verb = "видав" if give else "забрав"
    await inter.response.send_message(f"✅ {verb.capitalize()} {role.mention} {'для' if give else 'у'} {user.mention}.",
                                      ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    await journal(inter.guild, f"🏷️ {who(inter.user)} {verb} роль {role.mention} {'для' if give else 'у'} {who(user)}")


@role_group.command(name="give", description="Видати роль людині")
@app_commands.describe(user="Кому", role="Яку роль")
async def role_give(inter: discord.Interaction, user: discord.Member, role: discord.Role):
    await _role_change(inter, user, role, True)


@role_group.command(name="take", description="Забрати роль у людини")
@app_commands.describe(user="У кого", role="Яку роль")
async def role_take(inter: discord.Interaction, user: discord.Member, role: discord.Role):
    await _role_change(inter, user, role, False)


tree.add_command(role_group)


# ─── #ролі: ролі, які людина бере сама ──────────────────────────────────────
# Назви мають збігатися з web.py (STATIST_ROLE, KINOLOH_ROLE) — сайт шукає ролі за назвою.

ROLES_CHANNEL = "ролі"
PANEL_MARK = "self-roles v1"
KINOLOH_GB = float(os.getenv("KINOLOH_GB", "10"))
SELF_ROLES = {
    "statist": {
        "name": "📊 Статист", "color": 0x3498DB, "emoji": "📊", "label": "Статист",
        "short": "дивитись статистику сервера на сайті",
        "can": ["бачити сайт статистики: хто скільки сидить у войсі, графіки, рекорди, досягнення, "
                "ігри, історію, профілі", "прив'язати **свої** ігрові акаунти (Steam / CS2, World of Tanks, PUBG) — "
                "сторінка «Ігрові акаунти»"],
        "cant": ["змінювати щось на сайті: чужі акаунти, дні народження, налаштування",
                 "заходити в кінозал (для нього — 🍿 Кінолох)"],
        "where": "/",
    },
    "kinoloh": {
        "name": "🍿 Кінолох", "color": 0xE67E22, "emoji": "🍿", "label": "Кінолох",
        "short": "кінозал: дивитись і додавати фільми",
        "can": ["дивитись усе в кінозалі (браузер, телефон, ТВ-застосунок)",
                "ставити оцінки й реакції, вести «Мій список», кидати фільми в рулетку",
                f"додавати фільми й серіали — **до {KINOLOH_GB:g} ГБ за раз** (фільм у 1080p — зазвичай 2–6 ГБ; "
                "у серіалі вибираєш серії, щоб уклались)"],
        "cant": ["видаляти фільми, серії й роздачі (можна лише скасувати своє, поки воно не докачалось)",
                 "вмикати автоскачування нових серій",
                 "бачити статистику сервера (для неї — 📊 Статист)"],
        "where": "/kino",
    },
}


WELCOME_CHANNEL = "вітання"
GREETINGS = ["Хто це тут у нас? 👀", "О, свіжа кров! 🩸", "Нарешті! Ми тебе чекали 🎉", "Заходь, не соромся 😏",
             "Новий гравець увійшов у гру 🎮"]


async def ensure_welcome(g: discord.Guild) -> discord.TextChannel | None:
    """#вітання: тут бот вітає новачків (і сюди ж Discord пише про бусти), щоб не засмічувати #загальний."""
    ch = discord.utils.get(g.text_channels, name=WELCOME_CHANNEL)
    if not ch:
        try:
            ch = await g.create_text_channel(
                WELCOME_CHANNEL, reason="Вітання новачків окремо від #загальний",
                topic="Тут бот вітає всіх, хто зайшов на сервер. Писати можна — привітайся у відповідь 👋",
                overwrites={g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True)})
            log.info("створив #%s", WELCOME_CHANNEL)
        except discord.HTTPException as e:
            log.warning("не вдалось створити #%s: %s", WELCOME_CHANNEL, e)
            return None
    if g.system_channel != ch:                  # системні повідомлення (бусти) — сюди; «X зайшов» Discord — вимкнено,
        try:                                    # бо вітає бот (з підказкою про #ролі)
            flags = discord.SystemChannelFlags(join_notifications=False, premium_subscriptions=True,
                                               guild_reminder_notifications=False, join_notification_replies=False)
            await g.edit(system_channel=ch, system_channel_flags=flags, reason="Вітання — в окремому каналі")
        except discord.HTTPException as e:
            log.warning("системний канал: %s", e)
    return ch


async def welcome(m: discord.Member) -> None:
    ch = discord.utils.get(m.guild.text_channels, name=WELCOME_CHANNEL)
    if not ch:
        return
    roles = discord.utils.get(m.guild.text_channels, name=ROLES_CHANNEL)
    music = discord.utils.get(m.guild.text_channels, name="music")
    e = discord.Embed(color=GREEN, description=(
        f"## 👋 {random.choice(GREETINGS)}\n{m.mention}, вітаємо на **{m.guild.name}**! Ти в нас {m.guild.member_count}-й.\n\n"
        + (f"🎛️ **Візьми ролі в {roles.mention}** — там статистика сервера й кінозал, усе розписано.\n" if roles else "")
        + (f"🎵 Музика — у {music.mention}: `/play назва пісні`.\n" if music else "")
        + "🔊 Заходь у войс — там уся движуха."))
    e.set_thumbnail(url=m.display_avatar.url)
    try:
        await ch.send(content=m.mention, embed=e, allowed_mentions=discord.AllowedMentions(users=[m]))
    except discord.HTTPException as e2:
        log.warning("вітання: %s", e2)


def role_text(key: str) -> str:
    r = SELF_ROLES[key]
    site = f"\n🔗 {WEB_URL}{r['where']}" if WEB_URL else ""
    return (f"**{r['name']}** — {r['short']}.{site}\n"
            + "".join(f"\n✅ {x}" for x in r["can"]) + "".join(f"\n🚫 {x}" for x in r["cant"]))


def boss(g: discord.Guild | None) -> str:
    """Кого кликати, коли потрібна людина: перший з ADMIN_OWNER_IDS або власник сервера."""
    uid = min(OWNERS) if OWNERS else (g.owner_id if g else 0)
    return f"<@{uid}>" if uid else "власника сервера"


def panel_embed(g: discord.Guild | None = None) -> discord.Embed:
    e = discord.Embed(title="🎛️ Ролі на вибір", color=COLOR, description=(
        "Тисни кнопку — роль додасться. Ще раз — зніметься. Ролі незалежні: можна взяти обидві.\n\n"
        + "\n\n".join(role_text(k) for k in SELF_ROLES)
        + "\n\n**Як зайти на сайт**\n"
        "1. Відкрий посилання вище й увійди через Discord (кнопка «Увійти»).\n"
        "2. Якщо щойно взяв(-ла) роль, а пише «немає доступу» — зачекай до 5 хвилин і онови сторінку.\n"
        f"3. Відео в кінозалі найшвидше йде через **Tailscale** — за доступом пиши {boss(g)}. Без нього теж працює, "
        "але повільніше.\n\n"
        f"Інші ролі (кіноклуб, адмінка) — пиши {boss(g)}."))
    e.set_footer(text=PANEL_MARK)
    return e


async def toggle_self_role(inter: discord.Interaction, key: str) -> None:
    g, m = inter.guild, inter.user
    if not g or not isinstance(m, discord.Member):
        return await inter.response.send_message("Це працює лише на сервері.", ephemeral=True)
    role = discord.utils.get(g.roles, name=SELF_ROLES[key]["name"])
    if not role:
        return await inter.response.send_message(f"Ролі ще немає — напиши {boss(g)}.", ephemeral=True)
    try:
        if role in m.roles:
            await m.remove_roles(role, reason="зняв(-ла) сам(-а) у #ролі")
            await inter.response.send_message(f"Роль **{role.name}** знято.", ephemeral=True)
            await journal(g, f"🎛️ {who(m)} зняв(-ла) з себе {role.mention}")
        else:
            await m.add_roles(role, reason="взяв(-ла) сам(-а) у #ролі")
            await inter.response.send_message(
                "Готово! Тепер у тебе " + role_text(key) + "\n\n_Сайт підхопить роль протягом 5 хвилин._", ephemeral=True)
            await journal(g, f"🎛️ {who(m)} взяв(-ла) {role.mention}")
    except discord.HTTPException as e:
        await inter.response.send_message(f"❌ Не вийшло: {e.text or e}. Напиши {boss(g)}.", ephemeral=True)


class RolePanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for key, r in SELF_ROLES.items():
            b = discord.ui.Button(label=r["label"], emoji=r["emoji"], style=discord.ButtonStyle.secondary,
                                  custom_id=f"selfrole:{key}")
            b.callback = (lambda k: lambda inter: toggle_self_role(inter, k))(key)
            self.add_item(b)
        mine = discord.ui.Button(label="Мої ролі", emoji="👤", style=discord.ButtonStyle.primary, custom_id="selfrole:mine")
        mine.callback = self.mine
        self.add_item(mine)

    async def mine(self, inter: discord.Interaction):
        have = [k for k, r in SELF_ROLES.items() if discord.utils.get(inter.user.roles, name=r["name"])]
        text = ("\n\n".join(role_text(k) for k in have) if have
                else "У тебе поки немає жодної з цих ролей — тисни кнопку, щоб узяти.")
        await inter.response.send_message(text, ephemeral=True)


async def ensure_self_roles(g: discord.Guild) -> None:
    """Ролі без жодних прав у Discord (доступ дає сайт) + канал #ролі з панеллю кнопок."""
    for r in SELF_ROLES.values():
        if not discord.utils.get(g.roles, name=r["name"]):
            try:
                await g.create_role(name=r["name"], colour=discord.Colour(r["color"]), permissions=discord.Permissions.none(),
                                    mentionable=False, reason="Роль на вибір (#ролі)")
                log.info("створив роль %s", r["name"])
            except discord.HTTPException as e:
                log.warning("роль %s: %s", r["name"], e)
    ch = discord.utils.get(g.text_channels, name=ROLES_CHANNEL)
    if not ch:
        try:
            ch = await g.create_text_channel(
                ROLES_CHANNEL, reason="Ролі на вибір", topic="Тисни кнопку — отримаєш роль. Детально — у повідомленні.",
                overwrites={g.default_role: discord.PermissionOverwrite(view_channel=True, send_messages=False,
                                                                        add_reactions=False, create_public_threads=False),
                            g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True)})
        except discord.HTTPException as e:
            return log.warning("не вдалось створити #%s: %s", ROLES_CHANNEL, e)
    try:
        async for msg in ch.history(limit=30):
            if msg.author == g.me and msg.embeds and msg.embeds[0].footer.text == PANEL_MARK:
                return await msg.edit(embed=panel_embed(g), view=RolePanel())
        await ch.send(embed=panel_embed(g), view=RolePanel())
    except discord.HTTPException as e:
        log.warning("панель у #%s: %s", ROLES_CHANNEL, e)


# ─── Антиспам ───────────────────────────────────────────────────────────────

def spam_reason(key: tuple[int, int], msg: discord.Message) -> str | None:
    now = time.monotonic()
    text = re.sub(r"\s+", " ", (msg.content or "").lower()).strip()
    q = recent[key]
    q.append((now, msg.channel.id, msg.id, text))
    if len([1 for t, *_ in q if now - t <= FLOOD_S]) >= FLOOD_N:
        return f"флуд: {FLOOD_N}+ повідомлень за {FLOOD_S} с"
    if text and len([1 for t, _, _, x in q if now - t <= DUP_S and x == text]) >= DUP_N:
        return f"те саме повідомлення {DUP_N} рази за {DUP_S} с"
    if len({m.id for m in msg.mentions if not m.bot}) >= MENTIONS_MAX:
        return f"масові згадки ({len(msg.mentions)})"
    if msg.mention_everyone and not msg.channel.permissions_for(msg.author).mention_everyone:
        return "спроба @everyone"
    return None


@bot.event
async def on_message(msg: discord.Message):
    if msg.author.bot or not msg.guild or not isinstance(msg.author, discord.Member):
        return
    p = msg.channel.permissions_for(msg.author)
    if p.manage_messages or p.moderate_members or p.administrator:
        return                                              # модераторів не чіпаємо
    key = (msg.guild.id, msg.author.id)
    why = spam_reason(key, msg)
    if not why or time.monotonic() - punished.get(key, 0) < 60:
        return
    punished[key] = time.monotonic()
    ids = [(ch, mid) for t, ch, mid, _ in recent[key] if time.monotonic() - t <= DUP_S]
    recent[key].clear()
    try:
        await msg.author.timeout(SPAM_TIMEOUT, reason=f"антиспам: {why}")
        done = f"тайм-аут на {int(SPAM_TIMEOUT.total_seconds() // 60)} хв"
    except discord.HTTPException:
        done = "тайм-аут не вдався (моя роль нижче?)"
    removed = 0
    for ch_id, mid in ids:
        ch = msg.guild.get_channel(ch_id)
        try:
            await ch.get_partial_message(mid).delete()
            removed += 1
        except (discord.HTTPException, AttributeError):
            pass
    await journal(msg.guild, f"🚫 **Антиспам**: {who(msg.author)} у {msg.channel.mention} — {why}.\n"
                  f"{done}, прибрано повідомлень: {removed}.\n{quote(msg.content, 300)}", RED)


# ─── Журнал подій ───────────────────────────────────────────────────────────

@bot.event
async def on_message_delete(msg: discord.Message):
    if not msg.guild or msg.author.bot or (msg.channel and msg.channel.name == CHANNEL_NAME):
        return
    files = "".join(f"\n📎 {a.filename}" for a in msg.attachments)
    await journal(msg.guild, f"🗑️ Видалено повідомлення {who(msg.author)} у {msg.channel.mention}\n"
                  f"{quote(msg.content)}{files}", 0x95A5A6)


@bot.event
async def on_raw_bulk_message_delete(ev: discord.RawBulkMessageDeleteEvent):
    g = bot.get_guild(ev.guild_id) if ev.guild_id else None
    if g:
        await journal(g, f"🗑️ Масово видалено **{len(ev.message_ids)}** повідомл. у <#{ev.channel_id}>", 0x95A5A6)


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if not after.guild or after.author.bot or before.content == after.content:
        return
    await journal(after.guild, f"✏️ {who(after.author)} змінив(-ла) повідомлення у {after.channel.mention} "
                  f"([перейти]({after.jump_url}))\n**Було:**\n{quote(before.content, 700)}\n"
                  f"**Стало:**\n{quote(after.content, 700)}", 0x3498DB)


@bot.event
async def on_member_join(m: discord.Member):
    age = (discord.utils.utcnow() - m.created_at).days
    warn = " ⚠️ **новий акаунт!**" if age < 7 else ""
    await journal(m.guild, f"📥 Зайшов(-ла) {who(m)} · акаунту {age} дн.{warn}", GREEN)
    if not m.bot:
        await welcome(m)


@bot.event
async def on_member_remove(m: discord.Member):
    await journal(m.guild, f"📤 Вийшов(-ла) {who(m)}", 0x95A5A6)


A = discord.AuditLogAction
AUDIT = {
    A.ban: ("🔨", "банить"), A.unban: ("🕊️", "розбанює"), A.kick: ("👢", "кікає"),
    A.channel_create: ("📁", "створює канал"), A.channel_delete: ("🗑️", "видаляє канал"),
    A.channel_update: ("🛠️", "змінює канал"), A.role_create: ("🎭", "створює роль"),
    A.role_delete: ("🗑️", "видаляє роль"), A.role_update: ("🛠️", "змінює роль"),
    A.member_role_update: ("🎭", "змінює ролі"), A.guild_update: ("🏠", "змінює налаштування сервера"),
    A.invite_create: ("🔗", "створює запрошення"), A.webhook_create: ("🪝", "створює вебхук"),
    A.bot_add: ("🤖", "додає бота"), A.member_update: ("👤", "змінює учасника"),
    A.member_move: ("🔀", "перекидає з войсу"), A.member_disconnect: ("🔌", "викидає з войсу"),
}


@bot.event
async def on_audit_log_entry_create(e: discord.AuditLogEntry):
    if e.action not in AUDIT or (e.user_id == bot.user.id and e.action != A.member_update):
        return
    icon, verb = AUDIT[e.action]
    target = e.target
    tname = (target.mention if hasattr(target, "mention") else f"`{getattr(target, 'name', target)}`") if target else ""
    details = []
    if e.action == A.member_role_update:
        await journal_embed(e.guild, role_change_embed(e))
        return
    elif e.action == A.member_update:
        until = getattr(e.after, "timed_out_until", None)
        if until is not None or getattr(e.before, "timed_out_until", None) is not None:
            icon, verb = ("🔇", "дає тайм-аут") if until else ("🔊", "знімає тайм-аут з")
            if until:
                details.append(f"до <t:{int(until.timestamp())}:f>")
        elif getattr(e.after, "nick", None) is not None or getattr(e.before, "nick", None) is not None:
            icon, verb = "📝", "змінює нік"
            details.append(f"`{getattr(e.before, 'nick', None) or '—'}` → `{getattr(e.after, 'nick', None) or '—'}`")
        else:
            return
    elif e.action in (A.member_move, A.member_disconnect):
        n = getattr(e.extra, "count", 1)
        ch = getattr(e.extra, "channel", None)
        details.append(f"{n} осіб" + (f" → {ch.mention}" if ch and hasattr(ch, "mention") else ""))
    elif e.action in (A.channel_update, A.role_update):
        keys = [k for k, _ in e.after] if e.after else []
        if keys:
            details.append("змінено: " + ", ".join(keys[:8]))
    if e.reason:
        details.append(f"причина: {e.reason}")
    color = RED if e.action in (A.ban, A.kick, A.channel_delete, A.role_delete) else ORANGE
    actor = e.user or (discord.Object(e.user_id) if e.user_id else None)
    await journal(e.guild, f"{icon} {who(actor)} {verb} {tname}".rstrip()
                  + ("\n" + "\n".join(details) if details else ""), color)


# ─── Запуск ─────────────────────────────────────────────────────────────────

# ─── «10й»: канал-пастка ─────────────────────────────────────────────────────
# Зайшов — миттєво викидає. Видалили — одразу з'являється знову. На 6-й спробі за годину не викидає,
# а кличе музичного бота YTBMSC, і той вмикає моторошну пісню (TRAP_SONG у /etc/adminbot.env).
TRAP_NAME = os.getenv("TRAP_CHANNEL", "10й")
TRAP_TRIES = int(os.getenv("TRAP_TRIES", "6"))
TRAP_SONG = os.getenv("TRAP_SONG", "https://youtu.be/SXzesmRa8y0")          # «Страшный крик звук», 17 с
TRAP_VOLUME = int(os.getenv("TRAP_VOLUME", "100"))                               # % для музичного бота
TRAP_WINDOW = 3600                       # спроби рахуються за останню годину
MUSIC_CTL = os.getenv("MUSIC_CTL_URL", "http://127.0.0.1:8765")
_trap_tries: dict[int, list[float]] = defaultdict(list)
_trap_tasks: set[asyncio.Task] = set()


TRAP_SAY = {          # що бот пише в чат «10й» на кожну спробу (на 1–4 — випадковий з варіантів)
    1: ["{m}, будь ласка, не заходь сюди. Хазяїн казав не заходити 🙏",
        "{m}, ой, сюди не можна. Хазяїн дуже просив нікого не пускати.",
        "{m}, тссс… Хазяїн казав: у «10й» не заходити. Ніколи."],
    2: ["{m}, знову ти? Хазяїн же просив — не заходити 😟",
        "{m}, ну навіщо? Сказано ж: сюди не можна.",
        "{m}, будь ласка… Хазяїн буде сердитись."],
    3: ["{m}, тут нічого немає. Чесно. Просто не заходь.",
        "{m}, втретє?.. Хазяїн знає, що ти тут був(-ла).",
        "{m}, я не жартую. Хазяїн казав не заходити."],
    4: ["{m}, останнє прохання: не заходь. Хазяїн не любить, коли сюди лізуть.",
        "{m}, зупинись. Ще трохи — і буде пізно.",
        "{m}, ти чуєш? Це вже не прохання."],
    5: ["{m}… ти точно до цього готовий(-а)?"],
    6: ["{m}, я тебе попереджав."],
}
TRAP_SAY_TTL = 90                         # секунд, потім повідомлення зникає


async def trap_say(ch, m: discord.Member, n: int) -> None:
    text = random.choice(TRAP_SAY[min(n, 6)]).format(m=m.mention)
    try:
        await ch.send(text, delete_after=TRAP_SAY_TTL, allowed_mentions=discord.AllowedMentions(users=[m]))
    except discord.HTTPException as e:
        log.warning("10й: не вийшло написати в чат: %s", e)


async def trap_later_kick(m: discord.Member, after: int = 360) -> None:
    """Підстраховка: якщо музичний бот так і не вийшов (пісня зависла) — викинути через 6 хв."""
    await asyncio.sleep(after)
    if m.id in _ambush:                       # його зараз тримає засідка — вона сама поверне
        return
    if m.voice and is_trap(m.voice.channel):
        try:
            await m.move_to(None, reason="10й: час вийшов")
        except discord.HTTPException:
            pass


def is_trap(ch) -> bool:
    return isinstance(ch, (discord.VoiceChannel, discord.StageChannel)) and ch.name == TRAP_NAME


# Музичного бота впізнаємо за id: MUSIC_BOT_ID з env, а bot_id з відповіді /trap чи /trap/check — головніший
# (якщо різняться — попередження в лог і беремо той, що прийшов). Так лише ВІН, виходячи з «10й», завершує
# пісню, і лише його розглушуємо; інші боти (voice-monitor тощо) нічого не зачіпають. Поки id невідомий
# (після перезапуску, до першої відповіді) — бот-гілка мовчить, людей прибере підстраховка.
_music_bot_id = int(os.getenv("MUSIC_BOT_ID", "").strip() or "0") if os.getenv("MUSIC_BOT_ID", "0").strip().isdigit() else 0


async def music_post(payload: dict, path: str = "/trap", timeout: float = 30) -> tuple[int, dict]:
    """POST музичному боту. Повертає (HTTP-код, JSON-тіло); (0, {}) — не відповів. Запам'ятовує bot_id.
    Таймаут 30 с: бот шукає трек до 12 с, плюс заходить у канал."""
    global _music_bot_id
    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{MUSIC_CTL}{path}", json=payload)
    except httpx.HTTPError as e:
        log.warning("10й: музичний бот не відповів (%s): %s", path, e)
        return 0, {}
    try:
        j = r.json()
        j = j if isinstance(j, dict) else {}
    except ValueError:
        j = {}
    try:
        bid = int(j.get("bot_id") or 0)
    except (ValueError, TypeError):
        bid = 0
    if bid and bid != _music_bot_id:
        if _music_bot_id:
            log.warning("10й: музичний бот відповів з id %s, а очікували %s (MUSIC_BOT_ID?) — беру %s",
                        bid, _music_bot_id, bid)
        else:
            log.info("10й: музичний бот — id %s (з відповіді %s)", bid, path)
        _music_bot_id = bid
    if r.status_code != 200:
        log.info("10й: музичний бот відповів на %s %s: %s", path, r.status_code, r.text[:200])
    return r.status_code, j


async def music_can_play(payload: dict) -> bool:
    """Суха перевірка на окремому шляху /trap/check: чи зможе музичний бот зараз грати. Нічого не вмикає.
    Старий бот без /trap/check відповість 404 → «не може» (людину не тягнемо)."""
    code, j = await music_post(payload, "/trap/check", timeout=20)
    return code == 200 and j.get("dry") is True


async def music_unmute(ch) -> None:
    """У «10й» пісню мають чути всі: якщо музичного бота заглушили на сервері — знімаємо
    (свій «заглушити для мене» не знімеш)."""
    x = ch.guild.get_member(_music_bot_id) if _music_bot_id else None
    if x and x.voice and x.voice.channel == ch and (x.voice.mute or x.voice.deaf):
        try:
            await x.edit(mute=False, deafen=False, reason="10й: пісню мають чути всі")
        except discord.HTTPException as e:
            log.warning("10й: не вийшло розглушити %s: %s", x, e)


async def trap_song(ch: discord.VoiceChannel) -> bool:
    code, _ = await music_post({"guild": ch.guild.id, "channel": ch.id, "query": TRAP_SONG, "volume": TRAP_VOLUME})
    ok = code == 200
    if ok:
        await music_unmute(ch)            # бот міг зайти раніше, ніж ми дізнались його id
    return ok


@bot.event
async def on_voice_state_update(m: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if m.bot:
        if not _music_bot_id or m.id != _music_bot_id:
            return                        # інші боти в «10й» нас не цікавлять
        if is_trap(after.channel):
            await music_unmute(after.channel)
        # музичний бот доспівав і вийшов з «10й» — хто там лишився (той, хто пройшов 6-й раз), теж геть
        if is_trap(before.channel) and before.channel != after.channel:
            w = _music_wait
            if w and w["armed"]:                      # вихід після нашого /trap = 200 — кінець нашої пісні
                w["ev"].set()
            for x in list(before.channel.members):
                if not x.bot and x.id not in _ambush:
                    try:
                        await x.move_to(None, reason="10й: пісня скінчилась")
                    except discord.HTTPException:
                        pass
        return
    if not is_trap(after.channel) or before.channel == after.channel or m.id in _ambush:
        return
    now = time.time()
    tries = _trap_tries[m.id] = [t for t in _trap_tries[m.id] if now - t < TRAP_WINDOW] + [now]
    k = len(tries)
    stage = 6 if k >= TRAP_TRIES else 5 if k == TRAP_TRIES - 1 else min(k, 4)   # 1–4 прохання, 5 «готовий?», 6 «попереджав»
    t = asyncio.create_task(trap_say(after.channel, m, stage))
    _trap_tasks.add(t)
    t.add_done_callback(_trap_tasks.discard)
    if len(tries) >= TRAP_TRIES:
        _trap_tries.pop(m.id, None)                 # далі — знову з першої спроби
        log.info("10й: %s зайшов %d-й раз — кличу музику", m, len(tries))
        if await trap_song(after.channel):
            t = asyncio.create_task(trap_later_kick(m))  # цього разу лишаємо: хай слухає, поки грає пісня
            _trap_tasks.add(t)
            t.add_done_callback(_trap_tasks.discard)
            return
    try:
        await m.move_to(None, reason=f"10й кусається (спроба {len(tries)})")
    except discord.HTTPException as e:
        log.warning("10й: не вийшло викинути %s: %s", m, e)


DEL_SAY = {          # що пише «10й», коли його видаляють — зловісно, не так, як на вхід (хто видалив — за аудитом)
    1: ["{m}, не варто було цього робити. Ти накличеш на себе біду.",
        "{m}… навіщо? Це так просто не минеться."],
    2: ["{m}, вдруге. Біда вже йде по твоєму сліду.",
        "{m}, чуєш кроки? Це по тебе."],
    3: ["{m}, утретє. Двері, які ти зачиняєш, відчиняються зсередини.",
        "{m}, щось прокинулось. І воно знає твоє ім'я."],
    4: ["{m}, зупинись, поки не пізно. Тінь уже стоїть за твоєю спиною.",
        "{m}, свічки гаснуть одна за одною. Лишилось дві."],
    5: ["{m}… догоряє остання свічка. Ще раз — і мітка ляже на тебе."],
    6: ["{m}, ти накликав(-ла). Відтепер на тобі **Чорна мітка**. 🖤"],
}
DEL_TRIES = 6
DEL_WINDOW = 24 * 3600                    # видалення рахуються за добу
BLACK_MARK = os.getenv("TRAP_ROLE", "Чорна мітка")
_del_tries: dict[int, list[float]] = defaultdict(list)


async def who_deleted(ch) -> discord.Member | None:
    await asyncio.sleep(1.5)              # запис в аудиті з'являється не миттєво
    try:
        async for e in ch.guild.audit_logs(limit=10, action=discord.AuditLogAction.channel_delete):
            if e.target and e.target.id == ch.id:
                return e.user if isinstance(e.user, discord.Member) else ch.guild.get_member(e.user.id) if e.user else None
    except discord.HTTPException as e:
        log.warning("10й: аудит недоступний: %s", e)
    return None


async def black_mark(m: discord.Member) -> None:
    await give_role(m, BLACK_MARK, 0x1B1B1F, "10й: шосте видалення каналу")
    mark_register(m)


@bot.event
async def on_guild_channel_delete(ch: discord.abc.GuildChannel):
    if not (is_trap(ch) or ch.id in _trap_ids):       # перейменований канал за назвою вже не впізнати — за id
        return
    if any(c.id != ch.id and c.name == TRAP_NAME for c in [*ch.guild.voice_channels, *ch.guild.stage_channels]):
        log.info("10й: видалено дублікат (%s), інший «%s» лишився — не відновлюю й не рахую", ch.id, TRAP_NAME)
        return                                        # двійник прибрали: пастка вже є, нову не клонуємо
    try:
        new = await ch.clone(name=TRAP_NAME, reason="10й не можна видалити 😈")
        trap_ids_add(new.id)
        log.info("10й: видалили — створив знову (%s)", new.id)
    except discord.HTTPException as e:
        log.warning("10й: не вийшло створити знову: %s", e)
        return
    try:                                  # не на своєму місці — не біда: рахуємо видалення все одно
        await new.edit(position=ch.position)
    except discord.HTTPException as e:
        log.warning("10й: не вийшло поставити на місце: %s", e)
    m = await who_deleted(ch)
    if m is None or m.bot:
        return
    now = time.time()
    tries = _del_tries[m.id] = [t for t in _del_tries[m.id] if now - t < DEL_WINDOW] + [now]
    k = len(tries)
    stage = 6 if k >= DEL_TRIES else 5 if k == DEL_TRIES - 1 else min(k, 4)
    if k >= DEL_TRIES:
        _del_tries.pop(m.id, None)
        await black_mark(m)
        log.info("10й: %s видалив канал %d-й раз — Чорна мітка", m, k)
    try:
        await new.send(random.choice(DEL_SAY[stage]).format(m=m.mention),
                       allowed_mentions=discord.AllowedMentions(users=[m]))
    except discord.HTTPException as e:
        log.warning("10й: не вийшло написати в чат: %s", e)


REN_SAY = {          # що пише «10й», коли його перейменовують: 7 ступенів, кожен гостріший за попередній
    1: ["{m}, а тобі було б класно, якби я тебе називав Антоном? Ото ж бо. Мене звати «10й»."],
    2: ["{m}, Антоне, перестань."],
    3: ["{m}, Антоне, я не жартую."],
    4: ["{m}, Антоне, це вже вчетверте. Моє ім'я не міняється."],
    5: ["{m}, Антоне, я починаю нервувати."],
    6: ["{m}, Антоне. Востаннє. Ти ж пам'ятаєш, що буває з тими, хто мене дратує?"],
    7: ["{m}, Антоне, ти мене взагалі чуєш? Гаразд. Тепер і я не зупинюсь: Антон, Антон, Антон."],
}
REN_TRIES = 7
REN_WINDOW = 24 * 3600                    # перейменування рахуються за добу
REN_SAY_TTL = 300
_ren_tries: dict[int, list[float]] = defaultdict(list)


async def who_renamed(ch) -> discord.Member | None:
    await asyncio.sleep(1.5)              # запис в аудиті з'являється не миттєво
    try:
        async for e in ch.guild.audit_logs(limit=10, action=discord.AuditLogAction.channel_update):
            if not e.target or e.target.id != ch.id or not e.user or e.user.bot:
                continue                  # чужий канал або це ми самі повертали ім'я
            nm = getattr(e.after, "name", None)
            if nm is not None and nm != TRAP_NAME:
                return e.user if isinstance(e.user, discord.Member) else ch.guild.get_member(e.user.id)
    except discord.HTTPException as e:
        log.warning("10й: аудит недоступний: %s", e)
    return None


# Id каналів-пасток пам'ятаємо окремо (файл): коли канал уже перейменований, за назвою його не впізнати,
# а Discord дозволяє лише 2 перейменування за 10 хв — тож повернути ім'я можна не одразу, а чекаючи.
_trap_ids: set[int] = set()
_ren_busy: set[int] = set()


def _ids_file() -> str:
    return os.path.join(os.path.dirname(MARK_STATE), "trap_ids.json")


def trap_ids_load() -> None:
    try:
        with open(_ids_file(), encoding="utf-8") as f:
            _trap_ids.update(int(x) for x in json.load(f))
    except (OSError, ValueError, TypeError):
        pass


def trap_ids_add(cid: int) -> None:
    if cid in _trap_ids:
        return
    _trap_ids.add(cid)
    try:
        os.makedirs(os.path.dirname(_ids_file()), exist_ok=True)
        with open(_ids_file(), "w", encoding="utf-8") as f:
            json.dump(sorted(_trap_ids), f)
    except OSError as e:
        log.warning("10й: не вдалось зберегти id каналу: %s", e)


async def ren_restore(ch) -> bool:
    """Повернути назву «10й». Discord обмежує перейменування каналу (2 за 10 хв) — тому пробуємо знову, доки не вийде."""
    if ch.id in _ren_busy:
        return True                       # вже повертаємо
    _ren_busy.add(ch.id)
    try:
        for _ in range(8):
            cur = ch.guild.get_channel(ch.id)
            if cur is None or cur.name == TRAP_NAME:
                return True
            try:
                await cur.edit(name=TRAP_NAME, reason="10й не можна перейменувати 😈")   # при ліміті discord.py сам чекає
                log.info("10й: ім'я повернуто")
            except discord.HTTPException as e:
                log.warning("10й: не вийшло повернути ім'я (%s), пробую ще", e)
                await asyncio.sleep(180)
        return False
    finally:
        _ren_busy.discard(ch.id)


async def ren_handle(ch) -> None:
    ok = await ren_restore(ch)
    m = await who_renamed(ch)
    if m is None or m.bot:
        return
    now = time.time()
    tries = _ren_tries[m.id] = [t for t in _ren_tries[m.id] if now - t < REN_WINDOW] + [now]
    k = min(len(tries), REN_TRIES)
    if len(tries) >= REN_TRIES:
        _ren_tries.pop(m.id, None)            # далі знову з першого
        t = asyncio.create_task(ren_signal(m))
        _trap_tasks.add(t)
        t.add_done_callback(_trap_tasks.discard)
    try:
        await ch.send(random.choice(REN_SAY[k]).format(m=m.mention), delete_after=REN_SAY_TTL,
                      allowed_mentions=discord.AllowedMentions(users=[m]))
    except discord.HTTPException as e:
        log.warning("10й: не вийшло написати в чат: %s", e)


RENAME_ROLE = os.getenv("TRAP_RENAME_ROLE", "Антон")   # має збігатися з bot.py (там вона дає приховану ачівку 🧻 Гандон)


async def ren_signal(m: discord.Member) -> None:
    """Сім перейменувань за добу: на кілька секунд даємо службову роль — voice-monitor побачить її в
    on_member_update і видасть приховану ачівку; потім забираємо, щоб нічого не світилося."""
    await give_role(m, RENAME_ROLE, 0x99AAB5, "10й: сьоме перейменування")
    await asyncio.sleep(6)
    role = discord.utils.get(m.guild.roles, name=RENAME_ROLE)
    if role and role in m.roles:
        try:
            await m.remove_roles(role, reason="10й: сигнал подано")
        except discord.HTTPException as e:
            log.warning("10й: не вийшло забрати службову роль: %s", e)


@bot.event
async def on_guild_channel_update(before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
    if not isinstance(after, (discord.VoiceChannel, discord.StageChannel)):
        return
    if before.name == TRAP_NAME:
        trap_ids_add(after.id)
    if after.id not in _trap_ids or after.name == TRAP_NAME or before.name == after.name:
        return
    t = asyncio.create_task(ren_handle(after))    # не блокуємо події: повернення імені може чекати ліміт Discord
    _trap_tasks.add(t)
    t.add_done_callback(_trap_tasks.discard)


# ─── Чорна мітка → засідка ──────────────────────────────────────────────────
# Протягом місяця після мітки, у випадковий момент (від 2 год до 20 днів), коли людина сидить у войсі, —
# бот затягує її в «10й», музичний бот грає MARK_SOUND з 25-ї по 51-шу секунду, потім людину повертає
# в канал, де вона була, і дає роль SKELETON (TRAP_SKELETON_ROLE, за замовчуванням «💀»). Раз на мітку. Мітку можна дати й вручну — теж спрацює.
MARK_SOUND = os.getenv("MARK_SOUND", "https://youtu.be/9kxlTnX3UA4")      # «Самые страшные звуки», 126 с
MARK_FROM, MARK_TO = 25, 51
MARK_VOLUME = int(os.getenv("MARK_VOLUME", "100"))
SKELETON = os.getenv("TRAP_SKELETON_ROLE", "💀")
MARK_MONTH = 30 * 86400
MARK_STATE = os.getenv("ADMIN_STATE", "/var/lib/adminbot/marks.json")
MARK_MAX_FAILS = 5                        # стільки зірваних засідок (людину вже затягли) — і мітку закриваємо;
                                          # «музичний бот зайнятий» не рахується — там межа лише місяць
MARK_RETRY = 1800
_ambush: set[int] = set()                 # кого зараз тримаємо в «10й» — не викидати
# Чекач поточної засідки: свій Event на кожен виклик. armed — наш /trap уже відповів 200; лише вихід музичного
# бота з «10й» після цього будить засідку (вихід після попередньої пісні, поки ми ще чекали відповіді, — ні).
_music_wait: dict | None = None


def marks_load() -> dict:
    try:
        with open(MARK_STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def marks_save(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(MARK_STATE), exist_ok=True)
        tmp = MARK_STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, MARK_STATE)
    except OSError as e:
        log.error("мітки: не вийшло зберегти %s: %s", MARK_STATE, e)


def mark_update(k: str, **fields) -> dict | None:
    """Перечитати файл, змінити лише мітку k, одразу зберегти. Так мітка, яку зареєстрували тим часом,
    не затреться, а падіння/перезапуск посеред проходу не повторить засідку."""
    d = marks_load()
    if k not in d:
        return None
    d[k].update(fields)
    marks_save(d)
    return d[k]


def mark_register(m: discord.Member) -> None:
    d = marks_load()
    k = f"{m.guild.id}:{m.id}"
    if k in d and not d[k].get("done"):
        return
    now = time.time()
    d[k] = {"marked": now, "due": now + random.randint(2 * 3600, 20 * 86400), "done": False}
    marks_save(d)
    log.info("мітки: %s отримав Чорну мітку, засідка після %s", m, dt.datetime.fromtimestamp(d[k]["due"]))


async def give_role(m: discord.Member, name: str, colour: int, why: str) -> None:
    g = m.guild
    role = discord.utils.get(g.roles, name=name)
    try:
        if role is None:
            role = await g.create_role(name=name, colour=discord.Colour(colour), hoist=False, mentionable=False, reason=why)
        if role not in m.roles:
            await m.add_roles(role, reason=why)
    except discord.HTTPException as e:
        log.warning("не вийшло дати роль %s → %s: %s", name, m, e)


async def _move_back(m: discord.Member, trap, back) -> None:
    if m.voice and m.voice.channel == trap:
        try:
            await m.move_to(back, reason="Чорна мітка: повертаємо")
        except discord.HTTPException:
            try:
                await m.move_to(None, reason="Чорна мітка: повернути не вийшло")
            except discord.HTTPException as e:
                log.warning("мітки: не вийшло забрати %s з «10й»: %s", m, e)


AMBUSH_DONE, AMBUSH_BUSY, AMBUSH_FAIL = "done", "busy", "fail"


async def ambush(m: discord.Member) -> str:
    """AMBUSH_DONE — відбулась; AMBUSH_BUSY — людину не чіпали (бот зайнятий/недоступний, людина не у войсі);
    AMBUSH_FAIL — зірвалась уже після того, як людину затягли (рахується в MARK_MAX_FAILS)."""
    global _music_wait
    g = m.guild
    back = m.voice.channel if m.voice else None
    trap = next((c for c in g.voice_channels if c.name == TRAP_NAME), None)
    if not back or not trap or back == trap:
        return AMBUSH_BUSY
    payload = {"guild": g.id, "channel": trap.id, "query": MARK_SOUND, "volume": MARK_VOLUME,
               "start": MARK_FROM, "seconds": MARK_TO - MARK_FROM}
    _ambush.add(m.id)
    w = None
    moved = False
    try:
        # спершу питаємо, чи музичний бот узагалі зможе грати, — і лише тоді тягнемо людину
        if not await music_can_play(payload):
            log.info("мітки: засідка на %s відкладена — музичний бот зайнятий/недоступний", m)
            return AMBUSH_BUSY
        w = _music_wait = {"ev": asyncio.Event(), "armed": False}
        await m.move_to(trap, reason="Чорна мітка")
        moved = True
        code, _ = await music_post(payload)
        if code != 200:                                  # передумав між перевіркою і запитом — одразу назад
            await _move_back(m, trap, back)
            log.info("мітки: засідка на %s зірвалась — повернув назад", m)
            return AMBUSH_FAIL
        w["armed"] = True
        await music_unmute(trap)
        try:
            await asyncio.wait_for(w["ev"].wait(), timeout=MARK_TO - MARK_FROM + 40)
        except asyncio.TimeoutError:
            pass
        await _move_back(m, trap, back)
        await give_role(m, SKELETON, 0xE8E4D8, "Чорна мітка: засідка в «10й»")
        log.info("мітки: засідка на %s — готово, роль %s", m, SKELETON)
        return AMBUSH_DONE
    except Exception as e:  # noqa: BLE001 — будь-яка помилка: людину не лишаємо в «10й»
        if isinstance(e, discord.HTTPException):
            log.warning("мітки: засідка на %s не вдалась: %s", m, e)
        else:
            log.exception("мітки: засідка на %s впала", m)
        try:
            await _move_back(m, trap, back)               # сам перевіряє, чи людина ще в «10й»
        except Exception:  # noqa: BLE001
            log.exception("мітки: не вийшло повернути %s після помилки", m)
        return AMBUSH_FAIL if moved else AMBUSH_BUSY      # не затягли (напр. вийшов з войсу) — не рахуємо
    finally:
        if _music_wait is w:
            _music_wait = None
        _ambush.discard(m.id)


async def marks_rescue(d: dict) -> None:
    """Після перезапуску: хто з незакритою міткою сидить у «10й» (засідку обірвало) — відключаємо з войсу,
    як і будь-кого, хто лізе в «10й». Повторної засідки одразу не буде: перед кожною засідкою due
    відсувається на 30 хв (див. marks_loop)."""
    for k, st in d.items():
        try:                                       # одна бита мітка не зупиняє решту
            if st.get("done"):
                continue
            gid, uid = map(int, k.split(":"))
            g = bot.get_guild(gid)
            m = g.get_member(uid) if g else None
            if m and m.id not in _ambush and m.voice and is_trap(m.voice.channel):
                await m.move_to(None, reason="Чорна мітка: засідку обірвав перезапуск")
                log.info("мітки: %s лишився в «10й» після перезапуску — відключив", m)
        except Exception as e:  # noqa: BLE001
            log.warning("мітки: rescue %s не вдався: %s", k, e)


async def marks_loop() -> None:
    await bot.wait_until_ready()
    first = True
    while not bot.is_closed():
        try:
            for g in bot.guilds:                   # мітку дали вручну — теж беремо в роботу
                role = discord.utils.get(g.roles, name=BLACK_MARK)
                for m in (role.members if role else []):
                    if f"{g.id}:{m.id}" not in marks_load():
                        mark_register(m)
            d = marks_load()
            if first:
                first = False
                await marks_rescue(d)
            now = time.time()
            for k, st in d.items():
                if st.get("done"):
                    continue
                if now - st["marked"] > MARK_MONTH:
                    mark_update(k, done=True)
                    continue
                if now < st["due"]:
                    continue
                gid, uid = map(int, k.split(":"))
                g = bot.get_guild(gid)
                m = g.get_member(uid) if g else None
                if not m:
                    continue
                v = m.voice
                if not v or not v.channel or v.channel.name == TRAP_NAME or (g.afk_channel and v.channel == g.afk_channel):
                    continue
                # «бронюємо» спробу ДО засідки: якщо бот впаде посеред неї — наступна не раніше ніж за 30 хв
                cur = mark_update(k, due=time.time() + MARK_RETRY)
                if not cur or cur.get("done"):
                    continue
                res = await ambush(m)
                if res == AMBUSH_DONE:
                    mark_update(k, done=True)
                    continue
                if res == AMBUSH_BUSY:                          # людину не чіпали — просто за пів години ще раз
                    mark_update(k, due=time.time() + MARK_RETRY)
                    continue
                fails = int(cur.get("fails", 0)) + 1           # зірвалась із людиною в «10й» — рахуємо
                if fails >= MARK_MAX_FAILS:
                    mark_update(k, fails=fails, done=True)
                    log.warning("мітки: засідка на %s не вдалась %d разів — мітку закрито", m, fails)
                else:
                    mark_update(k, fails=fails, due=time.time() + MARK_RETRY)
        except Exception:  # noqa: BLE001 — цикл не має падати
            log.exception("мітки: цикл")
        await asyncio.sleep(60)


@bot.event
async def on_ready():
    bot.add_view(RolePanel())                     # кнопки в #ролі працюють і після перезапуску
    if not getattr(bot, "_marks_task", None):
        bot._marks_task = asyncio.create_task(marks_loop())
    trap_ids_load()
    for g in bot.guilds:
        for ch in [*g.voice_channels, *g.stage_channels]:
            if ch.name == TRAP_NAME:
                trap_ids_add(ch.id)
            elif ch.id in _trap_ids:          # поки бот спав, його перейменували — повертаємо ім'я
                t = asyncio.create_task(ren_restore(ch))
                _trap_tasks.add(t)
                t.add_done_callback(_trap_tasks.discard)
        if not any(c.name == TRAP_NAME for c in [*g.voice_channels, *g.stage_channels]):
            try:                               # «10й» зник (видалили, поки бот не бачив) — створюємо знову
                cat = next((c.category for c in reversed(g.voice_channels) if c.category), None)   # у ту саму категорію, що й інші голосові
                nc = await g.create_voice_channel(TRAP_NAME, category=cat, reason="10й не можна видалити 😈")
                trap_ids_add(nc.id)
                log.info("10й: каналу не було — створив (%s)", nc.id)
            except discord.HTTPException as e:
                log.warning("10й: не вийшло створити канал: %s", e)
        await ensure_channel(g)
        await ensure_self_roles(g)
        await ensure_welcome(g)
        tree.copy_global_to(guild=g)
        try:
            await tree.sync(guild=g)
        except discord.HTTPException as e:
            log.warning("sync у %s: %s", g.name, e)
    perms = discord.Permissions(view_channel=True, send_messages=True, embed_links=True, attach_files=True,
                                read_message_history=True, manage_messages=True, manage_channels=True,
                                moderate_members=True, view_audit_log=True, manage_roles=True)
    log.info("готовий: %s на %d серверах. Запросити: %s", bot.user, len(bot.guilds),
             discord.utils.oauth_url(bot.user.id, permissions=perms,
                                     scopes=("bot", "applications.commands")))


@bot.event
async def on_guild_join(g: discord.Guild):
    await ensure_channel(g)
    await ensure_self_roles(g)
    tree.copy_global_to(guild=g)
    await tree.sync(guild=g)


def main() -> None:
    if not TOKEN:
        raise SystemExit("Нема ADMIN_TOKEN у /etc/adminbot.env — створи бота на discord.com/developers і впиши токен.")
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
