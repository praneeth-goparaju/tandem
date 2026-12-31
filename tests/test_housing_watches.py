"""A house search that did not work is never reported as "nothing new"."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from src.brain.housing import scrapers, search, storage
from src.brain.housing.models import Listing
from src.brain.mcp.tools import housing
from src.orchestrator.config import HOUSING_CORRIDOR

if not HOUSING_CORRIDOR.configured:  # pragma: no cover
    pytest.skip("housing_corridor not configured (private user/ overlay absent)", allow_module_level=True)


def _listing(source: str, number: int) -> Listing:
    return Listing(
        source=source, source_id=str(number), url=f"https://www.{source}.de/{number}", postcode="12345",
        title=f"Haus Nummer{'abcdefgh'[number]} Garten", price_eur=400_000 + number * 50_000,
    )


@pytest.fixture
def sources(monkeypatch):
    """What each source answers: a list of listings, or an error."""
    conn = sqlite3.connect(":memory:")
    storage._init_schema(conn)
    monkeypatch.setattr(search, "get_db", lambda: conn)
    monkeypatch.setattr(housing, "get_db", lambda: conn)
    answers: dict[str, list[Listing] | Exception] = {"immowelt": [], "kleinanzeigen": []}

    def scraper(name):
        async def ask(_criteria):
            answer = answers[name]
            if isinstance(answer, Exception):
                raise answer
            return answer
        return ask

    monkeypatch.setattr(scrapers, "ALL_SCRAPERS", {name: scraper(name) for name in answers})
    storage.save_watch(conn, "family home", {"area": "musterstadt"})
    yield answers
    conn.close()


def _process() -> str:
    return asyncio.run(housing.process_watches({}))["content"][0]["text"]


def _last_run(sources) -> str | None:
    return storage.list_watches(housing.get_db())[0]["last_run_at"]


def test_a_watch_whose_sources_all_failed_says_so_and_does_not_count_as_a_run(sources):
    sources.update(immowelt=RuntimeError("HTTP 403 (blocked)"), kleinanzeigen=RuntimeError("HTTP 403"))
    text = _process()
    assert "already seen" not in text and "0 new" not in text
    assert "did not work" in text and "immowelt" in text and "kleinanzeigen" in text and "403" in text
    assert _last_run(sources) is None


def test_a_watch_with_one_failed_source_names_it_beside_the_new_listings(sources):
    sources.update(immowelt=RuntimeError("HTTP 403 (blocked)"), kleinanzeigen=[_listing("kleinanzeigen", 1)])
    text = _process()
    assert "1 new" in text and "immowelt (HTTP 403 (blocked))" in text
    assert _last_run(sources) is not None
    again = _process()
    assert "0 new" in again and "immowelt (HTTP 403 (blocked))" in again


def test_a_watch_that_ran_says_nothing_about_failures(sources):
    sources.update(immowelt=[_listing("immowelt", 2)], kleinanzeigen=[_listing("kleinanzeigen", 1)])
    assert "2 new" in _process()
    second = _process()
    assert "0 new" in second and "not searched" not in second.lower() and "did not work" not in second


def test_an_old_watch_for_an_unknown_city_is_named_and_the_others_still_run(sources):
    storage.save_watch(housing.get_db(), "far away", {"area": "berlin"})
    sources["immowelt"] = [_listing("immowelt", 2)]
    text = _process()
    assert "1 new" in text
    assert "berlin" in text and "Musterstadt" in text


def _reply(call):
    from src.brain.mcp.caller_context import ToolCaller, caller_scope

    with caller_scope(ToolCaller(agent="housing", area="housing", is_reply=True)):
        return asyncio.run(call)


@pytest.mark.parametrize("tool", ["search_houses", "watch_search"])
def test_an_unknown_city_is_refused_with_the_configured_ones(sources, tool):
    sources["kleinanzeigen"] = [_listing("kleinanzeigen", 1)]
    result = _reply(getattr(housing, tool)({"name": "x", "area": "Berlin"}))
    text = result["content"][0]["text"]
    assert result.get("is_error") is True
    assert "Berlin" in text and "Musterstadt" in text and "Beispieldorf" in text
    assert [watch["name"] for watch in storage.list_watches(housing.get_db())] == ["family home"]


@pytest.mark.parametrize("area", ["Musterstadt", " muster-stadt ", "beispieldorf", "", None])
def test_every_configured_spelling_and_the_default_are_accepted(sources, area):
    sources["kleinanzeigen"] = [_listing("kleinanzeigen", 1)]
    result = _reply(housing.search_houses({"area": area}))
    assert "Found 1" in result["content"][0]["text"]


def test_the_housing_agent_is_told_that_a_failed_search_is_not_silence():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "config/agents/housing.md").read_text()
    silence = text[text.index("## When there are zero new listings"):]
    assert "did not work" in silence
