"""Ігрові акаунти на сайті (/games/accounts): прив'язати й відв'язати Steam (з нього ж CS2 і FACEIT),
World of Tanks і PUBG — те саме, що `/steam link`, `/wot link`, `/pubg link` у Discord.

Свої акаунти може змінювати кожен, хто бачить сайт; чужі — адміни («Керувати сервером»).
Підключається в кінці web.py (`import gamelinks`).
"""
from __future__ import annotations

import secrets
from urllib.parse import parse_qs, urlencode

import httpx
from fastapi import Request
from fastapi.responses import RedirectResponse

import kinoweb as K
import pubg
import steam
import web as W
import wot
from web import app, core, esc

URL = "/games/accounts"
GAMES = {
    "steam": ("🎮 Steam", "Steam + CS2 + FACEIT"),
    "wot": ("🪖 World of Tanks", "Танки"),
    "pubg": ("🍗 PUBG", "PUBG"),
}


def is_admin(uid: int) -> bool:
    m = W.dirs.members.get(uid)
    if not m:
        return False
    if uid == W.dirs.owner:
        return True
    perms = W.dirs.roles.get(W.guild_id(), 0)
    for r in m["roles"]:
        perms |= W.dirs.roles.get(r, 0)
    return bool(perms & W.ADMIN_BITS)


def links(game: str, gid: int, uid: int) -> list[dict]:
    """[{id, name, url, note}] — акаунти людини в одній грі."""
    if game == "steam":
        return [{"id": r["steam_id"], "name": r["persona"] or r["steam_id"], "url": steam.profile_url(r["steam_id"]),
                 "note": "" if r["public"] else "профіль закритий — ігри не видно"}
                for r in core.steam_links_of(gid, uid)]
    if game == "wot":
        return [{"id": str(r["account_id"]), "name": r["nickname"], "note": r["region"].upper(),
                 "url": wot.profile_url(r["account_id"], r["nickname"], r["region"])} for r in core.wot_links_of(gid, uid)]
    return [{"id": r["account_id"], "name": r["name"], "url": pubg.profile_url(r["name"]), "note": ""}
            for r in core.pubg_links_of(gid, uid)]


def ready(game: str) -> bool:
    return bool({"steam": steam.KEY, "wot": wot.APP_ID, "pubg": pubg.KEY}[game])


async def link(game: str, gid: int, uid: int, by: int, text: str) -> tuple[bool, str]:
    """Знайти акаунт і прив'язати. → (успіх, повідомлення)."""
    text = text.strip()[:200]
    if not text:
        return False, "Впиши нік або посилання."
    if not ready(game):
        return False, "Ця гра ще не підключена: адмін має вписати ключ API у .env бота."
    have = {a["id"] for a in links(game, gid, uid)}
    async with httpx.AsyncClient() as client:
        try:
            if game == "steam":
                sid = await steam.resolve(text, client)
                info = (await steam.summaries([sid], client)).get(sid) if sid else None
                if not sid or not info:
                    return False, ("Не знайшов такий профіль Steam. Встав посилання виду steamcommunity.com/id/нік "
                                   "або steamcommunity.com/profiles/7656…")
                found, table, col = (sid, info["persona"]), "steam_links", "steam_id"
            elif game == "wot":
                found = await wot.find(text, client)
                if not found:
                    return False, f"Не знайшов танкіста «{text}» на сервері {wot.REGION.upper()}. Перевір нік."
                table, col = "wot_links", "account_id"
            else:
                found = await pubg.find(text, client)
                if not found:
                    return False, f"Не знайшов «{text}» у PUBG (Steam). Нік треба точно як у грі, з великими й малими літерами."
                table, col = "pubg_links", "account_id"
            taken = core.db.q(f"SELECT user_id FROM {table} WHERE guild_id=? AND {col}=? AND user_id!=?",
                              (gid, found[0], uid))
            if taken:
                return False, f"Цей акаунт уже прив'язаний до {W.dirs.name(taken[0]['user_id'])}. Спершу відв'яжи його там."
            if str(found[0]) not in have and len(have) >= core.MAX_ACCOUNTS:
                return False, f"Уже {core.MAX_ACCOUNTS} акаунтів — це максимум."
            now = core.now_ts()
            if game == "steam":
                core.db.x("INSERT OR REPLACE INTO steam_links(guild_id, user_id, steam_id, linked_by, ts, persona, avatar,"
                          " public, library_ts) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0)",
                          (gid, uid, sid, by, now, info["persona"], info["avatar"], int(info["public"])))
                msg = f"Steam «{info['persona']}» прив'язано. Ігри почнуть записуватись протягом 2 хвилин."
                if not info["public"]:
                    msg += (" ⚠️ Профіль закритий: Steam → Профіль → Редагувати → Приватність → "
                            "«Інформація про ігри: Відкрита».")
                return True, msg
            if game == "wot":
                core.db.x("INSERT OR REPLACE INTO wot_links VALUES(?, ?, ?, ?, ?, ?, ?)",
                          (gid, uid, found[0], found[1], wot.REGION, by, now))
            else:
                core.db.x("INSERT OR REPLACE INTO pubg_links VALUES(?, ?, ?, ?, ?, ?)", (gid, uid, found[0], found[1], by, now))
            try:                                   # точка відліку статистики — одразу (як у боті)
                await (core.wot_snapshot(client, [found[0]]) if game == "wot" else core.pubg_snapshot(client, [found[0]]))
            except Exception:  # noqa: BLE001 — не страшно: бот сам підтягне за 20–30 хв
                pass
            return True, f"«{found[1]}» прив'язано. Статистика за тиждень рахується від цього моменту."
        except (httpx.HTTPError, steam.SteamError, wot.WotError, pubg.PubgError) as e:
            return False, f"Сервер гри не відповів: {e}"


