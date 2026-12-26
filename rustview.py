"""Статистика Rust за серверами в межах обраного періоду."""
from collections import Counter, defaultdict
from html import escape

from gamehub import _union


def _summary(rows):
    spans = defaultdict(list)
    live = set()
    for row in rows:
        uid = row["user_id"]
        spans[uid].append((row["start"], row["end"]))
        if row["live"]:
            live.add(uid)
    sessions = []
    times = Counter()
    changes = Counter()
    for uid, intervals in spans.items():
        merged = _union(intervals)
        if uid in live:
            last = max(b for _, b in intervals)
            if not merged or merged[-1][1] < last:
                merged.append((last, last))
        for start, end in merged:
            sessions.append((end, start, uid))
            times[uid] += end - start
            changes[start] += 1
            changes[end] -= 1
    shared = playing = prev = 0
    for ts in sorted(changes):
        if playing >= 2:
            shared += ts - prev
        playing += changes[ts]
        prev = ts
    return dict(name=rows[0]["server"], manual=rows[0]["manual"], live=live, times=times,
                total=sum(times.values()), shared=shared if rows[0]["server"] else None,
                sessions=sorted(sessions, reverse=True))


def _groups(rows):
    # Навіть якщо хтось вписав адресу вручну, це не підтвердження Steam.
    groups = defaultdict(list)
    for row in rows:
        if row["live"] or row["end"] > row["start"]:
            groups[row["manual"], row["server"].casefold()].append(row)
    unknown = groups.pop((False, ""), [])
    servers = [_summary(group) for group in groups.values()]
    servers.sort(key=lambda s: (bool(s["live"]), s["total"], s["sessions"][0][0]), reverse=True)
    return servers, _summary(unknown) if unknown else None


def _interval(start, end):
    from web import when
    same_day = when(start, "%Y%m%d") == when(end, "%Y%m%d")
    return when(start, "%d.%m.%y %H:%M") + " – " + when(end, "%H:%M" if same_day else "%d.%m.%y %H:%M")


def _details(group, title, info):
    from web import core, dirs, when, who
    fmt = core.fmt_dur
    sessions = group["sessions"]
    source = "Вказано вручну" if group["manual"] else "Steam"
    if title != group["name"]:
        source += " · " + escape(group["name"])
    extra = f'<small>{escape(info)}</small>' if info else ""
    live = [escape(dirs.name(uid)) for uid in sorted(group["live"])]
    status = ('<span class="live-dot" aria-hidden="true"></span> Зараз грають · ' + ", ".join(live)
              if live else "Востаннє " + when(sessions[0][0], "%d.%m.%y %H:%M"))
    players = "".join(f'<div class="gh-person">{who(uid)}<b>{fmt(sec)}</b></div>'
                      for uid, sec in group["times"].most_common())
    recent = "".join(f'<li><b>{escape(dirs.name(uid))}</b> · {_interval(start, end)}</li>'
                     for end, start, uid in sessions[:5])
    return (f'<details class="rs-group"><summary><span><strong>{escape(title)}</strong>'
            f'<small>{source} · {status}</small>{extra}</span>'
            f'<span><small>Наших гравців</small><b>{len(group["times"])}</b></span>'
            f'<span><small>Сума часу</small><b>{fmt(group["total"])}</b></span>'
            f'<span><small>Разом</small><b>{fmt(group["shared"])}</b></span></summary>'
            f'<div class="rs-body"><div><h3>Час на сервері</h3>{players}</div>'
            f'<div><h3>Останні сесії</h3><ul>{recent}</ul></div></div></details>')


def _edit(rows, uid, p, request):
    from web import kinoweb
    own = [r for r in rows if r["user_id"] == uid and r["assignable"]]
    if not own or not request:
        return ""
    csrf = escape(kinoweb.csrf_token(request))
    forms = []
    for r in sorted(own, key=lambda r: r["game_end"], reverse=True):
        dates = _interval(r["game_start"], r["game_end"])
        forms.append('<form method="post" action="/games/252490/server">'
                     f'<input type="hidden" name="csrf" value="{csrf}">'
                     f'<input type="hidden" name="game_id" value="{r["game_id"]}">'
                     f'<input type="hidden" name="p" value="{p}">'
                     f'<label>{dates}<input name="label" maxlength="80" placeholder="Назва сервера" '
                     f'aria-label="Сервер за {dates}" value="{escape(r["server"])}"></label>'
                     f'<button class="btn" aria-label="Зберегти сервер за {dates}">Зберегти</button></form>')
    return ('<details class="rs-edit"><summary>Вказати сервер для своїх сесій</summary>'
            '<p>Назву побачать інші гравці. Введіть із друзями однакову назву, щоб бачити спільний час. '
            'Ручні позначки рахуємо окремо від даних Steam. '
            'Вказуй сервер, лише якщо грав на ньому всю сесію. Щоб прибрати назву, очисть поле й збережи.</p>'
            + "".join(forms) + '</details>')


def render(gid, uid, p, since, now, request):
    import rustdata
    import rustnames
    from web import core
    rows = rustdata.rows(core.db.c, gid, since, now)
    servers, unknown = _groups(rows)
    parts = ['<section class="card gh-card" id="rust-servers"><h2>Сервери Rust</h2>']
    msg = request.session.pop("rust_msg", None) if request else None
    if msg:
        parts.append(f'<p role="status">{escape(msg)}</p>')
    if servers:
        parts.append('<p>«Разом» — час, коли на одному сервері одночасно грали принаймні двоє.</p>')
        for group in servers:
            name = group["name"]
            title = name if group["manual"] else rustnames.display(core.db.c, name)
            info = "" if group["manual"] else rustnames.status(core.db.c, name, now)
            parts.append(_details(group, title, info))
    elif not unknown:
        parts.append('<p>За цей період немає сесій Rust.</p>')
    if unknown:
        parts.append(f'<p>Сервер невідомий · {core.fmt_dur(unknown["total"])}. '
                     'Цей час входить у загальну статистику Rust. Steam не завжди передає адресу сервера.</p>')
    parts.append(_edit(rows, uid, p, request))
    return "".join(parts) + '</section>'
