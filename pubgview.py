"""Командна сторінка PUBG. Читає лише збережені матчі поточного сервера."""
from __future__ import annotations

import datetime as dt
import json
from collections import Counter, defaultdict
from html import escape
from itertools import combinations

MAPS = {
    "Baltic_Main": "Erangel", "Erangel_Main": "Erangel", "Desert_Main": "Miramar",
    "Savage_Main": "Sanhok", "DihorOtok_Main": "Vikendi", "Tiger_Main": "Taego",
    "Kiki_Main": "Deston", "Chimera_Main": "Paramo", "Heaven_Main": "Haven",
    "Summerland_Main": "Karakin", "Neon_Main": "Rondo", "Mila_Main": "Vikendi",
}
PAGE = 12


def _json(raw, default):
    try:
        obj = json.loads(raw or "null")
    except (ValueError, TypeError):
        return default
    return obj if isinstance(obj, type(default)) else default


def _read(q, gid, since, now):
    # Два профілі можуть посилатися на один ігровий акаунт. Не подвоюємо результат.
    owners = defaultdict(dict)
    for a in q("SELECT account_id,user_id,name FROM pubg_links WHERE guild_id=?", (gid,)):
        owners[a["account_id"]][a["user_id"]] = a["name"]
    rows = q("""SELECT m.*, d.roster, d.team_rank, d.duration, d.team, d.revives, d.weapons
                FROM pubg_matches m LEFT JOIN pubg_details d USING(match_id,account_id)
                WHERE m.ts BETWEEN ? AND ? AND m.mode!='skip' AND m.account_id IN
                (SELECT account_id FROM pubg_links WHERE guild_id=?)
                ORDER BY m.ts DESC, m.match_id, m.account_id""", (since, now, gid))
    games = defaultdict(list)
    for row in rows:
        p = dict(row)
        links = owners[p["account_id"]]
        p["name"] = next(iter(links.values()))
        p["owners"] = set(links)
        p["map"] = MAPS.get(p["map"], p["map"] or "Карта невідома")
        games[p["match_id"]].append(p)
    issues = q("""SELECT count(*) AS n FROM pubg_links l LEFT JOIN pubg_health h USING(account_id)
                  WHERE l.guild_id=? AND (h.status IS NULL OR h.status!='ok' OR coalesce(h.last_ok,0)<?)""",
               (gid, now - 5400))
    return list(games.values()), issues[0]["n"]


def _teams(game):
    groups = defaultdict(list)
    for p in game:
        if p["roster"] is not None and p["roster"] != "":
            groups[p["roster"]].append(p)
    return list(groups.values())


def _rank(team):
    ranks = {p["team_rank"] for p in team if p["team_rank"]}
    return next(iter(ranks)) if len(ranks) == 1 else None


def _members(team):
    return [r for r in _json(team[0]["team"], []) if isinstance(r, dict)] or team


def _rollup(games):
    by_player, maps, squads, pairs = (defaultdict(list) for _ in range(4))
    for game in games:
        maps[game[0]["map"]].append(game)
        for p in game:
            by_player[p["account_id"]].append(p)
        for team in _teams(game):
            rank = _rank(team)
            if not rank or rank <= 0 or len(team) < 2:
                continue
            mode = (team[0]["mode"], len(_members(team)))
            ids = tuple(sorted(p["account_id"] for p in team))
            squads[mode, ids].append(rank)
            for pair in combinations(ids, 2):
                pairs[mode, pair].append(rank)
    return by_player, maps, squads, pairs


def _evenings(games):
    # Пауза від завершення попередньої гри. Для старих матчів відомий лише час виживання.
    runs = []
    end = 0
    for game in reversed(games):
        ts = game[0]["ts"]
        if not runs or ts > end + 45 * 60:
            runs.append([])
        runs[-1].append(game)
        end = max(end, ts + max(p["duration"] or p["survived"] or 0 for p in game))
    return runs[::-1]


def _row(label, info, value):
    return (f'<div class="pg-line"><div><strong>{escape(label)}</strong>'
            f'<small>{escape(info)}</small></div><b>{escape(value)}</b></div>')


def _stamp(ts, tz):
    return dt.datetime.fromtimestamp(ts, tz).strftime("%d.%m.%y · %H:%M")


def _place(place):
    return f"#{place}" if place and place > 0 else "—"


def _result(p):
    revives = p.get("revives")
    seconds = int(p.get("survived") or 0)
    detail = (f'Місце {_place(p.get("place"))} · Фраги {p.get("kills", 0)} · '
              f'Виживання {seconds // 60}:{seconds % 60:02d}')
    if revives is not None:
        detail += f" · Підйоми {revives}"
    return _row(p.get("name") or "Гравець", detail, f'{round(p.get("damage") or 0)} шкоди')


def _match(game, tz):
    first = game[0]
    teams = _teams(game)
    older = [p for p in game if p["roster"] is None or p["roster"] == ""]
    labels = []
    if teams:
        labels.append(" / ".join(_place(_rank(team)) for team in teams))
    if older:
        labels.append("Особисті місця")
    out = [f'<details><summary><span>{escape(first["map"])} · {escape(first["mode"].upper())}'
           f'<small>{_stamp(first["ts"], tz)} · Наших гравців {len(game)}</small></span>'
           f'<b>{" · ".join(labels)}</b></summary>']
    for team in teams:
        members = _members(team)
        out.append(f'<h4>Команда {_place(_rank(team))} · Наших {len(team)} з {len(members)}</h4>')
        out.extend(_result(p) for p in members)
    if older:
        out.append('<h4>Склад не підтверджено · Особисті результати</h4>')
        out.extend(_result(p) for p in older)
    return "".join(out) + "</details>"


