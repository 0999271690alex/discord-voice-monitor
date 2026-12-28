"""Ігрова активність зі Steam та голосових сесій одного сервера."""
from collections import Counter, defaultdict
from html import escape as esc

from stats_ui import overview_pair


def _union(spans):
    """Об'єднує накладання (наприклад, два акаунти однієї людини)."""
    merged = []
    for start, end in sorted(spans):
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    return merged


def _duration(spans):
    return sum(b - a for a, b in _union(spans))


def _evenings(games, voice, since, now):
    """Один вечір — безперервна присутність у грі. Рахуємо кожну секунду лише раз."""
    channels = defaultdict(list)
    for r in voice:
        channels[r["user_id"]].append((r["start"], r["end"], r["channel_id"]))
    by_game = defaultdict(lambda: defaultdict(list))
    for r in games:
        by_game[r["appid"]][r["user_id"]].append((max(since, r["start"]), min(now, r["end"])))
    result = []
    for appid, users in by_game.items():
        events = defaultdict(list)
        for uid, spans in users.items():
            for a, b in _union(spans):
                events[a].append((uid, None, 1))
                events[b].append((uid, None, -1))
                for start, end, channel in channels[uid]:
                    if channel and max(a, start) < min(b, end):
                        events[max(a, start)].append((uid, channel, 1))
                        events[min(b, end)].append((uid, channel, -1))
        playing = set()
        in_voice = defaultdict(Counter)
        current = None
        for ts in sorted(events):
            if current:
                seconds = ts - prev
                for uid in playing:
                    current["users"][uid] += seconds
                if len(playing) >= 2:
                    current["shared"] += seconds
                    if any(len(group) >= 2 for group in in_voice.values()):
                        current["voice"] += seconds
            # Спочатку виходи, щоб передача естафети в одну секунду не стала спільною грою.
            for uid, channel, change in sorted(events[ts], key=lambda e: e[2]):
                if channel is not None:
                    group = in_voice[channel]
                    group[uid] += change
                    if not group[uid]:
                        del group[uid]
                elif change < 0:
                    playing.remove(uid)
                    if not playing:
                        current["end"] = ts
                        result.append(current)
                        current = None
                else:
                    playing.add(uid)
                    if current is None:
                        current = dict(appid=appid, start=ts, users=Counter(), shared=0, voice=0)
            prev = ts
    return sorted(result, key=lambda e: e["end"], reverse=True)


def _card(title, content):
    return f'<section class="card gh-card"><h2>{title}</h2>{content}</section>'


def _game(appid, name, p):
    from web import game_img
    return (f'<a class="gh-game" href="/games/{appid}?p={p}">{game_img(appid, name)}'
            f'<b>{esc(name)}</b></a>')


def _live(games, voice, p, profile=False):
    from web import core, dirs, who
    channels = {r["user_id"]: r["channel_id"] for r in voice if r["live"]}
    grouped = defaultdict(dict)
    for row in sorted(games, key=lambda r: r["start"]):
        if row["live"]:
            grouped[row["appid"]].setdefault(row["user_id"], row)
    rows = []
    for appid, people in grouped.items():
        if not profile:
            rows.append(_game(appid, next(iter(people.values()))["name"] or str(appid), p))
        for user, row in people.items():
            channel = " · " + esc(dirs.channel(channels[user])) if user in channels else ""
            rows.append(f'<div class="gh-person">{who(user)}<span>{core.fmt_dur(row["end"] - row["start"])}'
                        f'{channel}</span></div>')
    title = '<span class="live-dot" aria-hidden="true"></span>Зараз грають' if rows else "Зараз грають"
    return _card(title, "".join(rows) or '<p class="muted">Зараз немає активних сесій у Steam.</p>')


def _history(evenings, names, p, profile=False):
    from web import core, dirs, when
    items = []
    for e in evenings:
        if not profile and not e["shared"]:
            continue
        title = "" if profile else _game(e["appid"], names[e["appid"]], p)
        finish = "%H:%M" if when(e["start"], "%Y%m%d") == when(e["end"], "%Y%m%d") else "%d.%m %H:%M"
        timing = f'{when(e["start"])} – {when(e["end"], finish)}'
        players = ", ".join(esc(dirs.name(u)) for u in e["users"])
        duration = core.fmt_dur(e["shared"] or e["end"] - e["start"])
        label = "Одночасно" if e["shared"] else "Тривалість"
        voice = f' · В одному голосовому {core.fmt_dur(e["voice"])}' if e["voice"] else ""
        items.append(f'<li>{title}<small>{timing}</small><b>{players}</b>'
                     f'<span>{label} {duration}{voice}</span></li>')
        if len(items) == (12 if profile else 5):
            break
    empty = "За цей період немає запусків." if profile else "Ще немає одночасних запусків однієї гри за цей період."
    return _card("Останні ігрові вечори",
                 '<ul class="gh-history" role="list">' + "".join(items) + '</ul>' if items
                 else f'<p class="muted">{empty}</p>')


