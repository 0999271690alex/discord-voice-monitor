"""Підбір ігор за доступними бібліотеками та голосування в Discord."""
from html import escape
import time
from urllib.parse import urlencode

import httpx
import steam

FILTERS = {"all": "Є у всіх", "one": "Бракує одному", "old": "Давно не грали",
           "new": "Ще не запускали", "coop": "Кооператив", "pvp": "PvP"}


def people(gid):
    import web as w
    return [r[0] for r in w.core.db.q("SELECT DISTINCT user_id FROM steam_links WHERE guild_id=?", (gid,))
            if r[0] in w.dirs.members]


def defaults(gid, uid, users):
    import web as w
    voice = {r[0] for r in w.core.db.q(
        "SELECT user_id FROM sessions WHERE guild_id=? AND end IS NULL AND channel_id IN "
        "(SELECT channel_id FROM sessions WHERE guild_id=? AND user_id=? AND end IS NULL)", (gid,gid,uid))}
    group = [u for u in users if u in voice]
    return group if len(group) >= 2 else users


def choices(c, gid, selected, now):
    groups = {u: {} for u in selected}
    unknown = set()
    for r in c.execute("""SELECT l.user_id,l.appid,l.name,l.forever,l.two_weeks,s.library_ts,
        l.steam_id, c.cats FROM steam_library l JOIN steam_links s USING(guild_id,user_id,steam_id)
        LEFT JOIN steam_cats c ON l.appid=c.appid WHERE l.guild_id=?""", (gid,)):
        u, app, name, mins, recent, stamp, sid, cats = r
        if u not in groups or not stamp or now - stamp > 43200:
            continue
        items = groups[u].setdefault(sid, {})
        items[app] = (name, mins or 0, recent or 0, cats)
    games = {}
    for u, accounts in groups.items():
        for lib in accounts.values():
            hidden = not any(row[1] for row in lib.values())
            for app, (name, mins, recent, cats) in lib.items():
                codes = {int(x) for x in (cats or '').split(',') if x.isdigit()}
                kind = steam.together_kind(list(codes))
                if not kind:
                    continue
                if hidden:
                    unknown.add(app)
                g = games.setdefault(app, dict(id=app, name=name, owners=set(), minutes=0, recent=0, codes=codes))
                g["owners"].add(u)
                g["minutes"] += mins
                g["recent"] += recent
    known = {u for u in groups if groups[u]}
    result = []
    if len(known) < 2:
        return known, result
    for g in games.values():
        missing = known - g["owners"]
        if len(missing) > 1:
            continue
        tags = set()
        if not missing:
            tags.add("all")
            if g["id"] not in unknown and not g["recent"]:
                tags.add("old" if g["minutes"] else "new")
            if g["codes"] & {steam.CAT_COOP,steam.CAT_ONLINE_COOP}:
                tags.add("coop")
            if g["codes"] & {steam.CAT_PVP,steam.CAT_ONLINE_PVP}:
                tags.add("pvp")
        elif len(known) == len(selected):
            tags.add("one")
        if tags:
            result.append(dict(g,tags=tags,missing=missing))
    result.sort(key=lambda g: (-len(g["owners"]), -g["minutes"], g["name"].casefold()))
    return known, result


def preview(gid,uid):
    import web as w
    group = defaults(gid, uid, people(gid))
    known, games = choices(w.core.db.c, gid, group, int(time.time()))
    names = [escape(g["name"]) for g in games if "all" in g["tags"]][:3]
    note = " · ".join(names) or "Вибери друзів, щоб знайти спільні ігри."
    return ('<section class="card gp-preview"><h2>У що зіграти сьогодні?</h2>'
            f'<p>{note}</p><p class="muted">Перевірено бібліотеки {len(known)} з {len(group)} гравців</p>'
            '<a class="btn" href="/games/pick">Вибрати друзів →</a></section>')


