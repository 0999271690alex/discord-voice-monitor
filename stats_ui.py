"""Presentation helpers for the monochrome statistics / games shell."""
import html
import re

STATS_PATHS = frozenset({
    "/", "/leaderboard", "/games", "/games/accounts", "/games/pick", "/tanks", "/pubg", "/cs",
    "/graph", "/records", "/history", "/moderation", "/birthdays", "/guide",
})
_PROFILE = re.compile(r"/(?:u|games)/[0-9]+")


def stats_shell(path: str, active: str) -> bool:
    path = path.partition("?")[0].rstrip("/") or "/"
    if path == "/music" or active == "/music":      # музика лишається у світлому «кіно»-вигляді
        return False
    if active and active not in STATS_PATHS:
        return False
    return path in STATS_PATHS or bool(_PROFILE.fullmatch(path))


def stats_head(path: str, active: str) -> bool:
    """Лише шапка сайту (без решти моно-вигляду): сторінка «Музика» має шапку як статистика, тіло зі старим виглядом."""
    path = path.partition("?")[0].rstrip("/") or "/"
    return path == "/music" or active == "/music"


_ICONS = {
    "/": '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
    "/leaderboard": '<path d="M3 20h18M5 20v-5h4v5m1 0V7h4v13m1 0v-9h4v9"/>',
    "/kino": '<rect x="3" y="8" width="18" height="13" rx="2"/><path d="M3 8l-1-4 18-2 1 4-18 2m3-5 3 4m4-5 3 4m-13 6h18"/>',
    "/games": '<path d="M7 7h10c2.3 0 3.1 2.3 3.7 5l.8 4c.3 1.8-1.3 2.7-2.6 1.6L16 15H8l-2.9 2.6c-1.3 1.1-2.9.2-2.6-1.6l.8-4c.6-2.7 1.4-5 3.7-5Z"/><path d="M6 11h4m-2-2v4m8-2h.01m2 2h.01"/>',
    "/music": '<path d="M9 18V5l11-2v13M9 9l11-2"/><ellipse cx="6" cy="18" rx="3" ry="2"/><ellipse cx="17" cy="16" rx="3" ry="2"/>',
    "/records": '<path d="M8 3h8v6a4 4 0 0 1-8 0V3Zm0 2H4v2a4 4 0 0 0 4 4m8-6h4v2a4 4 0 0 1-4 4m-4 2v6m-4 2h8"/>',
    "more": '<path d="M5 12h.01m7 0h.01m7 0h.01" stroke-width="3"/>',
}


def nav_label(key: str, text: str) -> str:
    for prefix in ("🎬 ", "🎮 ", "🔗 ", "🎂 "):
        text = text.replace(prefix, "")
    graphic = _ICONS.get(key)
    label = html.escape(text)
    if not graphic:
        return label
    return f'<svg class="stats-nav-icon" viewBox="0 0 24 24" aria-hidden="true">{graphic}</svg>{label}'


def overview_pair(left: str, right: str) -> str:
    if not left or not right:
        return left or right
    return '<div class="stats-overview-pair">' + left + right + '</div>'


def overview_columns(left: list, right: list) -> str:
    """Дві колонки Огляду: блоки складаються стовпчиками, тож різна висота не лишає порожніх «дір».

    Кожен елемент — (роль, html); роль (forecast, live, rank, daily, pairs) — data-slot для CSS-порядку на вузьких екранах.
    """
    cols = ["".join(f'<div class="stats-slot" data-slot="{slot}">{block}</div>' for slot, block in items if block)
            for items in (left, right)]
    if not all(cols):
        return '<div class="stats-overview-col">' + "".join(cols) + '</div>' if any(cols) else ""
    return ('<div class="stats-overview-pair"><div class="stats-overview-col">' + cols[0]
            + '</div><div class="stats-overview-col">' + cols[1] + '</div></div>')