def unlink(game: str, gid: int, uid: int, acc: str) -> str | None:
    a = next((a for a in links(game, gid, uid) if a["id"] == acc), None)
    if not a:
        return None
    if game == "steam":
        steam.unlink(core.db.c, (gid, uid, acc), core.now_ts())
        return a["name"]
    table, col = {"wot": ("wot_links", "account_id"),
                  "pubg": ("pubg_links", "account_id")}[game]
    core.db.x(f"DELETE FROM {table} WHERE guild_id=? AND user_id=? AND {col}=?",
              (gid, uid, int(acc) if game == "wot" else acc))
    return a["name"]


def target(request: Request, me: int) -> int:
    try:
        u = int(request.query_params.get("u", me))
    except ValueError:
        return me
    return u if u == me or (is_admin(me) and u in W.dirs.members) else me


def game_card(game: str, gid: int, uid: int, tok: str) -> str:
    title, _ = GAMES[game]
    accs = links(game, gid, uid)
    rows = "".join(
        f'<li><a href="{esc(a["url"])}" rel="noopener noreferrer" target="_blank">{esc(a["name"])}</a>'
        + (f' <span class="muted small">{esc(a["note"])}</span>' if a["note"] else "")
        + f'<form method="post" action="{URL}/del" class="gl-del"><input type="hidden" name="csrf" value="{esc(tok)}">'
          f'<input type="hidden" name="g" value="{game}"><input type="hidden" name="u" value="{uid}">'
          f'<input type="hidden" name="a" value="{esc(a["id"])}">'
          f'<button type="submit" title="Відв\'язати" aria-label="Відв\'язати {esc(a["name"])}">✕</button></form></li>'
        for a in accs)
    lst = f'<ul class="gl-list">{rows}</ul>' if accs else '<p class="muted">Поки нічого не прив\'язано.</p>'
    hint = {"steam": ("Посилання на профіль Steam або SteamID64", "steamcommunity.com/id/нік",
                      "CS2 і FACEIT бот бере з цього ж Steam — окремо прив'язувати не треба."),
            "wot": ("Нік у World of Tanks або посилання на профіль", "нік у танках",
                    f"Сервер {wot.REGION.upper()}. Великі й малі літери не важливі."),
            "pubg": ("Нік у PUBG точно як у грі", "Нік_у_PUBG", "PUBG розрізняє великі й малі літери.")}[game]
    if not ready(game):
        form = '<p class="muted small">Ще не підключено: адмін має вписати ключ API у <code>.env</code> бота.</p>'
    else:
        form = (f'<form method="post" action="{URL}" class="gl-add"><input type="hidden" name="csrf" value="{esc(tok)}">'
                f'<input type="hidden" name="g" value="{game}"><input type="hidden" name="u" value="{uid}">'
                f'<label class="sr" for="gl-{game}">{esc(hint[0])}</label>'
                f'<input id="gl-{game}" name="t" required maxlength="200" autocomplete="off" placeholder="{esc(hint[1])}">'
                f'<button class="btn sec" type="submit">Додати</button></form>'
                f'<p class="muted small">{esc(hint[2])}</p>')
    return f'<section class="card gl-card"><h2>{title}</h2>{lst}{form}</section>'


