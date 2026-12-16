"""Моніторинг сервера: щоденний звіт і тривоги в закритий канал «🖥-сервер» (бачать ролі «ГЕЙ БОХ» і «Бох»).

Дані про залізо кладе в data/hoststats.json збирач на Proxmox (deploy/ozu-hoststats.py, кожні 10 хв).
Решта — звідси: кінозал (воркер, qBittorrent, Толока), голосові, діагностика плеєрів.
Підключення: bot.py → srvmon.setup(bot, db, kino, kino_engine) у setup_hook."""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import time

import discord
import httpx
from discord.ext import tasks

log = logging.getLogger("voicemon")
TZ = __import__("zoneinfo").ZoneInfo(os.getenv("TIMEZONE", "Europe/Kyiv"))
STATS = os.path.join(os.path.dirname(os.path.abspath(os.getenv("DB_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "voice.db"))), "hoststats.json")
REPORT_AT = dt.time(10, 0, tzinfo=TZ)
CHANNEL_NAME = "🖥-сервер"

_ctx: dict = {}


def setup(bot, db, kino, kino_engine) -> None:
    _ctx.update(bot=bot, db=db, kino=kino, eng=kino_engine)
    if not daily_report.is_running():
        daily_report.start()
    if not alert_loop.is_running():
        alert_loop.start()


# ─── дрібниці ───────────────────────────────────────────────────────────────

def gb(b) -> str:
    return f"{(b or 0) / 2**30:.1f} ГБ".replace(".", ",") if (b or 0) < 2**40 else f"{b / 2**40:.2f} ТБ".replace(".", ",")


def dur(sec: float) -> str:
    d, rest = divmod(int(sec), 86400)
    return (f"{d} дн " if d else "") + f"{rest // 3600} год"


def host() -> dict | None:
    try:
        with open(STATS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def guild():
    bot = _ctx["bot"]
    return bot.guilds[0] if bot.guilds else None


async def channel():
    """Закритий канал звітів; немає — створюємо (видно ролям «ГЕЙ БОХ» і «Бох», власнику й боту)."""
    db, g = _ctx["db"], guild()
    if not g:
        return None
    cid = db.meta("srvmon:channel")
    ch = g.get_channel(int(cid)) if cid and cid.isdigit() else None
    if ch:
        return ch
    over = {g.default_role: discord.PermissionOverwrite(view_channel=False),
            g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, embed_links=True)}
    # ролі, яким видно канал (адмінські «ГЕЙ БОХ» і «Бох»); змінити — meta srvmon:roles = «назва,назва»
    names = [x.strip() for x in (db.meta("srvmon:roles") or "ГЕЙ БОХ,Бох").split(",") if x.strip()]
    for r in g.roles:
        if r.name in names:
            over[r] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
    ids = [g.owner_id] + [int(x) for x in (db.meta("srvmon:extra") or "").split(",") if x.strip().isdigit()]
    for uid in ids:
        m = g.get_member(uid)
        if m:
            over[m] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
    try:
        ch = await g.create_text_channel(CHANNEL_NAME, overwrites=over, topic="Стан сервера: звіт щодня о 10:00 і тривоги",
                                         reason="моніторинг сервера")
        db.set_meta("srvmon:channel", ch.id)
        return ch
    except discord.HTTPException as e:
        log.warning("srvmon: не вдалося створити канал: %s", e)
        owner = g.get_member(g.owner_id)
        return await owner.create_dm() if owner else None


async def post(embed: discord.Embed) -> None:
    ch = await channel()
    if ch:
        try:
            await ch.send(embed=embed)
        except discord.HTTPException as e:
            log.warning("srvmon: %s", e)


def bad_sectors(d: dict) -> int:
    return sum(int(d.get(k) or 0) for k in ("realloc", "pending", "offline_unc"))


def cpu_temp(h: dict) -> float | None:
    t = h.get("temps") or {}
    return t.get("coretemp:Package id 0") or t.get("dell_smm:CPU")


# ─── тривоги (кожні 10 хв) ──────────────────────────────────────────────────

def problems(h: dict | None, db) -> list[tuple[str, str]]:
    """[(ключ, текст)] — що зараз не так."""
    if not h:
        return [("nostats", "Немає даних від збирача на Proxmox (файлу hoststats.json нема)")]
    out = []
    age = time.time() - h.get("ts", 0)
    if age > 1800:
        out.append(("stale", f"Збирач на Proxmox мовчить уже {int(age // 60)} хв — сервер завис або таймер став"))
    bat = h.get("battery") or {}
    if bat and not bat.get("ac"):
        out.append(("power", f"🔌 Сервер на батареї! Заряд {bat.get('capacity')}% — схоже, зникло світло"))
    ct = cpu_temp(h)
    if ct and ct >= 90:
        out.append(("cputemp", f"🌡 Процесор {ct:.0f} °C — перегрів (пил у вентиляторі?)"))
    for d in h.get("disks") or []:
        name = d.get("dev", "?").rsplit("/", 1)[-1]
        if d.get("passed") is False:
            out.append((f"smart:{name}", f"💀 Диск {name} ({d.get('model')}): SMART каже FAILED — копіюй важливе"))
        hdd = (d.get("rotation") or 0) > 0
        if d.get("temp") and d["temp"] >= (52 if hdd else 65):
            out.append((f"dtemp:{name}", f"🌡 Диск {name}: {d['temp']} °C — гарячий"))
        base = json.loads(db.meta(f"srvmon:base:{name}") or "{}")
        grew = [(k, base.get(k, 0), d.get(k) or 0) for k in ("realloc", "pending", "offline_unc", "uncorrect")
                if (d.get(k) or 0) > base.get(k, d.get(k) or 0)]
        if grew:
            txt = ", ".join(f"{k} {a}→{b}" for k, a, b in grew)
            out.append((f"sect:{name}:{txt}", f"⚠️ Диск {name}: з'явились нові погані сектори / помилки ({txt}). "
                                              "Це перший сигнал, що диск зношується — варто подумати про заміну"))
    for k, st in (h.get("services") or {}).items():
        if st != "active":
            out.append((f"svc:{k}", f"🛑 Служба {k} — {st}"))
    for k, v in (h.get("df") or {}).items():
        if v["size"] and v["used"] / v["size"] > 0.92:
            out.append((f"df:{k}", f"💾 {k} заповнено на {100 * v['used'] / v['size']:.0f}%"))
    m = h.get("mem") or {}
    if m.get("total") and m.get("avail", 0) / m["total"] < 0.08:
        out.append(("mem", f"🧠 Пам'яті майже нема: вільно {gb(m.get('avail'))}"))
    return out


def watching_recently(db, secs: int = 600) -> bool:
    """Хтось дивився за останні secs секунд: кінозал (kino_watch) або роздача (meta seedwatch:{hash}, її пише сайт
    раз на ~15 с, поки йде перегляд, — у kino_watch роздачі не потрапляють)."""
    now_ = time.time()
    try:
        if now_ - (db.q("SELECT MAX(ts) t FROM kino_watch")[0]["t"] or 0) <= secs:
            return True
        for r in db.q("SELECT value FROM meta WHERE key LIKE 'seedwatch:%'"):
            try:
                if any(now_ - (v.get("ts") or 0) <= secs for v in json.loads(r["value"] or "{}").values()):
                    return True
            except (ValueError, AttributeError, TypeError):
                continue
    except Exception as e:  # noqa: BLE001 — не знаємо, чи дивляться: безпечніше вважати, що так
        print("srvmon watching:", e)
        return True
    return False


@tasks.loop(minutes=10)
async def alert_loop():
    db = _ctx["db"]
    h = host()
    now_ = time.time()
    seen = json.loads(db.meta("srvmon:seen") or "{}")       # ключ → коли вперше побачили
    sent = json.loads(db.meta("srvmon:sent") or "{}")       # ключ → коли востаннє писали
    cur = problems(h, db)
    keys = {k for k, _ in cur}
    for k, txt in cur:
        seen.setdefault(k, now_)
        # служби й «мовчить» — лише якщо тримається 20+ хв (перезапуски при оновленні — не тривога)
        if (k.startswith("svc:") or k == "stale") and now_ - seen[k] < 1200:
            continue
        if now_ - sent.get(k, 0) > 12 * 3600:
            sent[k] = now_
            await post(discord.Embed(title="🚨 Сервер", description=txt, color=0xE5484D,
                                     timestamp=dt.datetime.now(dt.timezone.utc)))
    for k in list(seen):
        if k not in keys:
            if k in sent and now_ - sent[k] < 12 * 3600 and not k.startswith("sect:"):
                await post(discord.Embed(description=f"✅ Минуло: {k}", color=0x30A46C))
            seen.pop(k, None)
            sent.pop(k, None)
    try:                                     # сайт могли перезапустити, поки роздачі стояли на автопаузі — відновити
        quiet = not watching_recently(db)
        if quiet and db.meta("seed_hold") != "1" and db.meta("seed_paused") not in (None, "", "[]"):
            hs = json.loads(db.meta("seed_paused") or "[]")
            await _ctx["eng"].qbit().resume_many(hs)
            db.set_meta("seed_paused", "[]")
    except Exception as e:  # noqa: BLE001 — страховка, не ламає решту перевірок
        print("srvmon resume:", e)
    today = dt.datetime.now(TZ).strftime("%Y-%m-%d")
    try:
        dw = json.loads(db.meta(f"diskwatch:{today}") or "{}")
    except ValueError:
        dw = {}
    if dw.get("runmax", 0) >= 3 and db.meta("srvmon:diskwarn") != today:      # хвилина+ підряд диск не встигав
        db.set_meta("srvmon:diskwarn", today)
        await post(discord.Embed(title="🐢 Диск не встигає під час перегляду", color=0xF5A524,
                                 description=chr(10).join(disk_watch_lines(today))))
    db.set_meta("srvmon:seen", json.dumps(seen))
    db.set_meta("srvmon:sent", json.dumps(sent))
    if h:                                    # базові значення SMART: перший раз — запам'ятати, нові помилки — у звіт
        for d in h.get("disks") or []:
            name = d.get("dev", "?").rsplit("/", 1)[-1]
            if not db.meta(f"srvmon:base:{name}"):
                db.set_meta(f"srvmon:base:{name}", json.dumps({k: d.get(k) or 0 for k in
                                                               ("realloc", "pending", "offline_unc", "uncorrect")}))


@alert_loop.before_loop
async def _wait_alert():
    await _ctx["bot"].wait_until_ready()


# ─── щоденний звіт ──────────────────────────────────────────────────────────

async def kino_part() -> list[str]:
    kino, eng, db = _ctx["kino"], _ctx["eng"], _ctx["db"]
    lines = []
    try:
        d = await eng.disk()
        lim = kino.LIMIT_GB * 2**30
        lines.append(f"📚 Кінозал: {gb(d.get('library'))} готового + {gb(d.get('downloads'))} оригіналів "
                     f"(ліміт {gb(lim)}), вільно на диску {gb(d.get('free'))}")
    except Exception as e:  # noqa: BLE001 — звіт іде й без цього шматка
        lines.append(f"📚 Кінозал: воркер не відповів ({str(e)[:60]})")
    try:
        ss = (await eng.qbit().call("GET", "/sync/maindata")).json().get("server_state") or {}
        ul, dl = ss.get("alltime_ul") or 0, ss.get("alltime_dl") or 0
        prev = json.loads(db.meta("srvmon:qbit") or "{}")
        day = ""
        if prev.get("ul") is not None and ul >= prev["ul"]:
            day = f" · за добу ↑{gb(ul - prev['ul'])} ↓{gb(dl - prev['dl'])}"
        db.set_meta("srvmon:qbit", json.dumps({"ul": ul, "dl": dl}))
        lines.append(f"🌐 qBittorrent: усього роздано {gb(ul)}, скачано {gb(dl)}{day}")
        seeds = await eng.seed_list(db)
        if seeds:
            long_ = sum(1 for x in seeds if time.time() - x["added"] > eng.SEED_DAYS * 86400)
            lines.append(f"🌱 Роздавач: {len(seeds)} роздач, {gb(sum(x['size'] for x in seeds))}"
                         + (f", з них {long_} тримаємо довше 10 днів (добре віддають)" if long_ else ""))
    except Exception as e:  # noqa: BLE001
        lines.append(f"🌐 qBittorrent: не відповів ({str(e)[:60]})")
    try:
        async with httpx.AsyncClient() as c:
            me = await kino.worker("GET", "/toloka_me", c)
        lines.append(f"🏅 Толока: рейтинг {me.get('ratio')}, роздано {me.get('up')}, скачано {me.get('down')}"
                     + (f" · сьогодні ↑{me.get('up_today')}" if me.get("up_today") else ""))
    except Exception:  # noqa: BLE001
        pass
    day_ago = int(time.time()) - 86400
    # унікальні серії/фільми (одну серію дивились троє — це 1), окремо — роздачі (seedwatch:{hash} = {uid: {n, ts}})
    people = {r["uid"] for r in db.q("SELECT DISTINCT uid FROM kino_watch WHERE ts>?", (day_ago,))}
    uniq = db.q("SELECT COUNT(*) n FROM (SELECT DISTINCT item_id, n FROM kino_watch WHERE ts>?)", (day_ago,))[0]["n"]
    seeds = set()
    for r in db.q("SELECT key, value FROM meta WHERE key LIKE 'seedwatch:%'"):
        try:
            for uid, v in json.loads(r["value"] or "{}").items():
                if v.get("ts", 0) > day_ago:
                    seeds.add((r["key"], v.get("n")))
                    people.add(int(uid))
        except (ValueError, AttributeError):
            continue
    new = db.q("SELECT COUNT(*) n FROM kino_items WHERE ts>? AND state NOT IN ('error')", (day_ago,))[0]["n"]
    lines.append(f"🍿 За добу дивились {len(people)} людей: {uniq} різних фільмів/серій"
                 + (f" + {len(seeds)} з роздач" if seeds else "") + f", додано {new}")
    y = (dt.datetime.now(TZ) - dt.timedelta(days=1)).strftime("%Y-%m-%d")
    st, jp = db.meta(f"diag:{y}:stall"), db.meta(f"diag:{y}:jump")
    if st or jp:
        lines.append(f"🐢 Плеєри вчора: підвисань (чекали завантаження) {st or 0}, стрибків синхронізації {jp or 0}")
    sw, ns = db.meta(f"diag:{y}:seedweb"), db.meta(f"diag:{y}:nosound")
    if sw:
        lines.append(f"🌱 Роздачі в браузері вчора: підвисань/обривів {sw} (бета — якщо часто, щось не так зі звуком на льоту)")
    if ns:
        lines.append(f"🔇 «Нема звуку?» в програмі натискали {ns} раз(и)")
    lines += disk_watch_lines(y)
    return lines


def disk_watch_lines(day: str) -> list[str]:
    """Як почувався диск кінозалу, поки хтось дивився (заміри сайту кожні 20 с)."""
    try:
        a = json.loads(_ctx["db"].meta(f"diskwatch:{day}") or "{}")
    except ValueError:
        return []
    if not a.get("n"):
        return []
    avg = a["util"] / a["n"]
    pz = int(_ctx["db"].meta(f"seedpause:{day}") or 0)
    ok = a.get("runmax", 0) < 3 and avg < 60
    mins = a["n"] * 20 // 60
    return [f"{'✅' if ok else '⚠️'} Диск під час перегляду (~{mins} хв): зайнятий у середньому {avg:.0f}%, пік {a['umax']}%, "
            f"найдовше чекав читання {a['wmax']} мс, важких замірів {a['bad']} з {a['n']}"
            + ("" if ok else " — не встигає")
            + (f" · автопауза роздач спрацювала {pz} раз(и)" if pz else "")]


def voice_part() -> list[str]:
    db, g = _ctx["db"], guild()
    if not g:
        return []
    end = dt.datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    a, b = int((end - dt.timedelta(days=1)).timestamp()), int(end.timestamp())
    r = db.q("SELECT COUNT(DISTINCT user_id) p, COALESCE(SUM(MIN(COALESCE(end, ?), ?) - MAX(start, ?)), 0) s "
             "FROM sessions WHERE guild_id=? AND start < ? AND COALESCE(end, ?) > ?", (b, b, a, g.id, b, b, a))[0]
    return [f"🎙 Голосові вчора: {r['p']} людей, разом {r['s'] / 3600:.1f} год".replace(".", ",")]


def host_part(h: dict | None) -> list[tuple[str, str]]:
    if not h:
        return [("🖥 Залізо", "Немає даних від збирача на Proxmox")]
    m = h.get("mem") or {}
    bat = h.get("battery") or {}
    t = h.get("temps") or {}
    ct = cpu_temp(h)
    hw = [f"Працює {dur(h.get('uptime', 0))} · навантаження {h['load'][1]:.1f} з {h.get('cpus')} ядер".replace(".", ","),
          f"Пам'ять: вільно {gb(m.get('avail'))} з {gb(m.get('total'))}",
          f"Процесор {ct:.0f} °C" + (f" · вентилятор {t['dell_smm:fan']} об/хв" if t.get("dell_smm:fan") else "") if ct else ""]
    if bat:
        hw.append(f"{'🔌 від мережі' if bat.get('ac') else '🔋 НА БАТАРЕЇ'} · заряд {bat.get('capacity')}%"
                  + (f" · батарея тримає {bat['health']}% від нової" if bat.get("health") else ""))
    disks = []
    for d in h.get("disks") or []:
        hdd = (d.get("rotation") or 0) > 0
        ok = "✅" if d.get("passed") and not bad_sectors(d) else "⚠️" if d.get("passed") else "💀"
        bits = [f"{d.get('temp')} °C" if d.get("temp") else "", f"{d.get('hours')} год роботи" if d.get("hours") else "",
                f"погані сектори: {bad_sectors(d)}", f"помилки читання: {d['uncorrect']}" if d.get("uncorrect") else "",
                f"ресурс {d['wear_norm']}%" if not hdd and d.get("wear_norm") else ""]
        kind = "HDD SMR" if "SMR" in (d.get("family") or "") else "HDD" if hdd else "SSD"
        disks.append(f"{ok} **{d.get('model')}** ({kind}): " + ", ".join(x for x in bits if x))
    for k, v in (h.get("df") or {}).items():
        if v.get("size"):
            label = {"101:/": "контейнер бота", "102:/": "контейнер кіно", "102:/srv/kino": "диск кінозалу"}.get(k, k)
            disks.append(f"💾 {label}: {gb(v['used'])} з {gb(v['size'])} ({100 * v['used'] / v['size']:.0f}%)")
    svc = h.get("services") or {}
    down = [k for k, s in svc.items() if s != "active"]
    cts = " · ".join(f"{c['name']} {'🟢' if c['status'] == 'running' else '🔴'}" for c in h.get("cts") or [])
    return [("🖥 Залізо", "\n".join(x for x in hw if x)), ("💽 Диски", "\n".join(disks) or "—"),
            ("🧩 Служби", (f"усі {len(svc)} працюють ✅" if not down else "🛑 " + ", ".join(down)) + (f"\n{cts}" if cts else ""))]


async def build_report() -> discord.Embed:
    h = host()
    probs = problems(h, _ctx["db"])
    color = 0x30A46C if not probs else 0xF5A524
    e = discord.Embed(title="📊 Сервер за добу", color=color, timestamp=dt.datetime.now(dt.timezone.utc))
    e.description = ("Усе гаразд 👌" if not probs else "**Є на що глянути:**\n" + "\n".join(f"• {t}" for _, t in probs))
    for name, val in host_part(h):
        e.add_field(name=name, value=val[:1024], inline=False)
    e.add_field(name="🎬 Кінозал", value="\n".join(await kino_part())[:1024], inline=False)
    e.add_field(name="💬 Discord", value="\n".join(voice_part()) or "—", inline=False)
    try:
        size = os.path.getsize(os.getenv("DB_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "voice.db"))
    except OSError:
        size = 0
    e.set_footer(text=f"База бота {size / 2**20:.0f} МБ · дані про залізо кожні 10 хв з Proxmox" if size else
                 "Дані про залізо кожні 10 хв з Proxmox")
    return e


@tasks.loop(time=REPORT_AT)
async def daily_report():
    try:
        await post(await build_report())
    except Exception:  # noqa: BLE001
        log.exception("srvmon report")


@daily_report.before_loop
async def _wait_report():
    await _ctx["bot"].wait_until_ready()
