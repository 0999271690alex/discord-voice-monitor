"""Безкоштовні ігри: роздачі Epic Games Store і Steam (повні ігри зі знижкою 100%). Ключі не потрібні."""
from __future__ import annotations

import datetime as dt
import re

import httpx

EPIC_API = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
STEAM_SEARCH = "https://store.steampowered.com/search/results/"
UA = {"User-Agent": "Mozilla/5.0 (voice-monitor bot)"}
APPID = re.compile(r"/apps/(\d+)/")


def _ts(s: str | None) -> int | None:
    if not s:
        return None
    return int(dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def _epic_slug(e: dict) -> str | None:
    for m in (e.get("catalogNs") or {}).get("mappings") or []:
        if m.get("pageSlug"):
            return m["pageSlug"]
    for m in e.get("offerMappings") or []:
        if m.get("pageSlug"):
            return m["pageSlug"]
    slug = (e.get("productSlug") or "").removesuffix("/home")
    return slug or None


def _epic_image(e: dict) -> str | None:
    imgs = {i.get("type"): i.get("url") for i in e.get("keyImages") or []}
    return imgs.get("OfferImageWide") or imgs.get("DieselStoreFrontWide") or imgs.get("Thumbnail")


async def epic(client: httpx.AsyncClient) -> list[dict]:
    """Ігри, які Epic роздає зараз (now=True) або роздаватиме незабаром (now=False)."""
    r = await client.get(EPIC_API, params={"locale": "uk", "country": "UA", "allowCountries": "UA"}, timeout=20)
    r.raise_for_status()
    out = []
    for e in r.json()["data"]["Catalog"]["searchStore"]["elements"]:
        slug = _epic_slug(e)
        if not slug or e.get("title", "").lower().startswith("mystery game"):
            continue
        promo = e.get("promotions") or {}
        for now, key in ((True, "promotionalOffers"), (False, "upcomingPromotionalOffers")):
            offers = [o for p in promo.get(key) or [] for o in p.get("promotionalOffers") or []
                      if (o.get("discountSetting") or {}).get("discountPercentage") == 0]
            if offers:
                o = offers[0]
                out.append({"id": f"epic:{e['id']}:{o.get('startDate')}", "store": "Epic Games", "title": e["title"],
                            "url": f"https://store.epicgames.com/uk/p/{slug}", "image": _epic_image(e),
                            "start": _ts(o.get("startDate")), "end": _ts(o.get("endDate")), "now": now})
                break
    return out


async def steam(client: httpx.AsyncClient) -> list[dict]:
    """Повні ігри в Steam, які зараз безкоштовні зі знижкою 100% (без DLC і free-to-play)."""
    r = await client.get(STEAM_SEARCH, params={"maxprice": "free", "specials": 1, "category1": 998, "json": 1,
                                               "count": 50, "cc": "ua"}, headers=UA, timeout=20)
    r.raise_for_status()
    out = []
    for it in r.json().get("items") or []:
        m = APPID.search(it.get("logo") or "")
        if not m:
            continue
        appid = int(m.group(1))
        out.append({"id": f"steam:{appid}", "store": "Steam", "title": it.get("name", str(appid)),
                    "url": f"https://store.steampowered.com/app/{appid}/",
                    "image": f"https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg",
                    "start": None, "end": None, "now": True})
    return out


async def all_free(client: httpx.AsyncClient) -> tuple[list[dict], list[str]]:
    """(ігри, помилки) — одне джерело впало, інше все одно покажемо."""
    games, errors = [], []
    for name, fn in (("Epic", epic), ("Steam", steam)):
        try:
            games += await fn(client)
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as e:
            errors.append(f"{name}: {e.__class__.__name__}")
    return games, errors
