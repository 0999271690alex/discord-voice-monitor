"""Імпорт PUBG. Базові результати доступні й без файлу телеметрії."""
import asyncio
from collections import Counter
import json
import logging
import re
import time

import httpx

import pubg

log = logging.getLogger(__name__)
LIMIT = 48 * 1024 * 1024  # Реальний матч із 6667 атаками займає 34 379 170 байтів.
FAILURES = (httpx.HTTPError, pubg.PubgError, TimeoutError, ValueError, KeyError, TypeError, AttributeError)


def _events(data, accounts):
    """Декодуємо по одній події, не створюємо об’єкти для всього матчу одночасно."""
    text = data.decode("utf-8-sig").strip()
    if not text.startswith("[") or not text.endswith("]"):
        raise ValueError("telemetry")
    decoder = json.JSONDecoder()
    weapons = {a: Counter() for a in accounts}
    revives = Counter()
    i, complete = 1, False
    while i < len(text) - 1:
        while text[i].isspace() or text[i] == ",":
            i += 1
        if text[i] == "]":
            break
        ev, i = decoder.raw_decode(text, i)
        kind = ev.get("_T")
        if kind == "LogMatchEnd":
            complete = True
        elif kind == "LogPlayerRevive":
            acc = (ev.get("reviver") or {}).get("accountId")
            if acc in weapons and (ev.get("victim") or {}).get("accountId") != acc:
                revives[acc] += 1
        elif kind == "LogPlayerAttack":
            acc = (ev.get("attacker") or {}).get("accountId")
            item = (ev.get("weapon") or {}).get("itemId", "")
            if acc in weapons and ev.get("attackType") == "Weapon" and item.startswith("Item_Weapon_"):
                name = item.removeprefix("Item_Weapon_").removesuffix("_C")
                weapons[acc][{"HK416": "M416", "BerylM762": "Beryl M762"}.get(name, name)] += 1
    if not complete:
        raise ValueError("incomplete telemetry")
    return weapons, revives


async def _telemetry(client, url, accounts):
    # Лише CDN PUBG. Адресу файлу не записуємо ні в БД, ні в журнал.
    if not re.fullmatch(r"https://telemetry-cdn\.pubg\.com/[\w./-]+\.json", url or ""):
        raise ValueError("telemetry URL")
    body = bytearray()
    async with asyncio.timeout(30):
        async with client.stream("GET", url, follow_redirects=False, timeout=12,
                                 headers={"Accept-Encoding": "gzip", "Accept": "application/vnd.api+json"}) as r:
            r.raise_for_status()
            async for chunk in r.aiter_bytes(65536):
                if len(body) + len(chunk) > LIMIT:
                    raise ValueError("telemetry size")
                body.extend(chunk)
    return await asyncio.to_thread(_events, body, accounts)


def _remember(c, mid, state):
    c.execute("""INSERT INTO pubg_match_sync VALUES(?,?,1,?)
              ON CONFLICT(match_id) DO UPDATE SET state=excluded.state,
              attempts=CASE WHEN state=excluded.state THEN attempts+1 ELSE 1 END,retry_at=excluded.retry_at""",
              (mid, state, int(time.time()) + 1500))


def _save(c, mid, match, accounts, telemetry):
    weapons, revives = telemetry or ({}, {})
    c.execute("SAVEPOINT pubg_game")
    try:
        for acc in accounts:
            p = match["players"][acc]
            c.execute("INSERT OR REPLACE INTO pubg_matches VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (mid, acc, match["ts"], match["mode"], match["map"], p["place"], match["teams"],
                       p["kills"], p["damage"], p["survived"], json.dumps(p["mates"], ensure_ascii=False)))
            c.execute("""INSERT INTO pubg_details VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(match_id,account_id) DO UPDATE SET roster=excluded.roster,
                       team_rank=excluded.team_rank, duration=excluded.duration, team=excluded.team,
                       revives=COALESCE(excluded.revives,revives), weapons=COALESCE(excluded.weapons,weapons)""",
                      (mid, acc, p["roster"], p["team_rank"], match["duration"], json.dumps(p["team"], ensure_ascii=False),
                       p["revives"] if p["revives"] is not None else revives.get(acc, 0) if telemetry else None,
                       json.dumps(weapons[acc]) if telemetry else None))
        _remember(c, mid, "ok" if telemetry else "no_events")
    except Exception:
        c.execute("ROLLBACK TO pubg_game")
        raise
    finally:
        c.execute("RELEASE pubg_game")


async def sync(c, client, accounts, batch=150):
    """Спершу нові пари матч + гравець, далі поповнення деталей із доступного вікна."""
    now = int(time.time())
    ids = {}
    for offset in range(0, len(accounts), 10):
        if offset:
            await asyncio.sleep(7)
        try:
            ids.update(await pubg.recent_match_ids(accounts[offset:offset+10], client))
        except FAILURES as exc:
            log.warning("PUBG: не вдалося отримати список матчів (%s)", type(exc).__name__)
    want = {}
    for acc in accounts:
        for mid in ids.get(acc, []):
            want.setdefault(mid, set()).add(acc)
    missing, backfill, retries = {}, [], []
    pending = Counter()
    for mid, expected in want.items():
        state = c.execute("SELECT state,attempts,retry_at FROM pubg_match_sync WHERE match_id=?", (mid,)).fetchone()
        if state and state[0] == "skip":
            continue
        rows = c.execute("""SELECT m.account_id,d.roster FROM pubg_matches m LEFT JOIN pubg_details d
                         USING(match_id,account_id) WHERE m.match_id=? AND mode!='skip'""", (mid,)).fetchall()
        absent = expected.difference(a for a, _ in rows)
        if absent:
            missing[mid] = absent
            pending.update(absent)
        elif expected.difference(a for a, roster in rows if roster):
            backfill.append(mid)
        elif state and state[0] == "no_events" and state[1] < 3 and state[2] <= now:
            retries.append(mid)

    mine = set(accounts)
    budget = 10  # важкі файли телеметрії на цикл
    for index, mid in enumerate((list(missing) + backfill[:8] + retries[:3])[:batch]):
        if not budget and mid not in missing:
            break
        if index:
            await asyncio.sleep(0.5)
        try:
            match = await pubg.match(mid, client)
            if match is None:
                _remember(c, mid, "skip")
                pending.subtract(missing.get(mid, ()))
                continue
            linked = mine.intersection(match["players"])
            if not linked:
                continue
            telemetry = None
            if budget and match["telemetry"]:
                budget -= 1
                try:
                    telemetry = await _telemetry(client, match["telemetry"], linked)
                except FAILURES as exc:
                    log.warning("PUBG: телеметрія недоступна (%s)", type(exc).__name__)
            _save(c, mid, match, linked, telemetry)
            if mid in missing:
                pending.subtract(missing[mid] & linked)
        except FAILURES as exc:
            log.warning("PUBG: не вдалося оновити матч (%s)", type(exc).__name__)
    for acc in accounts:
        status = "error" if acc not in ids else "partial" if pending[acc] > 0 else "ok"
        c.execute("""INSERT INTO pubg_health VALUES(?,?,?,?,?)
                   ON CONFLICT(account_id) DO UPDATE SET attempted=excluded.attempted,
                   last_ok=COALESCE(excluded.last_ok,last_ok),status=excluded.status,pending=excluded.pending""",
                  (acc, now, now if status == "ok" else None, status, max(0, pending[acc])))