def _week(gid, uid, now):
    from web import core
    week = 7 * 86400
    start = now - 2 * week
    mid = now - week
    rows = core.game_rows(gid, start, now, uid)
    prev = _duration((max(start, r["start"]), min(mid, r["end"])) for r in rows)
    total = _duration((max(mid, r["start"]), r["end"]) for r in rows)
    linked = core.db.q("SELECT MAX(ts) AS ts FROM steam_links WHERE guild_id=? AND user_id=?", (gid, uid))[0]["ts"]
    if linked is None:
        return _card("Мій тиждень", '<a class="btn" href="/games/accounts">Прив’язати Steam</a>')
    if linked > start:
        delta = "Ще немає двох повних тижнів для порівняння."
    else:
        diff = total - prev
        delta = ("Стільки ж, як попереднього тижня." if not diff else
                 f'На {core.fmt_dur(abs(diff))} {"більше" if diff > 0 else "менше"}, ніж за попередні 7 днів.')
    spans = defaultdict(list)
    for r in rows:
        if r["end"] > mid:
            spans[r["appid"], r["name"] or str(r["appid"])].append((max(mid, r["start"]), r["end"]))
    content = (f'<strong class="gh-total">{core.fmt_dur(total)}</strong> за 7 днів'
               f'<p class="muted">{delta}</p>')
    if spans:
        (appid, name), times = max(spans.items(), key=lambda pair: _duration(pair[1]))
        content += f'<h3>Найбільше часу · {core.fmt_dur(_duration(times))}</h3>' + _game(appid, name, 7)
    return _card("Мій тиждень", content)


def hub(gid, uid, p):
    from web import core
    import gamepick
    now = core.now_ts()
    since = core.since_for(p, now)
    games = core.game_rows(gid, since, now)
    voice = core.session_rows(gid, since, now)
    names = {r["appid"]: r["name"] or str(r["appid"]) for r in games}
    first = overview_pair(_live(games, voice, p), gamepick.preview(gid, uid))
    second = overview_pair(_history(_evenings(games, voice, since, now), names, p), _week(gid, uid, now))
    return f'<div class="stats-overview gh-hub">{first}{second}</div>'


def profile(gid, uid, p, appid, request=None):
    from web import core, head, game_img, periods, who, kpi
    if not 0 < appid <= 2**63 - 1:
        return None
    known = core.db.q("SELECT name FROM games WHERE guild_id=? AND appid=? UNION ALL "
                      "SELECT name FROM steam_library JOIN steam_links USING(guild_id,user_id,steam_id) "
                      "WHERE guild_id=? AND appid=? LIMIT 1",
                      (gid, appid, gid, appid))
    if not known:
        return None
    name = known[0]["name"] or str(appid)
    now = core.now_ts()
    since = core.since_for(p, now)
    games = [r for r in core.game_rows(gid, since, now) if r["appid"] == appid]
    voice = core.session_rows(gid, since, now)
    evenings = _evenings(games, voice, since, now)
    totals = Counter()
    for e in evenings:
        totals.update(e["users"])
    achievements = core.db.q(
        "SELECT l.user_id, COUNT(DISTINCT g.api) AS n FROM steam_links l JOIN steam_ach_got g "
        "ON g.steam_id=l.steam_id WHERE l.guild_id=? AND g.appid=? AND g.unlock BETWEEN ? AND ? "
        "GROUP BY l.user_id ORDER BY n DESC", (gid, appid, since, now))
    unlocked = "".join(f'<div class="gh-person">{who(r["user_id"])}<b>{r["n"]}</b></div>' for r in achievements)
    players = "".join(f'<div class="gh-person">{who(u)}<b>{core.fmt_dur(sec)}</b></div>'
                      for u, sec in totals.most_common())
    stats = (kpi("Гравців", str(len(totals))) + kpi("Сума часу гравців", core.fmt_dur(sum(totals.values())))
             + kpi("Двоє або більше одночасно", core.fmt_dur(sum(e["shared"] for e in evenings)))
             + kpi("З них в одному голосовому", core.fmt_dur(sum(e["voice"] for e in evenings))))
    rust = ""
    extra = ""
    if appid == 252490:
        import ruststatsview
        import rustview
        if request and request.query_params.get("metric") in ruststatsview.METRICS:
            extra = "&amp;metric=" + request.query_params["metric"]
        rust = (ruststatsview.render(gid, p, since, now, request)
                + rustview.render(gid, uid, p, since, now, request))
    return (f'<a class="gh-game" href="/games?p={p}">← Усі ігри</a>'
            + head(esc(name), game_img(appid, name), periods(p, f"/games/{appid}", extra))
            + '<div class="stats-overview gh-hub"><div class="grid kpis">' + stats + '</div>'
            + rust
            + overview_pair(_live(games, voice, p, True), _card("Час у грі", players or "За цей період немає запусків."))
            + overview_pair(_history(evenings, {}, p, True),
                            _card("Відкриті досягнення Steam", unlocked or "Немає записаних досягнень за цей період."))
            + '</div>')