def _card(title, body):
    return f'<section class="card"><h2>{title}</h2>{body}</section>'


def _ranking(groups, players, uid=None):
    personal = uid is not None and any(uid in pp[0]["owners"] for pp in players.values())
    out = []
    for ((mode, size), ids), places in groups.items():
        if personal and not any(uid in players[k][0]["owners"] for k in ids):
            continue
        names = [players[k][0]["name"] for k in ids
                 if not personal or uid not in players[k][0]["owners"]]
        if not names:
            continue
        wins, n = places.count(1), len(places)
        note = f"{mode.upper()} · У команді {size} · Перемоги {wins} із {n}"
        out.append((n >= 10, wins / n, wins, n, (mode, size), _row(" + ".join(names), note, f"{wins/n:.0%}")))
    if not out:
        return '<p class="muted">Поки немає підтверджених спільних матчів.</p>'
    ranked = "".join(r[-1] for r in sorted(out, key=lambda x: (x[4], -x[1], -x[3])) if r[0])
    rest = "".join(r[-1] for r in sorted(out, key=lambda x: -x[3]) if not r[0])
    if rest:
        ranked += ('<details' + ('' if ranked else ' open') +
                   '><summary>Поза рейтингом · Менше 10 матчів</summary>' + rest + '</details>')
    return ranked


def _records(players, tz):
    out = []
    for pp in players.values():
        top = max(pp, key=lambda r: r["damage"])
        weapons = Counter()
        for r in pp:
            weapons.update({k: n for k, n in _json(r["weapons"], {}).items()
                            if isinstance(n, int) and n > 0})
        revives = [r["revives"] for r in pp if r["revives"] is not None]
        detail = f'{top["map"]} · {_stamp(top["ts"], tz)} · Фраги {top["kills"]} · Місце {_place(top["place"])}'
        best = weapons.most_common(1)
        shot_games = sum(p["weapons"] is not None for p in pp)
        gun = f'{best[0][0]} · атак {best[0][1]}' if best else ("без атак" if shot_games else "—")
        out.append(_row(top["name"], detail, f'{round(top["damage"])} шкоди'))
        out.append(f'<p>Улюблена зброя · {escape(gun)} ({shot_games}/{len(pp)} матчів)<br>'
                   f'Підйоми союзників · {sum(revives) if revives else "—"} ({len(revives)}/{len(pp)} матчів)</p>')
    return "".join(out)


def _wins(games):
    # Одна перемога на матч, навіть коли записано всіх чотирьох друзів.
    return sum(any(_rank(team) == 1 for team in _teams(g)) or
               any(p["place"] == 1 and not p["roster"] for p in g) for g in games)


def _view(games, issues, uid, tz, period, page):
    warning = (f'<p class="pg-alert">Дані можуть бути неповними. Акаунтів без свіжого оновлення — {issues}.</p>'
               if issues else "")
    if not games:
        return warning + _card("Історія матчів", '<p class="muted">За цей період немає збережених матчів.</p>')
    players, maps, squads, pairs = _rollup(games)
    linked = any(uid in pp[0]["owners"] for pp in players.values())
    pages = (len(games) + PAGE - 1) // PAGE
    page = max(1, min(page, pages))
    start = (page - 1) * PAGE
    out = ['<div class="pg-view">', warning, '<section class="card" id="pg-history">',
           '<h2>Історія матчів</h2><div class="pg-counts">',
           f'<span>Збережено матчів <b>{len(games)}</b></span>',
           f'<span>Перемог <b>{_wins(games)}</b></span>',
           f'<span>Карт <b>{len(maps)}</b></span></div>']
    out.extend(_match(game, tz) for game in games[start:start + PAGE])
    if pages > 1:
        out.append('<nav aria-label="Сторінки матчів">')
        if page > 1:
            out.append(f'<a href="/pubg?p={period}&amp;mp={page-1}#pg-history">← Новіші</a>')
        out.append(f'<span>{page} / {pages}</span>')
        if page < pages:
            out.append(f'<a href="/pubg?p={period}&amp;mp={page+1}#pg-history">Старіші →</a>')
        out.append('</nav>')
    out.append('</section><div class="pg-grid">')
    runs = []
    for run in _evenings(games)[:5]:
        participants = sorted({p["name"] for game in run for p in game})
        kills = sum(p["kills"] for game in run for p in game)
        runs.append(_row(_stamp(run[0][0]["ts"], tz), ", ".join(participants) + f" · Фраги {kills}",
                         f"Перемоги {_wins(run)}/{len(run)}"))
    out.append(_card("Ігрові вечори", '<p>Останні серії матчів із перервою до 45 хв.</p>' + "".join(runs)))
    out.append(_card("Карти", "".join(
        _row(name, f'Перемоги {_wins(rows)} з {len(rows)}', f'{_wins(rows)/len(rows):.0%}')
        for name, rows in sorted(maps.items(), key=lambda x: -len(x[1])))))
    out.append(_card("Найкращі склади", '<p>Частка перемог наших гравців за режимом і розміром команди.</p>'
                     + _ranking(squads, players)))
    out.append(_card("З ким ти перемагаєш" if linked else "Пари друзів",
                     '<p>Лише матчі з підтвердженим складом команди.</p>' + _ranking(pairs, players, uid)))
    out.append('</div>')
    out.append(_card("Особисті рекорди за шкодою",
                     '<p>Зброю визначаємо за кількістю атак. У дужках — скільки матчів мають дані. '
                     'Риска означає, що даних немає.</p>' + _records(players, tz)))
    return "".join(out) + '</div>'


def render(gid, uid, since, now, *, period=7, page=1):
    import bot as core
    games, issues = _read(core.db.q, gid, since, now)
    return _view(games, issues, uid, core.TZ, period, page)
