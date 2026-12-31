"""Kleinanzeigen (ex eBay-Kleinanzeigen) — houses and apartments for sale.

URL patterns used:
  https://www.kleinanzeigen.de/s-haus-kaufen/{city-slug}/c208
  https://www.kleinanzeigen.de/s-wohnung-kaufen/{city-slug}/c196

Each search page embeds ad cards as <article data-adid="...">. Until October
2026 they also had the class `aditem` and named sub-elements; the newer cards
use utility classes, so they are read by structure: the heading link, the
"<postcode> <city>" span, the "m² · Zi." line and the "€" line. A page without
a card that either layout explains is an error, never "no listings", unless
the page itself says that there are no hits.
"""

from __future__ import annotations

import json
import logging
import re

from bs4 import BeautifulSoup

from src.orchestrator.config import HOUSING_CORRIDOR as _HC

from ..models import Listing, SearchCriteria
from . import _common

log = logging.getLogger(__name__)

BASE = "https://www.kleinanzeigen.de"
# category 208 = "Häuser zum Kauf", category 196 = "Eigentumswohnungen"
_HOUSES = ("s-haus-kaufen", "c208")
_APARTMENTS = ("s-wohnung-kaufen", "c196")
_CATEGORIES = {"house": (_HOUSES,), "apartment": (_APARTMENTS,)}
_NO_HITS_RE = re.compile(r"Es wurden (?:leider )?keine Ergebnisse")

CORRIDOR_LOCATION_ID = _HC.kleinanzeigen_location_id if _HC.configured else ""
CORRIDOR_RADIUS_KM = _HC.kleinanzeigen_radius_km if _HC.configured else 0

_SQM = r"(?<![\d.,])(\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d{2,4}(?:[.,]\d{1,2})?)\s*(?:m²|qm)"
_WOHNFL_SQM_RE = re.compile(_SQM + r"\s*(?:Wohnfläche|Wfl)", re.IGNORECASE)
_ANY_SQM_RE = re.compile(_SQM, re.IGNORECASE)
_ROOMS_RE = re.compile(r"(\d+(?:[.,]\d)?)\s*(?:Zimmer|Zi\.?)\b", re.IGNORECASE)


def _square_metres(match: re.Match[str]) -> float:
    """The area of a match: "1.120" is a thousand and more, "119.5" and "119,5" are not."""
    return float(re.sub(r"\.(?=\d{3})", "", match.group(1)).replace(",", "."))


def _extract_from_jsonld(article) -> tuple[float | None, float | None]:
    """Pull (rooms, sqm) out of Kleinanzeigen's embedded JSON-LD description.

    Search-result cards don't render rooms/sqm as DOM tags — but the listing's
    description blob lives in a `<script type="application/ld+json">` tag with
    free text like 'ca. 140 m² Wohnfläche' and '5 Zimmer'. Regex it out.
    """
    script = article.select_one('script[type="application/ld+json"]')
    if not script or not script.string:
        return None, None
    try:
        data = json.loads(script.string)
    except (json.JSONDecodeError, ValueError):
        return None, None
    desc = (data.get("description") or "") + " " + (data.get("title") or "")
    sqm = None
    m = _WOHNFL_SQM_RE.search(desc)
    if m:
        sqm = _square_metres(m)
    else:
        for cand in _ANY_SQM_RE.finditer(desc):
            v = _square_metres(cand)
            if 50 <= v <= 500:
                sqm = v
                break
    rooms = None
    m = _ROOMS_RE.search(desc)
    if m:
        rooms = float(m.group(1).replace(",", "."))
    return rooms, sqm


_POSTCODE_CITY_RE = re.compile(r"^\d{5}\s+\S")
_CARD_FACTS_RE = re.compile(r"m²|Zi\.", re.IGNORECASE)


def _extract_from_card(article) -> tuple[float | None, float | None]:
    for p in article.select("p"):
        text = p.get_text(" ", strip=True)
        if len(text) > 40 or not _CARD_FACTS_RE.search(text):
            continue
        sqm_match, rooms_match = _ANY_SQM_RE.search(text), _ROOMS_RE.search(text)
        sqm = _square_metres(sqm_match) if sqm_match else None
        rooms = float(rooms_match.group(1).replace(",", ".")) if rooms_match else None
        return rooms, sqm
    return None, None


def _extract_city(loc_text: str, postcode: str) -> str:
    if not loc_text:
        return ""
    import re as _re
    t = _re.sub(r"\s+", " ", loc_text).strip()
    t = _re.sub(r"\([^)]*\)", "", t).strip()
    t = t.replace(postcode, "", 1).strip(" ,·-")
    return t.split(",")[0].strip().lower()


_CITY_SLUGS = _HC.kleinanzeigen_city_slugs if _HC.configured else {}

_DEFAULT_SLUG = next(iter(_CITY_SLUGS.values())) if _CITY_SLUGS else ""


async def search(criteria: SearchCriteria) -> list[Listing]:
    # The location id and the radius choose the place and cover the whole corridor;
    # the slug is only the readable part of the address.
    slug = _CITY_SLUGS.get(criteria.area.strip().lower(), _DEFAULT_SLUG)
    found: dict[str, Listing] = {}
    async with _common.client() as c:
        for path, category in _CATEGORIES.get(criteria.property_type, (_HOUSES, _APARTMENTS)):
            resp = await c.get(f"{BASE}/{path}/{slug}/{category}{CORRIDOR_LOCATION_ID}r{CORRIDOR_RADIUS_KM}")
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}")
            for lst in _read_page(resp.text):
                if criteria.matches(lst):
                    found.setdefault(lst.id, lst)
    return list(found.values())


def _read_page(html: str) -> list[Listing]:
    soup = BeautifulSoup(html, "html.parser")
    ads = soup.select("article[data-adid]")
    if not ads and not _NO_HITS_RE.search(html):
        raise _common.layout_error("no ad cards (a changed page, or a bot check)")
    out: list[Listing] = []
    for ad in ads:
        adid = ad.get("data-adid") or ""
        href = ad.select_one("a.ellipsis") or ad.select_one("h3 a[href]")
        title = href.get_text(strip=True) if href else ""
        href_value = (href.get("href") if href else None) or ad.get("data-href")
        link = BASE + str(href_value) if href_value else ""

        price_el = ad.select_one(".aditem-main--middle--price-shipping--price") or next(
            (p for p in ad.select("p") if "€" in p.get_text()), None
        )
        price = _common.parse_price_eur(price_el.get_text() if price_el else None)

        loc_el = ad.select_one(".aditem-main--top--left") or next(
            (span.parent for span in ad.select("span") if _POSTCODE_CITY_RE.match(span.get_text(strip=True))),
            None,
        )
        loc_text = loc_el.get_text(" ", strip=True) if loc_el else ""
        postcode = _common.extract_postcode(loc_text)

        rooms, sqm = _extract_from_card(ad)
        if rooms is None or sqm is None:
            ld_rooms, ld_sqm = _extract_from_jsonld(ad)
            rooms = rooms if rooms is not None else ld_rooms
            sqm = sqm if sqm is not None else ld_sqm

        if not adid or not title:
            continue

        out.append(Listing(
            source="kleinanzeigen",
            source_id=str(adid),
            url=link,
            title=title,
            price_eur=price,
            rooms=rooms,
            sqm=sqm,
            address=loc_text,
            postcode=postcode,
            city=_extract_city(loc_text, postcode),
            raw={"loc_text": loc_text},
        ))

    if ads and not out:
        raise _common.layout_error(f"none of the {len(ads)} ad cards can be read")
    return out
