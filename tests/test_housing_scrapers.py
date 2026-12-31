from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import lzstring
import pytest

from src.orchestrator.config import HOUSING_CORRIDOR

if not HOUSING_CORRIDOR.configured:  # pragma: no cover
    pytest.skip(
        "housing_corridor not configured (private user/ overlay absent)",
        allow_module_level=True,
    )

from src.brain.housing.models import SearchCriteria  # noqa: E402
from src.brain.housing.scrapers import immowelt, kleinanzeigen  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "housing"


def _read_fixture(name: str) -> str:
    path = FIXTURES / name
    return path.read_text(encoding="utf-8")


class _FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code


class _FakeClient:
    def __init__(self, routes: dict[str, str]) -> None:
        self._routes = routes

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    async def get(self, url: str, **_kwargs):  # noqa: ANN001
        for host, html in self._routes.items():
            if host in url:
                return _FakeResponse(html)
        return _FakeResponse("", status_code=404)


def _patch_client(monkeypatch, module, html: str) -> None:
    host = getattr(module, "BASE", "").replace("https://", "").replace("http://", "") or ""
    routes = {host: html} if host else {"": html}
    monkeypatch.setattr(module._common, "client", lambda: _FakeClient(routes))


def _patch_multi(monkeypatch, **module_html) -> None:
    routes: dict[str, str] = {}
    for mod_name, html in module_html.items():
        from importlib import import_module
        mod = import_module(f"src.brain.housing.scrapers.{mod_name}")
        host = getattr(mod, "BASE", "").replace("https://", "").replace("http://", "")
        if host:
            routes[host] = html
    from src.brain.housing.scrapers import _common
    monkeypatch.setattr(_common, "client", lambda: _FakeClient(routes))


def test_kleinanzeigen_fixture_parses_listings(monkeypatch) -> None:
    _patch_client(monkeypatch, kleinanzeigen, _read_fixture("kleinanzeigen.html"))
    criteria = SearchCriteria(area="musterstadt", max_price=600_000)
    listings = asyncio.run(kleinanzeigen.search(criteria))

    assert len(listings) >= 3, f"expected ≥3 Kleinanzeigen listings, got {len(listings)}"

    for lst in listings:
        assert lst.source == "kleinanzeigen"
        assert lst.source_id, "every listing needs a stable source_id"
        assert lst.url.startswith("https://www.kleinanzeigen.de/"), lst.url
        assert lst.title, "title must not be empty"


def test_kleinanzeigen_extracts_price_for_at_least_some_listings(monkeypatch) -> None:
    _patch_client(monkeypatch, kleinanzeigen, _read_fixture("kleinanzeigen.html"))
    listings = asyncio.run(kleinanzeigen.search(SearchCriteria(area="musterstadt")))
    priced = [lst for lst in listings if lst.price_eur]
    assert priced, "no listing carried a numeric price — price parser likely broken"


def test_kleinanzeigen_max_price_filter_works(monkeypatch) -> None:
    _patch_client(monkeypatch, kleinanzeigen, _read_fixture("kleinanzeigen.html"))
    cheap = asyncio.run(kleinanzeigen.search(SearchCriteria(area="musterstadt", max_price=400_000)))
    expensive = asyncio.run(kleinanzeigen.search(SearchCriteria(area="musterstadt", max_price=900_000)))
    assert len(cheap) <= len(expensive), "tighter max_price returned MORE listings"
    for lst in cheap:
        if lst.price_eur is not None:
            assert lst.price_eur <= 400_000


def test_immowelt_fixture_parses_listings(monkeypatch) -> None:
    _patch_client(monkeypatch, immowelt, _read_fixture("immowelt.html"))
    criteria = SearchCriteria(area="musterstadt", max_price=550_000)
    listings = asyncio.run(immowelt.search(criteria))

    assert len(listings) >= 20, (
        f"expected ≥20 Immowelt listings (UFRN parser must be working); got {len(listings)}"
    )

    for lst in listings:
        assert lst.source == "immowelt"
        assert lst.source_id, "every listing needs a stable source_id"
        assert lst.url.startswith("https://www.immowelt.de/"), lst.url
        assert lst.title, "title must not be empty"


