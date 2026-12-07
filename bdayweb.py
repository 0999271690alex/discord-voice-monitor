"""Дні народження на сайті (/birthdays): вказати чи прибрати свій — те саме, що `/birthday set` і `/birthday remove`.

Чужий день народження може змінити лише адмін («Керувати сервером»). Бот вітає з тієї ж таблиці birthdays,
тож перезапускати його не треба. Підключається в кінці web.py (`import bdayweb`).
"""
from __future__ import annotations

import datetime as dt
import secrets
from urllib.parse import parse_qs, urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse

import gamelinks
import kinoweb as K
import web as W
from web import app, core, esc

URL = "/birthdays"
MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня", "вересня", "жовтня",
          "листопада", "грудня"]


def target(request: Request, me: int) -> int:
    try:
        u = int(request.query_params.get("u", me))
    except ValueError:
        return me
    return u if u == me or (gamelinks.is_admin(me) and u in W.dirs.members) else me


def form_html(request: Request, me: int) -> str:
    gid = W.guild_id()
    uid = target(request, me)
    admin = gamelinks.is_admin(me)
    tok = K.csrf_token(request)
    flash = request.session.pop("bd_flash", None)
    msg = (f'<p class="gl-flash {"ok" if flash[0] else "err"}" role="status">{"✅" if flash[0] else "⚠️"} {esc(flash[1])}</p>'
           if flash else "")
    row = core.db.q("SELECT day, month, year FROM birthdays WHERE guild_id=? AND user_id=?", (gid, uid))
    r = row[0] if row else None
    whose = "Твій день народження" if uid == me else f"День народження: {esc(W.dirs.name(uid))}"
    cur = ""
    if r:
        label = f'{r["day"]} {MONTHS[r["month"] - 1]}' + (f' {r["year"]}' if r["year"] else "")
        cur = (f'<p class="bd-cur">🎂 <b>{esc(label)}</b></p>'
               f'<form method="post" action="{URL}/del" class="bd-del"><input type="hidden" name="csrf" value="{esc(tok)}">'
               f'<input type="hidden" name="u" value="{uid}"><button type="submit" class="btn ghost">🗑️ Прибрати</button></form>')
    days = "".join(f'<option value="{d}"{" selected" if r and r["day"] == d else ""}>{d}</option>' for d in range(1, 32))
    months = "".join(f'<option value="{i + 1}"{" selected" if r and r["month"] == i + 1 else ""}>{m}</option>'
                     for i, m in enumerate(MONTHS))
    year = r["year"] if r and r["year"] else ""
    this_year = dt.datetime.now(core.TZ).year
    pick = ""
    if admin:
        opts = "".join(f'<option value="{u}"{" selected" if u == uid else ""}>{esc(m["name"])}</option>'
                       for u, m in sorted(W.dirs.members.items(), key=lambda x: x[1]["name"].lower()))
        pick = (f'<form method="get" action="{URL}" class="gl-pick"><label for="bd-u">Чий</label>'
                f'<select id="bd-u" name="u">{opts}</select><button class="btn" type="submit">Відкрити</button></form>')
    form = (f'<form method="post" action="{URL}" class="bd-form"><input type="hidden" name="csrf" value="{esc(tok)}">'
            f'<input type="hidden" name="u" value="{uid}">'
            f'<label>День <select name="d" required>{days}</select></label>'
            f'<label>Місяць <select name="m" required>{months}</select></label>'
            f'<label>Рік <input name="y" type="number" min="1900" max="{this_year}" value="{year}" '
            f'placeholder="необов\'язково" inputmode="numeric"></label>'
            f'<button class="btn" type="submit">{"💾 Змінити" if r else "➕ Додати"}</button></form>'
            '<p class="muted small">З роком у привітанні буде вік. Того дня бот привітає в Discord.</p>')
    return f'{msg}<section class="card bd-card"><h2>{whose}</h2>{pick}{cur}{form}</section>'


async def _form(request: Request):
    user, deny = await W.gate(request)
    if deny:
        return None, {}, deny
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode(errors="replace")[:1000]).items()}
    if not K.same_origin(request) or not secrets.compare_digest(str(form.get("csrf", "")),
                                                                 request.session.get("kcsrf", "") or "-"):
        return None, form, RedirectResponse(URL, status_code=303)
    try:
        uid = int(form.get("u", user["id"]))
    except ValueError:
        uid = user["id"]
    if uid != user["id"] and not gamelinks.is_admin(user["id"]):
        request.session["bd_flash"] = (False, "Чужий день народження може змінити лише адмін.")
        return None, form, RedirectResponse(URL, status_code=303)
    if W.dirs.read_only(W.guild_id(), user["id"]):
        request.session["bd_flash"] = (False, "З роллю 📊 Статист сторінки можна лише переглядати — "
                                              "змінювати можна тільки свої ігрові акаунти.")
        return None, form, RedirectResponse(URL, status_code=303)
    form["uid"] = uid
    return user, form, None


def _back(user: dict, uid: int) -> RedirectResponse:
    return RedirectResponse(URL + (f"?{urlencode({'u': uid})}" if uid != user["id"] else ""), status_code=303)


@app.post(URL)
async def bday_set(request: Request):
    user, form, deny = await _form(request)
    if deny:
        return deny
    uid = form["uid"]
    try:
        d, m = int(form.get("d", 0)), int(form.get("m", 0))
        y = int(form["y"]) if str(form.get("y", "")).strip() else None
        when = dt.date(y or 2000, m, d)
    except (ValueError, TypeError):
        request.session["bd_flash"] = (False, "Такої дати не буває 🤔")
        return _back(user, uid)
    today = dt.datetime.now(core.TZ).date()
    if y and (y < 1900 or when > today):
        request.session["bd_flash"] = (False, "Перевір рік 🤔")
        return _back(user, uid)
    core.db.x("INSERT OR REPLACE INTO birthdays(guild_id, user_id, day, month, year, ts) VALUES(?, ?, ?, ?, ?, ?)",
              (W.guild_id(), uid, d, m, y, int(dt.datetime.now().timestamp())))
    left = (core.next_bday({"day": d, "month": m, "year": y}, today) - today).days
    soon = "сьогодні! 🥳" if left == 0 else ("завтра!" if left == 1 else f"через {core.plural(left, 'день', 'дні', 'днів')}")
    request.session["bd_flash"] = (True, f"Записав: {d} {MONTHS[m - 1]}. Наступний день народження — {soon}")
    return _back(user, uid)


@app.post(URL + "/del")
async def bday_del(request: Request):
    user, form, deny = await _form(request)
    if deny:
        return deny
    core.db.x("DELETE FROM birthdays WHERE guild_id=? AND user_id=?", (W.guild_id(), form["uid"]))
    request.session["bd_flash"] = (True, "Прибрав 🗑️")
    return _back(user, form["uid"])
