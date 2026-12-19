"""Сторінка музики. «Зараз грає» і публічні добірки підвантажує static/music.js."""
from html import escape as esc


def _link(title, url):
    title = esc(title or "Без назви")
    if not (url or "").startswith(("https://", "http://")):
        return title
    return f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">{title}</a>'


NOW = ('<section class="m-now" id="m-now" aria-label="Відтворення" aria-live="off" hidden>'
       '<span class="m-now-cover m-cover" id="m-now-cover" aria-hidden="true"></span>'
       '<div class="m-now-info"><p class="m-now-label" id="m-now-label">Зараз тихо</p>'
       '<p class="m-now-title" id="m-now-title">Натисни ▶ біля треку або встав посилання в полі нижче.</p>'
       '<p class="m-now-meta"><span id="m-now-time"></span><span id="m-now-who"></span></p>'
       '<progress class="m-now-bar" id="m-now-bar" max="100" value="0" aria-label="Прогрес треку" hidden></progress>'
       '<p class="m-now-next" id="m-now-next"></p>'
       '<div class="m-now-acts" id="m-now-acts" hidden>'
       '<button type="button" class="m-chip" id="m-now-add">＋ Цей трек у плейлист</button>'
       '<button type="button" class="m-chip" id="m-now-save">Зберегти чергу як плейлист</button></div></div></section>')
ADD = ('<form class="m-add" id="m-add" autocomplete="off" hidden>'
       '<label for="m-url">Встав посилання на трек чи плейлист</label>'
       '<div class="m-add-row"><input id="m-url" name="url" type="text" inputmode="url" maxlength="500" '
       'placeholder="https://youtu.be/…" spellcheck="false" autocapitalize="off">'
       '<button type="submit" class="m-add-btn">Додати в чергу</button></div>'
       '<small>YouTube, YouTube Music, SoundCloud, Spotify.</small></form>')
CONFIRM = ('<div id="m-confirm" role="alertdialog" aria-label="Підтвердити додавання посилання" hidden><span id="m-confirm-text"></span>'
           '<button type="button" id="m-confirm-yes">Додати</button>'
           '<button type="button" id="m-confirm-no">Скасувати</button></div>')


LISTS = ('<section class="card m-lists" id="m-lists" aria-labelledby="m-lists-h" hidden>'
         '<div class="m-sec-head"><h2 id="m-lists-h">Мої плейлисти</h2>'
         '<div class="m-sec-acts"><button type="button" class="m-chip" id="m-list-import">Імпорт з YouTube</button>'
         '<button type="button" class="m-chip" id="m-list-new">＋ Новий плейлист</button></div></div>'
         '<div id="m-lists-mine" class="m-lcards"></div></section>'
         '<section class="card m-lists" id="m-friends" aria-labelledby="m-friends-h" hidden>'
         '<h2 id="m-friends-h">Плейлисти друзів</h2><div id="m-lists-friends" class="m-lcards"></div></section>')


def history_html(music_q, gid, uid, when, can_play=True):
    """Останні 50 треків цієї людини (без радіо), без однакових поспіль. Бачить кожен лише свою."""
    rows = music_q("SELECT id, title, url, uploader, started FROM plays "
                   "WHERE guild_id=? AND user_id=? AND title NOT LIKE '📻 %' ORDER BY started DESC, id DESC LIMIT 150",
                   (gid, uid)) if uid else []
    out = ['<section class="card m-history" aria-labelledby="m-hist-h"><h2 id="m-hist-h">Моя історія</h2>']
    shown, last = 0, None
    for row in rows:
        if row["url"] == last:
            continue
        last = row["url"]
        title = row["title"] or "Без назви"
        out.append(f'<div class="m-row"><span class="m-rank">{when(row["started"])}</span>'
                   f'<div class="m-title">{_link(title, row["url"])}<small>{esc(row["uploader"] or "")}</small></div>')
        if can_play and (row["url"] or "").startswith("https://"):
            out.append(f'<button hidden type="button" class="m-play" data-id="{int(row["id"])}" '
                       f'aria-label="Увімкнути в Діскорді: {esc(title)}" title="Увімкнути в Діскорді">▶</button>'
                       f'<button hidden type="button" class="m-addl" data-play="{int(row["id"])}" data-title="{esc(title)}" '
                       f'aria-label="У плейлист: {esc(title)}" title="Додати в плейлист">'
                       f'<span aria-hidden="true">＋</span><span class="m-addl-t"> У плейлист</span></button>')
        out.append('</div>')
        shown += 1
        if shown == 50:
            break
    if not shown:
        out.append('<p class="m-muted">Тут зʼявляться треки, які ти вмикаєш у Діскорді.</p>')
    return "".join(out) + '</section>'