def test_immowelt_fixture_stays_minimal_and_synthetic() -> None:
    path = FIXTURES / "immowelt.html"
    html = path.read_text(encoding="utf-8")
    classifieds = immowelt._extract_classifieds(html)

    assert path.stat().st_size < 10_000
    assert "userId" not in html
    assert "__UFRN_LIFECYCLE_SERVERREQUEST__" not in html
    assert set(classifieds) == {f"synthetic-{index:02d}" for index in range(1, 21)}
    assert {
        classified["location"]["address"]["city"]
        for classified in classifieds.values()
    } == {"Musterstadt"}


def test_immowelt_extracts_rooms_and_sqm(monkeypatch) -> None:
    _patch_client(monkeypatch, immowelt, _read_fixture("immowelt.html"))
    listings = asyncio.run(immowelt.search(SearchCriteria(area="musterstadt", max_price=550_000)))

    with_rooms = [lst for lst in listings if lst.rooms is not None]
    with_sqm = [lst for lst in listings if lst.sqm is not None]
    assert len(with_rooms) / max(len(listings), 1) >= 0.7, "rooms parser miss-rate too high"
    assert len(with_sqm) / max(len(listings), 1) >= 0.7, "sqm parser miss-rate too high"


def test_immowelt_min_rooms_filter_works(monkeypatch) -> None:
    _patch_client(monkeypatch, immowelt, _read_fixture("immowelt.html"))
    big = asyncio.run(immowelt.search(SearchCriteria(area="musterstadt", max_price=550_000, min_rooms=4)))
    everything = asyncio.run(immowelt.search(SearchCriteria(area="musterstadt", max_price=550_000)))
    assert len(big) <= len(everything)
    for lst in big:
        if lst.rooms is not None:
            assert lst.rooms >= 4


def _immowelt_page(payload: object, *, key: str = "classified-serp-init-data") -> str:
    blob = lzstring.LZString().compressToBase64(json.dumps(payload))
    inner = json.dumps(json.dumps({"data": {key: blob}}))
    return f'<html><script id="__UFRN_FETCHER__">window.x = JSON.parse({inner})</script></html>'


_IMMOWELT_PAGES_IT_CANNOT_READ = {
    "bot check": "<html><title>Sind Sie ein Mensch?</title><body>Bitte warten</body></html>",
    "script renamed": _immowelt_page({}).replace("__UFRN_FETCHER__", "__OTHER__"),
    "no JSON.parse": '<html><script id="__UFRN_FETCHER__">window.x = {}</script></html>',
    "broken JSON": '<html><script id="__UFRN_FETCHER__">JSON.parse("{oops")</script></html>',
    "other key": _immowelt_page({}, key="search-data"),
    "no classifiedsData": _immowelt_page({"pageProps": {"results": []}}),
    "classifiedsData is a list": _immowelt_page({"pageProps": {"classifiedsData": [1]}}),
    "no entry can be read": _immowelt_page({"pageProps": {"classifiedsData": {"a": "text", "b": 3}}}),
}


@pytest.mark.parametrize("page", _IMMOWELT_PAGES_IT_CANNOT_READ.values(), ids=_IMMOWELT_PAGES_IT_CANNOT_READ)
def test_immowelt_page_it_cannot_read_is_an_error(monkeypatch, page) -> None:
    _patch_client(monkeypatch, immowelt, page)
    with pytest.raises(RuntimeError, match="layout"):
        asyncio.run(immowelt.search(SearchCriteria(area="musterstadt")))


def test_immowelt_page_without_hits_is_an_empty_result(monkeypatch) -> None:
    _patch_client(monkeypatch, immowelt, _immowelt_page({"pageProps": {"classifiedsData": {}}}))
    assert asyncio.run(immowelt.search(SearchCriteria(area="musterstadt"))) == []


