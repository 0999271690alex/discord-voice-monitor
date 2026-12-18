"""Власні плейлисти людей на сторінці «Музика».

Таблиці лежать у базі сайту (voice.db): база музичного бота (plays.db) для сайту лише читається, а плейлисти треба
писати. Плейлист видно лише власнику, поки він не натисне «Показати друзям». Чужий приватний плейлист для сайту
«не існує» (404), чужий показаний можна читати й грати, але не змінювати (403).
Адреси треків беруться лише з наших джерел (історія бота, показані добірки, поточна черга бота) і проходять
musiccontrol.clean_url. Усі POST: сесія, same-origin, CSRF (musiccontrol._guard) і ліміт дій на людину.
Стан у памʼяті (_hits) тримає лише один воркер uvicorn, як і в musiccontrol.
"""
import time
import unicodedata
from collections import deque
from contextlib import contextmanager

from fastapi.responses import JSONResponse

import musiccontrol as mc
import ytm_public

MAX_LISTS = 20
MAX_ITEMS = 200
PLAY_MAX = 100          # стільки бот приймає за один раз; решту людина додасть другим натисканням
NAME_MAX = 40
RATE_N, RATE_S = 40, 60  # не більше 40 змін за хвилину на людину
_hits: dict[int, deque] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS music_lists(id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL, name TEXT NOT NULL, shared INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS music_lists_user ON music_lists(guild_id, user_id);
CREATE TABLE IF NOT EXISTS music_list_items(id INTEGER PRIMARY KEY AUTOINCREMENT, list_id INTEGER NOT NULL,
    pos INTEGER NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, artist TEXT NOT NULL DEFAULT '',
    cover TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS music_list_items_list ON music_list_items(list_id, pos);
"""

TEXTS = {
    "name": "Впиши назву плейлиста (до 40 символів).",
    "lists limit": "Плейлистів вже 20: це максимум. Видали непотрібний або вибери один зі своїх.",
    "items limit": "У плейлисті вже 200 треків: це максимум. Прибери зайві або додай в інший плейлист.",
    "dup": "Цей трек вже є в плейлисті.",
    "missing": "Цього вже нема: можливо, його видалили. Онови сторінку.",
    "gone": "Цього треку вже нема в плейлисті. Онови сторінку.",
    "not yours": "Це не твій плейлист.",
    "bad track": "Цей трек не вдалося додати: радіо й посилання не на трек не підходять. Радіо в плейлист не додати.",
    "silent": "Зараз нічого не грає. Увімкни трек у Діскорді й спробуй ще раз.",
    "empty": "У плейлисті ще нема треків. Додай їх кнопкою «＋ У плейлист».",
    "rate": "Забагато дій. Зачекай хвилинку.",
    "invalid": "Онови сторінку й спробуй ще раз.",
    "offline": "Музичний бот зараз не відповідає. Спробуй за кілька хвилин.",
}


def init(db):
    db.c.executescript(SCHEMA)


def fail(code, status):
    return JSONResponse({"ok": False, "error": code, "text": TEXTS[code]}, status_code=status)


def _id(value):
    return value if type(value) is int and 0 < value < 2**63 else None


def clean_name(raw):
    """Назва → рядок до 40 символів без керуючих і невидимих знаків, або None."""
    if not isinstance(raw, str):
        return None
    name = " ".join(unicodedata.normalize("NFC", raw).split())
    if not 1 <= len(name) <= NAME_MAX or any(unicodedata.category(c)[0] == "C" for c in name):
        return None
    return name


def _limited(uid):
    now = time.monotonic()
    hits = _hits.setdefault(uid, deque())
    while hits and now - hits[0] > RATE_S:
        hits.popleft()
    if len(hits) >= RATE_N:
        return True
    hits.append(now)
    if len(_hits) > 500:
        for key in [k for k, v in _hits.items() if not v or now - v[-1] > RATE_S]:
            del _hits[key]
    return False


@contextmanager
def _tx(db):
    db.c.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.c.execute("ROLLBACK")
        raise
    db.c.execute("COMMIT")


# ─── Читання ────────────────────────────────────────────────────────────────

def _list(db, gid, lid):
    rows = db.q("SELECT * FROM music_lists WHERE id=? AND guild_id=?", (lid, gid)) if _id(lid) else []
    return rows[0] if rows else None


def _visible(row, uid):
    return bool(row) and (row["user_id"] == uid or bool(row["shared"]))


def _items(db, lid):
    return db.q("SELECT * FROM music_list_items WHERE list_id=? ORDER BY pos, id", (lid,))


def _item_json(row):
    return {"id": row["id"], "title": row["title"], "artist": row["artist"], "cover": ytm_public.safe_img(row["cover"])}


def _summary(row, uid, name_of, count, cover):
    return {"id": row["id"], "name": row["name"], "shared": bool(row["shared"]), "count": count,
            "cover": ytm_public.safe_img(cover), "mine": row["user_id"] == uid,
            "author": name_of(row["user_id"]), "author_id": str(row["user_id"])}


_SUMMARY_SQL = ("SELECT l.*, (SELECT COUNT(*) FROM music_list_items i WHERE i.list_id=l.id) AS n, "
                "COALESCE((SELECT cover FROM music_list_items i WHERE i.list_id=l.id AND cover<>'' "
                "ORDER BY pos LIMIT 1), '') AS cov FROM music_lists l ")


def _summary_by_id(db, gid, lid, uid, name_of):
    row = db.q(_SUMMARY_SQL + "WHERE l.id=? AND l.guild_id=?", (lid, gid))[0]
    return _summary(row, uid, name_of, row["n"], row["cov"])


def overview(db, gid, uid, name_of):
    """Мої плейлисти й показані друзями (без моїх) — лише короткі дані, треки підвантажуються при розгортанні."""
    mine = [_summary(r, uid, name_of, r["n"], r["cov"]) for r in db.q(
        _SUMMARY_SQL + "WHERE l.guild_id=? AND l.user_id=? ORDER BY l.id", (gid, uid))]
    friends = [_summary(r, uid, name_of, r["n"], r["cov"]) for r in db.q(
        _SUMMARY_SQL + "WHERE l.guild_id=? AND l.shared=1 AND l.user_id<>? ORDER BY l.id DESC LIMIT 100", (gid, uid))]
    return {"ok": True, "mine": mine, "friends": friends,
            "limits": {"lists": MAX_LISTS, "items": MAX_ITEMS, "name": NAME_MAX}}


def detail(db, gid, uid, lid, name_of):
    """Один плейлист із треками. Чужий приватний → None (404)."""
    row = _list(db, gid, lid)
    if not _visible(row, uid):
        return None
    full = _summary_by_id(db, gid, lid, uid, name_of)
    full["items"] = [_item_json(r) for r in _items(db, lid)]
    return {"ok": True, "list": full}


# ─── Зміни ──────────────────────────────────────────────────────────────────

def _owned(db, gid, uid, lid):
    """(рядок, None) для власного плейлиста; інакше (None, відповідь): 404 приватний чужий, 403 показаний чужий."""
    row = _list(db, gid, lid)
    if not row or not _visible(row, uid):
        return None, fail("missing", 404)
    if row["user_id"] != uid:
        return None, fail("not yours", 403)
    return row, None


def _renumber(db, lid, ids):
    for pos, item_id in enumerate(ids, 1):
        db.x("UPDATE music_list_items SET pos=? WHERE id=? AND list_id=?", (pos, item_id, lid))


def _make_list(db, gid, uid, name, items):
    """Створити плейлист із треками (items уже перевірені) одним запитом."""
    with _tx(db):
        if db.q("SELECT COUNT(*) AS n FROM music_lists WHERE guild_id=? AND user_id=?", (gid, uid))[0]["n"] >= MAX_LISTS:
            return None
        lid = db.x("INSERT INTO music_lists(guild_id, user_id, name, shared, created_at) VALUES(?,?,?,0,?)",
                   (gid, uid, name, int(time.time())))
        for pos, it in enumerate(items[:MAX_ITEMS], 1):
            db.x("INSERT INTO music_list_items(list_id, pos, title, url, artist, cover) VALUES(?,?,?,?,?,?)",
                 (lid, pos, it["title"], it["url"], it["artist"], it["cover"]))
    return lid


def _track_ok(title, url, artist, cover):
    """Сирі дані джерела → безпечний запис або None. Адреса: білий список, один трек, не плейлист."""
    url = mc.clean_url(url)
    url = url and mc.clean_url(mc.single_track(url))
    if not url or mc.is_playlist(url):
        return None
    title = mc._text(title, 200) or "Без назви"
    if title.startswith("📻 "):
        return None
    return {"title": title, "url": url, "artist": mc._text(artist, 120), "cover": ytm_public.safe_img(cover)}


def _from_token(token):
    url = ytm_public.resolve(token)
    if not url:
        return None
    for section in list(ytm_public._sections.values()):
        for track in section.get("tracks", []):
            if track.get("id") == token:
                return _track_ok(track.get("title"), url, track.get("artist"), track.get("cover"))
    return _track_ok("Трек з YouTube Music", url, "", "")


def _from_play(music_q, gid, play_id):
    rows = music_q("SELECT title, url, uploader FROM plays WHERE guild_id=? AND id=? AND title NOT LIKE '📻 %'",
                   (gid, play_id))
    return _track_ok(rows[0]["title"], rows[0]["url"], rows[0]["uploader"], "") if rows else None


async def post(action, request, uid, gid, db, music_q, name_of):
    """Усі POST /music/lists/<action>. Повертає dict (200) або JSONResponse із помилкою."""
    data, denied = await mc._guard(request, uid)
    if denied:
        return denied
    handler = _ACTIONS.get(action)
    if not handler:
        return fail("invalid", 404)
    if action != "play" and _limited(uid):
        return fail("rate", 429)
    return await handler(data, uid, gid, db, music_q, name_of)


async def _create(data, uid, gid, db, music_q, name_of):
    name = clean_name(data.get("name"))
    if not name:
        return fail("name", 400)
    lid = _make_list(db, gid, uid, name, [])
    if lid is None:
        return fail("lists limit", 409)
    return {"ok": True, "list": _summary_by_id(db, gid, lid, uid, name_of), "text": f"Створено плейлист «{name}»"}


async def _rename(data, uid, gid, db, music_q, name_of):
    row, bad = _owned(db, gid, uid, data.get("list"))
    if bad:
        return bad
    name = clean_name(data.get("name"))
    if not name:
        return fail("name", 400)
    db.x("UPDATE music_lists SET name=? WHERE id=?", (name, row["id"]))
    return {"ok": True, "list": _summary_by_id(db, gid, row["id"], uid, name_of), "text": "Назву змінено"}


async def _delete(data, uid, gid, db, music_q, name_of):
    row, bad = _owned(db, gid, uid, data.get("list"))
    if bad:
        return bad
    with _tx(db):
        db.x("DELETE FROM music_list_items WHERE list_id=?", (row["id"],))
        db.x("DELETE FROM music_lists WHERE id=?", (row["id"],))
    return {"ok": True, "id": row["id"], "text": f"Плейлист «{row['name']}» видалено"}


async def _share(data, uid, gid, db, music_q, name_of):
    row, bad = _owned(db, gid, uid, data.get("list"))
    if bad:
        return bad
    if type(data.get("shared")) is not bool:
        return fail("invalid", 400)
    db.x("UPDATE music_lists SET shared=? WHERE id=?", (int(data["shared"]), row["id"]))
    text = "Тепер плейлист бачать друзі" if data["shared"] else "Тепер плейлист бачиш тільки ти"
    return {"ok": True, "list": _summary_by_id(db, gid, row["id"], uid, name_of), "text": text}


async def _add(data, uid, gid, db, music_q, name_of):
    row, bad = _owned(db, gid, uid, data.get("list"))
    if bad:
        return bad
    if db.q("SELECT COUNT(*) AS n FROM music_list_items WHERE list_id=?", (row["id"],))[0]["n"] >= MAX_ITEMS:
        return fail("items limit", 409)
    if data.get("now") is True:
        snapshot = await mc.queue_snapshot(gid)
        if snapshot is None:
            return fail("offline", 502)
        if getattr(snapshot, "radio_now", False):
            return fail("bad track", 404)          # поточний трек — радіо; перший у списку вже інший трек
        if not snapshot:
            return fail("silent", 404)
        item = snapshot[0]
    elif _id(data.get("play")):
        item = _from_play(music_q, gid, data["play"])
    elif isinstance(data.get("token"), str):
        item = _from_token(data["token"])
    else:
        return fail("invalid", 400)
    if not item:
        return fail("bad track", 404)
    with _tx(db):
        if not db.q("SELECT 1 FROM music_lists WHERE id=? AND user_id=?", (row["id"], uid)):
            return fail("missing", 404)              # плейлист видалили, поки чекали бота
        if db.q("SELECT 1 FROM music_list_items WHERE list_id=? AND url=?", (row["id"], item["url"])):
            return fail("dup", 409)
        n = db.q("SELECT COUNT(*) AS n, COALESCE(MAX(pos),0) AS top FROM music_list_items WHERE list_id=?",
                 (row["id"],))[0]
        if n["n"] >= MAX_ITEMS:
            return fail("items limit", 409)
        db.x("INSERT INTO music_list_items(list_id, pos, title, url, artist, cover) VALUES(?,?,?,?,?,?)",
             (row["id"], n["top"] + 1, item["title"], item["url"], item["artist"], item["cover"]))
    return {"ok": True, "list": _summary_by_id(db, gid, row["id"], uid, name_of),
            "text": f"Додано в «{row['name']}»"}


async def _remove(data, uid, gid, db, music_q, name_of):
    row, bad = _owned(db, gid, uid, data.get("list"))
    if bad:
        return bad
    item = _id(data.get("item"))
    if not item:
        return fail("invalid", 400)
    with _tx(db):
        found = [r for r in _items(db, row["id"]) if r["id"] == item]
        ids = [r["id"] for r in _items(db, row["id"])]
        if item not in ids:
            return fail("gone", 404)
        title = found[0]["title"]
        db.x("DELETE FROM music_list_items WHERE id=? AND list_id=?", (item, row["id"]))
        ids.remove(item)
        _renumber(db, row["id"], ids)
    return {"ok": True, "title": title, "text": f"Прибрано з «{row['name']}»: {title}",
            **detail(db, gid, uid, row["id"], name_of)}


async def _move(data, uid, gid, db, music_q, name_of):
    row, bad = _owned(db, gid, uid, data.get("list"))
    if bad:
        return bad
    item, step = _id(data.get("item")), data.get("dir")
    if not item or type(step) is not int or step not in (-1, 1):
        return fail("invalid", 400)
    with _tx(db):
        ids = [r["id"] for r in _items(db, row["id"])]
        if item not in ids:
            return fail("gone", 404)
        i = ids.index(item)
        j = i + step
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
            _renumber(db, row["id"], ids)
    return {"ok": True, **detail(db, gid, uid, row["id"], name_of)}


async def _save_queue(data, uid, gid, db, music_q, name_of):
    name = clean_name(data.get("name")) if data.get("name") not in (None, "") else None
    if data.get("name") not in (None, "") and not name:
        return fail("name", 400)
    if db.q("SELECT COUNT(*) AS n FROM music_lists WHERE guild_id=? AND user_id=?", (gid, uid))[0]["n"] >= MAX_LISTS:
        return fail("lists limit", 409)
    snapshot = await mc.queue_snapshot(gid)
    if snapshot is None:
        return fail("offline", 502)
    items, seen = [], set()
    for track in snapshot:
        if track["url"] not in seen:
            seen.add(track["url"])
            items.append(track)
    if not items:
        return fail("silent", 404)
    lid = _make_list(db, gid, uid, name or "Черга " + time.strftime("%d.%m"), items)
    if lid is None:
        return fail("lists limit", 409)
    summary = _summary_by_id(db, gid, lid, uid, name_of)
    return {"ok": True, "list": summary, "text": f"Чергу збережено як «{summary['name']}»: {summary['count']} {mc._tracks_word(summary['count'])}"
            + ("" if not getattr(snapshot, "partial", False) else
               ". Це не вся черга: бот ще не віддає її повністю.")}


async def _play(data, uid, gid, db, music_q, name_of):
    row = _list(db, gid, data.get("list"))
    if not _visible(row, uid):
        return fail("missing", 404)
    rows = _items(db, row["id"])
    if data.get("item") is not None:
        item = _id(data["item"])
        rows = [r for r in rows if r["id"] == item]
        if not rows:
            return fail("gone", 404)
    if not rows:
        return fail("empty", 404)
    if limited := mc._throttle(uid):
        return limited
    key = (uid, ("list", row["id"], rows[0]["id"] if data.get("item") is not None else 0))
    if key in mc._recent:
        return mc.error("duplicate", 429)
    if data.get("item") is not None:
        return await mc._send(uid, gid, rows[0]["url"], key)
    batch = [{"url": r["url"], "title": r["title"], "artist": r["artist"], "cover": ytm_public.safe_img(r["cover"])}
             for r in rows[:PLAY_MAX]]
    result = await mc._send(uid, gid, None, key, items=batch)
    if isinstance(result, dict) and len(rows) > PLAY_MAX:
        result["text"] += f" (лише перші {PLAY_MAX}, решта лишилась у плейлисті)"
    return result


_ACTIONS = {"create": _create, "rename": _rename, "delete": _delete, "share": _share, "add": _add,
            "remove": _remove, "move": _move, "save-queue": _save_queue, "play": _play}
