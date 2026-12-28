"""Server-rendered activity panel shared by the overview and its refresh route."""
from datetime import datetime
from html import escape

import livefeed
import web


_MONTHS = ("січня", "лютого", "березня", "квітня", "травня", "червня",
           "липня", "серпня", "вересня", "жовтня", "листопада", "грудня")
_ICONS = {
    "voice": "M4 9h4l5-5v16l-5-5H4ZM17 8q4 4 0 8m3-11q6 7 0 14",
    "game": "M8 6h8q3 0 4 4l1 6q0 4-3 2l-3-3H9l-3 3q-3 2-3-2l1-6q1-4 4-4ZM7 11h4M9 9v4m6-2h.1m2-2h.1",
    "achievement": "M7 4h10v6a5 5 0 0 1-10 0ZM7 6H3v1q0 5 4 5m10-6h4v1q0 5-4 5m-5 3v5m-4 0h8",
    "book": "M12 6q-4-3-10-2v15q6-1 10 2 4-3 10-2V4q-6-1-10 2v15M5 8l4 1m-4 3 4 1m6-4 4-1m-4 5 4-1",
    "arrow": "M4 12h16m-7-7 7 7-7 7",
    "down": "M6 9l6 6 6-6",
}


def _icon(kind):
    return f'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="{_ICONS[kind]}"/></svg>'


def _event(row, today):
    uid, kind = int(row["uid"]), row["kind"]
    stamp = datetime.fromtimestamp(row["ts"], web.core.TZ)
    day = "" if stamp.date() == today else stamp.strftime("%d.%m" if stamp.year == today.year else "%d.%m.%y") + "<br>"
    detail = web.dirs.channel(row["channel_id"]) if kind == "voice" else row["detail"]
    subtitle = f'<small>{escape(detail)}</small>' if detail else ""
    return (f'<li data-kind="{kind}"><a class="ov-event" href="/u/{uid}">'
            f'<span class="ov-face">{web.avatar_img(uid, 42)}<i class="ov-{kind}">{_icon(kind)}</i></span>'
            f'<div><p><b>{escape(web.dirs.name(uid))}</b> {escape(row["title"])}</p>{subtitle}</div>'
            f'<time datetime="{stamp.isoformat()}">{day}{stamp:%H:%M}</time></a></li>')


def _channels(online, now):
    channels = {}
    for row in online:
        channels.setdefault(row["channel_id"], []).append(row)
    out = []
    for cid, rows in channels.items():
        out.append(f'<div class="ov-chan">{_icon("voice")}{escape(web.dirs.channel(cid))}</div>')
        for row in sorted(rows, key=lambda r: r["start"]):
            uid = int(row["uid"])
            game = f'<small>{escape(row["game"])}</small>' if row["game"] else ""
            elapsed = max(0, int(now - row["start"]))
            out.append(f'<a class="ov-person" href="/u/{uid}">'
                       f'<span class="ov-face">{web.avatar_img(uid)}</span>'
                       f'<span class="ov-row"><b>{escape(web.dirs.name(uid))}</b>{game}</span>'
                       f'<time datetime="PT{elapsed}S" title="З {web.when(row["start"])}">'
                       f'{web.core.fmt_dur(elapsed)}</time></a>')
    return "".join(out) or '<p class="ov-empty">Зараз у голосових каналах нікого немає.</p>'


def _memory(memory):
    if not memory:
        return ""
    date = memory["date"]
    names = ", ".join(escape(web.dirs.name(uid)) for uid in memory["users"])
    duration = web.core.fmt_dur(memory["seconds"])
    peak = web.core.plural(memory["peak"], "людина", "людини", "людей")
    return f"""<section class="ov-memory">
      <div class="ov-picture"><img src="{escape(web.asset('forest.svg'))}" alt="" loading="lazy">
        <time datetime="{date.isoformat()}">{date:%d.%m.%Y}</time></div>
      <div class="ov-caption"><h2>Сьогодні рік тому</h2>
        <p>У каналі «{escape(web.dirs.channel(memory['channel_id']))}» щонайменше двоє були разом {duration}.</p>
        <details><summary>Хто був у каналі {_icon('down')}</summary>
          <p>{names}. На піку — {peak} одночасно.</p>
        </details>
      </div></section>"""


def render(gid, now):
    data = livefeed.snapshot(web.core.db.c, gid, now)
    stamp = datetime.fromtimestamp(now, web.core.TZ)
    count = len(data["online"])
    events = "".join(_event(row, stamp.date()) for row in data["events"])
    return f"""<div id="overview-live" class="ov-home stats-overview-anchor">
      <div class="ov-head"><div><h1>Сьогодні в Соснівці</h1>
        <p>{stamp.day} {_MONTHS[stamp.month-1]} {stamp:%Y · %H:%M}</p></div>
        <small>{count} у голосових</small>
        <a href="#overview-stats">Статистика за період {_icon('down')}</a></div>
      <a class="ov-guide" href="/guide">{_icon('book')}
        <span><b>Як працює сервер?</b><small>Статистика, ігри, музика й команди ботів</small></span>
        {_icon('arrow')}</a>
      <div class="ov-layout">
        <section class="ov-feed">
          <h2>Стрічка подій</h2>
          <div class="ov-tabs" role="group" aria-label="Фільтр подій" hidden>
            <button type="button" data-kind="all" aria-pressed="true">Усе</button>
            <button type="button" data-kind="voice" aria-pressed="false">Голосові</button>
            <button type="button" data-kind="game" aria-pressed="false">Ігри</button>
            <button type="button" data-kind="achievement" aria-pressed="false">Досягнення</button>
          </div>
          <ol class="ov-events">{events}</ol>
          <p class="ov-empty" role="status" {'hidden' if events else ''}>Подій поки немає.</p>
          <button type="button" class="ov-more" hidden>Показати ще</button>
        </section>
        <div class="ov-side">
          <section class="ov-online"><h2>У голосових каналах <span>{count}</span></h2>
            <div class="ov-channels">{_channels(data['online'], now)}</div></section>
          {_memory(data['memory'])}
        </div>
      </div></div>"""
