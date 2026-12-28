"""Спільний рейтинг Rust за лічильниками Steam."""

METRICS = {
    "kills": "Вбивства гравців", "deaths": "Смерті", "kd": "K/D",
    "headshots": "Влучання в голову", "shots": "Постріли",
    "hits": "Влучання у гравців", "accuracy": "Точність",
    "scientists": "Убиті вчені (NPC)", "animals": "Убиті тварини",
    "wood": "Деревина", "stones": "Камінь", "metal": "Отримано металевої руди",
    "scrap": "Скрап", "cloth": "Тканина", "leather": "Шкіра",
}


def _values(raw):
    v = dict(raw)
    v["kd"] = v["kills"] / v["deaths"] if v.get("kills") is not None and v.get("deaths") else None
    v["accuracy"] = (100 * v["hits"] / v["shots"] if v.get("shots") and v.get("hits") is not None
                     and v["hits"] <= v["shots"] else None)
    return v


def _fmt(key, n):
    if n is None:
        return "—"
    if key == "kd":
        return f"{n:.2f}".replace(".", ",")
    if key == "accuracy":
        return f"{n:.1f}%".replace(".", ",")
    return f"{n:,}".replace(",", " ")


def _stamp(row, p):
    from web import when
    start, updated = row["start"], row["updated"]
    if updated is None:
        return "Steam ще не надав даних"
    if p and start == updated:
        note = f"Перший замір · {when(updated)}"
    elif p and start is not None:
        note = f"{when(start)} – {when(updated)}"
    else:
        note = f"Оновлено {when(updated)}"
    if row["partial"] and not (p and start == updated):
        note += " · Неповні дані"
    if row["stale"]:
        note += " · Дані застаріли"
    return note


def _board(rows, key, p):
    from web import who
    pairs = [(r, _values(r["values"])) for r in rows]
    pairs.sort(key=lambda item: (item[1].get(key) is None, -(item[1].get(key) or 0), item[0]["user_id"]))
    last = place = None
    parts = []
    for index, (row, values) in enumerate(pairs, 1):
        score = values.get(key)
        if score != last:
            last, place = score, index
        rank = str(place) if score is not None else "—"
        details = "".join(f'<div><dt>{label}</dt><dd>{_fmt(k, values.get(k))}</dd></div>'
                          for k, label in METRICS.items())
        parts.append(f'<details><summary><span class="rm-rank">{rank}</span>'
                     f'<span>{who(row["user_id"], link=False)}<small>{_stamp(row, p)}</small></span>'
                     f'<span class="rm-score"><small>{METRICS[key]}</small><b>{_fmt(key, score)}</b></span>'
                     f'</summary><dl>{details}</dl></details>')
    return "".join(parts)


def render(gid, p, since, now, request):
    import ruststats
    from web import core, PERIOD_LABEL
    rows = ruststats.rows(core.db.c, gid, since, now)
    def usable(items):
        return any(any(n is not None for n in r["values"].values()) for r in items)

    selected_period = p
    fallback = False
    if p and not usable(rows):
        lifetime = ruststats.rows(core.db.c, gid, 0, now)
        if usable(lifetime):
            rows, p, fallback = lifetime, 0, True
    key = request.query_params.get("metric") if request else None
    if key not in METRICS:
        key = "kills"
    parts = ['<section class="card gh-card" id="rust-stats">'
             f'<h2>Рейтинг друзів · {PERIOD_LABEL[p]}</h2>'
             '<p>Загальні дані Steam з усіх серверів, які передають статистику. '
             'Оновлюємо кожні 30 хвилин.</p>']
    if fallback:
        parts.append('<p><b>Поки показуємо дані за весь час.</b> Для підрахунку змін за вибраний період '
                     'потрібні два заміри Steam.</p>')
    if not rows:
        parts.append('<p>Прив’яжи акаунт Steam, у бібліотеці якого є Rust.</p>'
                     '<a href="/games/accounts">Мої акаунти →</a>')
    else:
        ready = usable(rows)
        if p and any(r["updated"] and r["updated"] == r["start"] for r in rows):
            parts.append('<p>Для підрахунку змін потрібні два заміри. Перший уже є.</p>'
                         f'<a href="?p=0&amp;metric={key}#rust-stats">За весь час →</a>')
        if ready:
            options = "".join(f'<option value="{k}"{" selected" if k == key else ""}>{label}</option>'
                              for k, label in METRICS.items())
            parts.append('<form method="get" action="/games/252490#rust-stats">'
                         f'<input type="hidden" name="p" value="{selected_period}">'
                         '<label for="rust-metric">Рейтинг за показником</label>'
                         f'<select id="rust-metric" name="metric">{options}</select>'
                         '<button>Показати</button></form>')
        parts.append(_board(rows, key, p))
        if ready:
            parts.append('<p>K/D — вбивства на одну смерть. Точність — частка пострілів, що влучили у гравців. '
                         'Полювання охоплює ведмедів, кабанів, оленів і вовків. '
                         'Прочерк означає, що показник недоступний або його ще не можна обчислити.</p>')
    return "".join(parts) + "</section>"