_KLEINANZEIGEN_PAGES_IT_CANNOT_READ = {
    "bot check": "<html><title>Just a moment</title><body>Bitte warten</body></html>",
    "headings changed": _read_fixture("kleinanzeigen_2026.html").replace("<h3>", "<h4>").replace("</h3>", "</h4>"),
}


@pytest.mark.parametrize(
    "page", _KLEINANZEIGEN_PAGES_IT_CANNOT_READ.values(), ids=_KLEINANZEIGEN_PAGES_IT_CANNOT_READ,
)
def test_kleinanzeigen_page_without_readable_cards_is_an_error(monkeypatch, page) -> None:
    _patch_client(monkeypatch, kleinanzeigen, page)
    with pytest.raises(RuntimeError, match="layout"):
        asyncio.run(kleinanzeigen.search(SearchCriteria(area="musterstadt")))


def test_kleinanzeigen_says_itself_when_there_are_no_hits(monkeypatch) -> None:
    page = (
        "<html><body><h1><span>Es wurden keine Ergebnisse f\u00fcr \u201eburg\u201c in Musterstadt gefunden, </span></h1>"
        '<a href="/s-anzeige/other-ad/1-2-3">Empfohlen</a></body></html>'
    )
    _patch_client(monkeypatch, kleinanzeigen, page)
    assert asyncio.run(kleinanzeigen.search(SearchCriteria(area="musterstadt"))) == []


class _RecordingClient(_FakeClient):
    def __init__(self, routes: dict[str, str]) -> None:
        super().__init__(routes)
        self.urls: list[str] = []

    async def get(self, url: str, **kwargs):  # noqa: ANN001
        self.urls.append(url)
        return await super().get(url, **kwargs)


@pytest.mark.parametrize(("property_type", "paths", "estate_types"), [
    ("house", ["s-haus-kaufen/musterstadt/c208"], "House"),
    ("apartment", ["s-wohnung-kaufen/musterstadt/c196"], "Apartment"),
    ("any", ["s-haus-kaufen/musterstadt/c208", "s-wohnung-kaufen/musterstadt/c196"], "House,Apartment"),
])
def test_each_source_is_asked_for_the_kind_of_property_that_was_wanted(
    monkeypatch, property_type, paths, estate_types,
) -> None:
    from src.brain.housing.scrapers import _common

    client = _RecordingClient({
        "kleinanzeigen": _read_fixture("kleinanzeigen_2026.html"), "immowelt": _read_fixture("immowelt.html"),
    })
    monkeypatch.setattr(_common, "client", lambda: client)
    criteria = SearchCriteria(area="musterstadt", property_type=property_type)
    found = asyncio.run(kleinanzeigen.search(criteria))
    asyncio.run(immowelt.search(criteria))

    asked = [url for url in client.urls if "kleinanzeigen" in url]
    assert [url.split(".de/")[1].split("l1")[0] for url in asked] == paths
    assert f"estateTypes={estate_types}&" in next(url for url in client.urls if "immowelt" in url)
    assert len({listing.id for listing in found}) == len(found) == 2


def test_immowelt_without_a_place_id_for_the_city_is_an_error_and_asks_nothing(monkeypatch) -> None:
    from src.brain.housing.scrapers import _common

    client = _RecordingClient({"immowelt": _read_fixture("immowelt.html")})
    monkeypatch.setattr(_common, "client", lambda: client)
    with pytest.raises(RuntimeError, match="beispieldorf"):
        asyncio.run(immowelt.search(SearchCriteria(area="beispieldorf")))
    assert client.urls == []