def music_html(gid, p, can_play, csrf, uid=0):
    from web import asset, bar, core, dirs, empty, fun, joke, periods, when, who

    params = gid, core.since_for(p, core.now_ts())

    def query(columns, suffix=""):
        return core.music_q(f"SELECT {columns} FROM plays WHERE guild_id=? AND started>=? {suffix}", params)

    out = [f'<div class="music" data-csrf="{esc(csrf or "") if can_play else ""}">',
           '<div class="m-head"><h1>Музика</h1>',
           f'<img alt="" src="{asset("music-wave.svg")}">{periods(p, "/music")}</div>',
           '<div id="m-notice" role="status" aria-live="polite"></div>']
    totals = query("COUNT(*), COALESCE(SUM(played),0), COALESCE(SUM(skipped),0), COUNT(DISTINCT user_id)")
    n, played, skipped, dj_count = totals[0] if totals else (0, 0, 0, 0)
    if can_play:
        out.append(NOW.replace('id="m-now"', 'id="m-now"' + ('' if n else ' data-empty="1"')) + ADD + CONFIRM)
    if n:
        stats = [(n, "Треків"), (core.fmt_dur(played), "Музики"),
                 (skipped, f"Пропущено · {skipped * 100 // n}%"), (dj_count, "Діджеїв")]
        out.append('<section class="m-stats" aria-label="Статистика">' + "".join(
            f'<div><strong>{esc(str(value))}</strong>{label}</div>' for value, label in stats) + '</section>')
    if can_play and n:
        out.append('<p class="m-hint" hidden>Натисни ▶, щоб увімкнути трек у своєму голосовому каналі в Діскорді. Якщо музика вже грає, бот додасть трек до черги. Кнопка «＋ У плейлист» додає трек у твій плейлист.</p>')
    if can_play:                                       # добірки потрібні й тоді, коли за період ще нічого не грали
        out.append('<section id="m-auto" hidden><div class="m-auto-head"><h2>Добірки від YouTube Music</h2></div>'
                   '<div class="m-feed" aria-live="polite">Завантажую добірки…</div></section>')
    if can_play:
        out.append(LISTS + history_html(core.music_q, gid, uid, when))
    if not n:
        return "".join(out) + empty("Музичний бот ще нічого не грав за цей час", "🎵") + '</div>'

    tracks = query("title, url, uploader, COUNT(*) n, MAX(id) play_id",
                   "GROUP BY url ORDER BY n DESC, MAX(started) DESC LIMIT 25")
    djs = query("user_id, COUNT(*) n, COALESCE(SUM(played),0) t, COALESCE(SUM(skipped),0) s",
                "GROUP BY user_id ORDER BY n DESC LIMIT 15")
    artists = query("uploader, COUNT(*) n", "AND uploader!='' GROUP BY uploader ORDER BY n DESC LIMIT 15")
    recent = query("*", "ORDER BY started DESC LIMIT 30")
    out.append('<div class="m-grid"><section class="card m-chart"><h2>Топ наших треків</h2>')
    for i, track in enumerate(tracks, 1):
        url = track["url"] or ""
        title = track["title"] or "Без назви"
        out.append(f'<div class="m-row"><span class="m-rank">{i:02}</span>'
                   f'<span class="m-cover" aria-hidden="true"></span>'
                   f'<div class="m-title">{_link(title, url)}<small>{esc(track["uploader"] or "")}</small></div>'
                   f'{bar(track["n"], tracks[0]["n"])}<b>×{track["n"]}</b>')
        if can_play and not title.startswith("📻 ") and url.startswith(("https://", "http://")):
            out.append(f'<button hidden type="button" class="m-play" data-id="{int(track["play_id"])}" '
                       f'aria-label="Увімкнути в Діскорді: {esc(title)}" title="Увімкнути в Діскорді">▶</button>'
                       f'<button hidden type="button" class="m-addl" data-play="{int(track["play_id"])}" data-title="{esc(title)}" '
                       f'aria-label="У плейлист: {esc(title)}" title="Додати в плейлист">'
                       f'<span aria-hidden="true">＋</span><span class="m-addl-t"> У плейлист</span></button>')
        elif can_play:
            out.append('<span class="m-play-slot" aria-hidden="true"></span>')
        out.append('</div>')
    out.append('</section><aside class="stack"><section class="card"><h2>Діджеї</h2>')
    for i, dj in enumerate(djs, 1):
        out.append(f'<div class="m-row"><span class="m-rank">{i:02}</span>'
                   f'<div class="m-title">{who(dj["user_id"])}'
                   f'<small>{esc(core.fmt_dur(dj["t"]))} · пропущено {dj["s"]}</small></div>'
                   f'<b><span class="sr-only">Треків </span>{dj["n"]}</b></div>')
    out.append('</section><section class="card"><h2>Виконавці й канали</h2>')
    for i, artist in enumerate(artists, 1):
        out.append(f'<div class="m-row"><span class="m-rank">{i:02}</span>'
                   f'<div class="m-title">{esc(artist["uploader"])}</div><b>×{artist["n"]}</b></div>')
    if not artists:
        out.append(empty("Виконавців не вказано"))
    out.append('</section></aside></div>' + joke(fun.time_joke(played, "music")))
    out.append('<section class="card m-recent"><h2>Що грало останнім</h2>')
    for row in recent:
        skipped_label = " · пропущено" if row["skipped"] else ""
        out.append(f'<div class="m-row"><span class="m-rank">{when(row["started"])}</span>'
                   f'<div class="m-title">{_link(row["title"], row["url"])}'
                   f'<small>{esc(dirs.name(row["user_id"]))}{skipped_label}</small></div></div>')
    return "".join(out) + '</section></div>'
