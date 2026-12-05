"""Мем «пацанська цитата»: білий фон, фото праворуч, великі білі слова з чорною обводкою ліворуч.

Цитати — власні, у жанрі інтернет-мемів; це пародія, а не справжні слова актора (на картинці — «(не) Джейсон Стейтем»).
Фото не входять у репозиторій: адміни додають свої через /setup statham-photo, вони лежать у data/statham/.
"""
from __future__ import annotations

import io
import os
import random

from PIL import Image, ImageDraw, ImageFont, ImageOps

BASE = os.path.dirname(os.path.abspath(__file__))
PHOTOS = os.getenv("STATHAM_DIR", os.path.join(BASE, "data", "statham"))
FONT_CYR = os.path.join(BASE, "static", "onest-cyr.woff2")
FONT_LAT = os.path.join(BASE, "static", "onest-lat.woff2")
W, H = 1400, 1050
PHOTO_EXT = (".png", ".jpg", ".jpeg", ".webp")

QUOTES = [
    "Одна катка — і ти зіграв катку",
    "Якщо вовк мовчить — у нього вимкнений мікрофон",
    "Хто рано встає — той у войсі сам",
    "Не той вовк, хто вовк, а той, хто зайшов у войс",
    "Краще пізно, ніж без лута",
    "Справжній чоловік не виходить з войсу. Войс виходить із нього",
    "Вовк не скаржиться на пінг. Вовк грає з тим пінгом, що дали",
    "Якщо тебе вбили першим — ти першим дізнався, що гра почалась",
    "Не важливо, скільки разів ти впав. Важливо, що ти лутав аптечки",
    "Один у полі не воїн. Один у войсі — теж",
    "Хто не ризикує — той не стрибає в Мілтару",
    "Двічі в одну синю зону не заходять. Заходять тричі",
    "Тиша у войсі — теж розмова",
    "Якщо не можеш перемогти — перезайди",
    "Справжній пацан не просить хілку. Він ділиться останньою",
    "AFK — це теж позиція",
    "Не той друг, хто пише «го», а той, хто заходить",
    "Сильний не той, хто не падає, а той, хто встає без ревайву",
    "Програв раз. Програв двічі. Це вже стабільність",
    "Мета не виправдовує засоби. Мета виправдовує кемперство",
    "Вовк не боїться кемперів. Вовк сам кемпер",
    "Якщо ти це читаєш — ти вже не AFK",
    "Не відкладай на завтра те, що можна програти сьогодні",
    "Мікрофон вимкнув — думки залишились",
    "Помилитися може кожен. Але не кожен — з AWP",
    "Сон — для тих, у кого немає войсу",
    "Хто не з нами — той в іншому каналі",
    "Справжній пацан завжди повертається. Особливо в лобі",
    "Якщо впав — лежи красиво",
    "Вовк ніколи не скаже «я лагаю». Вовк лагає мовчки",
    "Можна забрати перемогу. Стрік у войсі — ніколи",
    "Один вечір у войсі — і це вже традиція",
    "Друг пізнається в біді. Тіммейт — у клатчі",
    "Розумний учиться на чужих смертях. Мудрий — на своїх реплеях",
    "Не роби сьогодні того, за що завтра забанять",
    "Хочеш перемогти — спершу зайди в гру",
    "Справжній боєць не рахує смерті. Їх рахує статистика",
    "Кожен постріл — це постріл",
    "Не той переміг, хто вижив, а той, хто вижив",
    "Сьогодні ти лутаєш. Завтра — тебе",
    "Найкраща тактика — та, що спрацювала",
    "Якщо в тебе нема плану — значить, ти рашиш",
    "Немає слабких гравців. Є сильні тіммейти",
    "Головне в житті — вчасно натиснути «готовий»",
]


def _font(size: int, weight: int = 800) -> tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont]:
    """Onest (змінний шрифт) потрібної ваги: кириличний і латинський файли окремо."""
    out = []
    for path in (FONT_CYR, FONT_LAT):
        f = ImageFont.truetype(path, size)
        try:
            f.set_variation_by_axes([weight])
        except (OSError, AttributeError):
            pass
        out.append(f)
    return out[0], out[1]


def _is_cyr(ch: str) -> bool:
    return "Ѐ" <= ch <= "ӿ" or ch == "№"