def test_search_all_returns_combined_listings(monkeypatch) -> None:
    from src.brain.housing import scrapers

    _patch_multi(
        monkeypatch,
        kleinanzeigen=_read_fixture("kleinanzeigen.html"),
        immowelt=_read_fixture("immowelt.html"),
    )
    listings, _ = asyncio.run(scrapers.search_all_reporting(SearchCriteria(area="musterstadt", max_price=550_000)))

    sources = {lst.source for lst in listings}
    assert "immowelt" in sources, "immowelt missing from fan-out"
    assert "kleinanzeigen" in sources, "kleinanzeigen missing from fan-out"
    assert len(listings) >= 20


def test_kleinanzeigen_reads_the_2026_card_layout(monkeypatch) -> None:
    _patch_client(monkeypatch, kleinanzeigen, _read_fixture("kleinanzeigen_2026.html"))
    listings = asyncio.run(kleinanzeigen.search(SearchCriteria(area="musterstadt")))
    by_id = {lst.source_id: lst for lst in listings}
    first, second = by_id["9000000001"], by_id["9000000002"]
    assert first.title == "Reihenhaus mit Garten in Musterstadt"
    assert first.url == "https://www.kleinanzeigen.de/s-anzeige/reihenhaus-mit-garten-in-musterstadt/9000000001-208-1"
    assert (first.price_eur, first.rooms, first.sqm, first.postcode) == (489_000, 5, 128, "12345")
    assert first.city == "musterstadt"
    assert (second.price_eur, second.rooms, second.sqm) == (720_000, 6, 142.5)


def test_kleinanzeigen_page_it_cannot_read_is_an_error(monkeypatch) -> None:
    page = '<html><body><div><a href="/s-anzeige/haus/1-208-1">Haus</a></div></body></html>'
    _patch_client(monkeypatch, kleinanzeigen, page)
    with pytest.raises(RuntimeError, match="layout"):
        asyncio.run(kleinanzeigen.search(SearchCriteria(area="musterstadt")))


def test_a_blocked_or_broken_source_is_reported_not_counted_as_empty(monkeypatch) -> None:
    from src.brain.housing.scrapers import _common, search_all_reporting

    class Blocked(_FakeClient):
        async def get(self, url, **_kwargs):
            if "immowelt" in url:
                return _FakeResponse("", status_code=403)
            return _FakeResponse(_read_fixture("kleinanzeigen_2026.html"))

    monkeypatch.setattr(_common, "client", lambda: Blocked({}))
    listings, failures = asyncio.run(search_all_reporting(SearchCriteria(area="musterstadt")))
    assert {lst.source for lst in listings} == {"kleinanzeigen"}
    assert set(failures) == {"immowelt"} and "403" in failures["immowelt"]


def test_the_scraper_client_never_follows_redirects():
    from src.brain.housing.scrapers import _common

    client = _common.client()
    try:
        assert client.follow_redirects is False
        assert client.trust_env is False
    finally:
        asyncio.run(client.aclose())


@pytest.mark.parametrize(
    ("said", "area"),
    [
        ("Grundstück 1.120 m², 180 m² Wohnraum", 180),
        ("119,5 m² Wohnfläche, Grund 640 qm", 119.5),
        ("Haus mit 142.75 qm", 142.75),
    ],
)
def test_kleinanzeigen_reads_german_thousands(said, area) -> None:
    from bs4 import BeautifulSoup

    article = BeautifulSoup(
        f'<article><script type="application/ld+json">{json.dumps({"description": said})}</script></article>',
        "html.parser",
    )
    assert kleinanzeigen._extract_from_jsonld(article)[1] == area


def test_two_houses_of_one_project_are_both_kept() -> None:
    from src.brain.housing.models import Listing
    from src.brain.housing.search import _dedup

    def house(source, number, price, sqm, rooms):
        return Listing(
            source=source, source_id=number, url="u", title=f"Neubau Doppelhaushälfte Musterstadt - Haus {number}",
            price_eur=price, postcode="12345", sqm=sqm, rooms=rooms,
        )

    one, two = house("a", "1", 649_000, 128, 5), house("a", "2", 655_000, 151, 6)
    again = house("b", "1", 649_000, 129, 5)
    assert _dedup([one, two, again]) == [one, two]