def picker(request,gid,uid):
    import web as w
    users = people(gid)
    args = request.query_params
    selected = ([u for u in users if str(u) in args.getlist("u")] if "pick" in args
                else defaults(gid,uid,users))
    f = args.get("f","all")
    if f not in FILTERS:
        f = "all"
    known, games = choices(w.core.db.c,gid,selected,int(time.time()))
    parts = ['<div class="gp"><a class="back" href="/games">← Ігри</a><h1>У що зіграти?</h1>']
    msg = request.session.pop("game_vote", None)
    if msg:
        parts.append(f'<p class="card" role="status">{escape(msg)}</p>')
    parts.append('<form class="card" action="/games/pick"><h2>Вибери компанію</h2>'
                 '<input type="hidden" name="pick" value="1"><div class="gp-list">')
    for u in users:
        check = "checked" if u in selected else ""
        parts.append(f'<label><input type="checkbox" name="u" value="{u}" {check}>{escape(w.dirs.name(u))}</label>')
    parts.append('</div><button class="btn">Знайти ігри</button></form>')
    if len(known)<2:
        parts.append('<p>Потрібні хоча б дві доступні бібліотеки. <a href="/games/accounts">Мої акаунти</a></p>')
        return ''.join(parts)+'</div>'
    parts.append(f'<p>Перевірено бібліотеки {len(known)} з {len(selected)} гравців. '
                 'Режим гри не гарантує потрібну кількість місць.</p>')
    if len(known)<len(selected):
        parts.append('<p>Немає свіжих даних для ' + ', '.join(escape(w.dirs.name(u)) for u in selected if u not in known)
                     + '. Показано збіги лише серед перевірених.</p>')
    parts.append('<div class="gp-list">')
    for key,label in FILTERS.items():
        query = escape(urlencode(dict(pick=1,u=selected,f=key),doseq=True))
        active = ' aria-current="page"' if key==f else ''
        label = "Є у перевірених" if key=="all" and len(known)<len(selected) else label
        parts.append(f'<a href="?{query}"{active}>{label} · {sum(key in g["tags"] for g in games)}</a>')
    parts.append('</div>')
    if f in ("old","new"):
        parts.append('<p>«Давно» — без запусків за 14 днів. Бібліотеки без видимих годин виключено.</p>')
    s = w.core.db.settings(gid)
    channel = s and s["summary_channel"]
    allowed = channel and w.dirs.full_access(gid,uid)
    vote = allowed and sum(f in g["tags"] for g in games) >= 2
    if vote:
        parts.append('<form action="/games/pick/vote" method="post">'
                     f'<input type="hidden" name="csrf" value="{w.kinoweb.csrf_token(request)}">')
        parts.extend(f'<input type="hidden" name="u" value="{u}">' for u in selected)
    parts.append('<div class="gp-grid">')
    for g in games:
        if f not in g["tags"]:
            continue
        app = g["id"]
        note = ('Немає в бібліотеці гравця ' + escape(w.dirs.name(next(iter(g["missing"]))))
                if g["missing"] else f'Підтверджено у {len(known)} з {len(selected)}')
        parts.append(f'<div class="card">{w.game_cell(app,g["name"])}<small>{note}</small>')
        if vote:
            parts.append(f'<label><input type="checkbox" name="app" aria-label="До голосування — {escape(g["name"])}" value="{app}">До голосування</label>')
        parts.append('</div>')
    parts.append('</div>')
    if not any(f in g["tags"] for g in games):
        parts.append('<section class="card"><p>Немає збігів. Спробуй іншу категорію або зміни склад.</p></section>')
    if vote:
        parts.append(f'<p>Вибери 2–5 ігор. Голосування триватиме годину в каналі #{escape(w.dirs.channel(channel))}.</p>'
                     '<button class="btn">Створити голосування в Discord</button></form>')
    elif not allowed:
        parts.append('<p>Для голосування потрібні повний доступ і налаштований канал підсумків.</p>')
    return ''.join(parts)+'</div>'


async def vote(gid,uid,selected,apps):
    import web as w
    db = w.core.db
    s = db.settings(gid)
    channel = s and s["summary_channel"]
    if not channel or not w.dirs.full_access(gid,uid) or not selected.issubset(people(gid)):
        return "Немає доступу до голосування."
    now = int(time.time())
    _, games = choices(db.c,gid,selected,now)
    names = {str(g["id"]):g["name"] for g in games}
    if not 2 <= len(set(apps)) <= 5 or len(set(apps)) != len(apps) or not set(apps)<=names.keys():
        return "Вибери від 2 до 5 різних ігор зі списку."
    if not db.c.execute("""INSERT INTO game_votes(guild_id,ts) VALUES(?,?)
          ON CONFLICT(guild_id) DO UPDATE SET ts=excluded.ts WHERE game_votes.ts<=?""",
          (gid,now,now-3600)).rowcount:
        return "Запит на голосування вже надсилали протягом останньої години. Перевір Discord."
    payload = {"allowed_mentions":{"parse":[]}, "poll":{"question":{"text":"У що граємо сьогодні?"},
               "duration":1,"allow_multiselect":False,"answers":[{"poll_media":{"text":names[a][:55]}} for a in apps]}}
    try:
        async with httpx.AsyncClient(timeout=12,trust_env=False) as client:
            r = await client.post(f"{w.API}/channels/{channel}/messages",json=payload,
                                  headers={"Authorization":f"Bot {w.core.TOKEN}"})
    except (httpx.ConnectError, httpx.ConnectTimeout):
        db.c.execute("DELETE FROM game_votes WHERE guild_id=? AND ts=?",(gid,now))
        return "Не вдалося підключитися до Discord. Спробуй ще раз."
    except httpx.HTTPError:
        return "Discord не відповів. Перевір канал підсумків."
    if not r.is_success:
        if 400 <= r.status_code < 500:
            db.c.execute("DELETE FROM game_votes WHERE guild_id=? AND ts=?",(gid,now))
        if r.status_code == 429:
            return "Discord обмежив частоту запитів. Спробуй пізніше."
        return "Discord не прийняв голосування. Перевір канал і дозвіл бота створювати опитування."
    return "Голосування створено в Discord на одну годину."