def everyone(gid: int, me: int, admin: bool) -> str:
    who: dict[int, dict[str, list[str]]] = {}
    for game in GAMES:
        tbl, nm = {"steam": ("steam_links", "persona"), "wot": ("wot_links", "nickname"), "pubg": ("pubg_links", "name")}[game]
        for r in core.db.q(f"SELECT user_id, {nm} n FROM {tbl} WHERE guild_id=? ORDER BY ts", (gid,)):
            who.setdefault(r["user_id"], {}).setdefault(game, []).append(r["n"] or "?")
    if not who:
        return ""
    trs = []
    for uid in sorted(who, key=lambda u: W.dirs.name(u).lower()):
        cells = "".join(f'<td data-label="{esc(GAMES[g][1].split(" ", 1)[-1])}"{"" if who[uid].get(g) else " data-none"}>'
                        f'{esc(", ".join(who[uid].get(g, []))) or "—"}</td>' for g in GAMES)
        edit = (f'<td><a href="{URL}?u={uid}">змінити</a></td>' if admin or uid == me else "<td></td>")
        trs.append(f"<tr><td>{W.who(uid)}</td>{cells}{edit}</tr>")
    return (f'<section class="card"><h2>Хто що прив\'язав</h2>'
            + W.table("Прив'язані акаунти", ["Людина"] + [GAMES[g][1] for g in GAMES] + [""], trs, "stats-links") + "</section>")


@app.get(URL)
async def accounts_page(request: Request):
    user, deny = await W.gate(request)
    if deny:
        return deny
    gid, me = W.guild_id(), user["id"]
    uid = target(request, me)
    admin = is_admin(me)
    tok = K.csrf_token(request)
    flash = request.session.pop("gl_flash", None)
    msg = (f'<p class="gl-flash {"ok" if flash[0] else "err"}" role="status">{"✅" if flash[0] else "⚠️"} {esc(flash[1])}</p>'
           if flash else "")
    whose = ("твої" if uid == me else f"акаунти {esc(W.dirs.name(uid))}")
    pick = ""
    if admin:
        opts = "".join(f'<option value="{u}"{" selected" if u == uid else ""}>{esc(m["name"])}</option>'
                       for u, m in sorted(W.dirs.members.items(), key=lambda x: x[1]["name"].lower()))
        pick = (f'<form method="get" action="{URL}" class="gl-pick"><label for="gl-u">Чиї акаунти</label>'
                f'<select id="gl-u" name="u">{opts}</select><button class="btn sec" type="submit">Відкрити</button></form>')
    body = (W.head("Ігрові акаунти", f"Зараз — {whose}. Прив'яжи акаунти, і бот сам рахуватиме статистику на сторінках ігор.")
            + msg + pick + '<div class="grid g3 gl-grid">' + "".join(game_card(g, gid, uid, tok) for g in GAMES) + "</div>"
            + everyone(gid, me, admin))
    return W.page("Ігрові акаунти", body, user, URL)


async def _form(request: Request) -> tuple[dict | None, dict, RedirectResponse | None]:
    user, deny = await W.gate(request)
    if deny:
        return None, {}, deny
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode(errors="replace")[:2000]).items()}
    if not K.same_origin(request) or not secrets.compare_digest(str(form.get("csrf", "")),
                                                                 request.session.get("kcsrf", "") or "-"):
        return None, form, RedirectResponse(URL, status_code=303)
    if form.get("g") not in GAMES:
        return None, form, RedirectResponse(URL, status_code=303)
    try:
        uid = int(form.get("u", user["id"]))
    except ValueError:
        uid = user["id"]
    if uid != user["id"] and not is_admin(user["id"]):
        request.session["gl_flash"] = (False, "Чужі акаунти може змінювати лише адмін.")
        return None, form, RedirectResponse(URL, status_code=303)
    form["uid"] = uid
    return user, form, None


def _back(user: dict, uid: int) -> RedirectResponse:
    return RedirectResponse(URL + (f"?{urlencode({'u': uid})}" if uid != user["id"] else ""), status_code=303)


@app.post(URL)
async def accounts_add(request: Request):
    user, form, deny = await _form(request)
    if deny:
        return deny
    ok, msg = await link(form["g"], W.guild_id(), form["uid"], user["id"], str(form.get("t", "")))
    request.session["gl_flash"] = (ok, msg)
    return _back(user, form["uid"])


@app.post(URL + "/del")
async def accounts_del(request: Request):
    user, form, deny = await _form(request)
    if deny:
        return deny
    name = unlink(form["g"], W.guild_id(), form["uid"], str(form.get("a", "")))
    request.session["gl_flash"] = (bool(name), f"Відв'язано: {name}." if name else "Такого акаунта вже немає.")
    return _back(user, form["uid"])