def _runs(text: str):
    """Розбити рядок на шматки «кирилиця / решта» — для кожного свій файл шрифту."""
    run, cyr = "", None
    for ch in text:
        c = _is_cyr(ch) if ch.strip() else cyr
        if cyr is None or c == cyr:
            run += ch
        else:
            yield run, cyr
            run = ch
        cyr = c
    if run:
        yield run, bool(cyr)


def _width(d: ImageDraw.ImageDraw, text: str, fonts) -> float:
    return sum(d.textlength(r, font=fonts[0] if c else fonts[1]) for r, c in _runs(text))


def _draw(d: ImageDraw.ImageDraw, xy, text: str, fonts, stroke: int, fill="white"):
    x, y = xy
    for r, c in _runs(text):
        f = fonts[0] if c else fonts[1]
        d.text((x, y), r, font=f, fill=fill, stroke_width=stroke, stroke_fill="black")
        x += d.textlength(r, font=f)


def _wrap(d, words, fonts, maxw):
    lines, cur = [], ""
    for w in words:
        t = f"{cur} {w}".strip()
        if not cur or _width(d, t, fonts) <= maxw:
            cur = t
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def photos() -> list[str]:
    if not os.path.isdir(PHOTOS):
        return []
    return sorted(os.path.join(PHOTOS, f) for f in os.listdir(PHOTOS) if f.lower().endswith(PHOTO_EXT))


def add_photo(data: bytes, name: str) -> str:
    """Зберегти фото (перевіривши, що це картинка) → шлях. Великі зменшуються до висоти мему."""
    im = Image.open(io.BytesIO(data))
    im = ImageOps.exif_transpose(im)
    im.load()
    if im.height > H:
        im = im.resize((round(im.width * H / im.height), H), Image.LANCZOS)
    os.makedirs(PHOTOS, exist_ok=True)
    base = "".join(c for c in os.path.splitext(name)[0] if c.isalnum() or c in "-_")[:40] or "photo"
    path = os.path.join(PHOTOS, f"{base}.png")
    n = 2
    while os.path.exists(path):
        path = os.path.join(PHOTOS, f"{base}-{n}.png")
        n += 1
    im.save(path)
    return path


def render(quote: str, photo: str | None = None) -> bytes:
    """PNG-мем: фото праворуч на всю висоту, цитата ліворуч, рядки рівно розкладені по висоті."""
    canvas = Image.new("RGB", (W, H), "white")
    text_right = W - 40
    if photo:
        im = ImageOps.exif_transpose(Image.open(photo)).convert("RGBA")
        im = im.resize((max(1, round(im.width * H / im.height)), H), Image.LANCZOS)
        if im.width > W * 0.62:  # широке фото — обрізаємо до правих ~60%
            im = im.crop((im.width - int(W * 0.62), 0, im.width, H))
        x = W - im.width
        canvas.paste(im, (x, 0), im)
        text_right = x + 40  # трохи заходимо на фото — обводка тримає читабельність
    d = ImageDraw.Draw(canvas)
    words = quote.upper().split()
    top, bottom, left = 50, H - 70, 22
    maxw = text_right - left
    for size in range(124, 38, -4):
        fonts = _font(size)
        lines = _wrap(d, words, fonts, maxw)
        line_h = size * 1.12
        if len(lines) * line_h <= bottom - top and all(_width(d, ln, fonts) <= maxw for ln in lines):
            break
    n = len(lines)
    gap = (bottom - top - n * line_h) / (n - 1) if n > 1 else 0
    gap = min(gap, size * 1.4)  # не розтягувати 2 рядки на весь екран
    block = n * line_h + (n - 1) * gap
    y = top + (bottom - top - block) / 2
    stroke = max(3, size // 20)
    for ln in lines:
        _draw(d, (left, y), ln, fonts, stroke)
        y += line_h + gap
    tag = _font(24, 500)
    _draw(d, (left, H - 44), "(не) Джейсон Стейтем", tag, 0, fill=(130, 130, 130))
    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()


def random_meme(exclude: str | None = None) -> tuple[bytes, str]:
    """(PNG, цитата) — випадкова цитата на випадковому фото (без фото — лише текст)."""
    pool = [q for q in QUOTES if q != exclude] or QUOTES
    q = random.choice(pool)
    ph = photos()
    return render(q, random.choice(ph) if ph else None), q
