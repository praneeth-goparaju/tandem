from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from src.brain.slack_thread import fetch_thread, format_thread_for_prompt


def _fake_client(messages):
    c = AsyncMock()
    c.conversations_replies = AsyncMock(
        return_value={"ok": True, "messages": messages}
    )
    return c


def test_every_fetch_asks_slack_so_the_newest_message_is_there() -> None:
    """Alfred asks "Which calendar?" and the owner answers 15 seconds later."""
    thread = [{"user": "U1", "text": "Move the dentist", "ts": "1.0"}]
    client = AsyncMock()
    client.conversations_replies = AsyncMock(
        side_effect=lambda **_: {"ok": True, "messages": list(thread)}
    )

    assert len(asyncio.run(fetch_thread(client, "C1", "1.0"))) == 1
    thread += [{"bot_id": "B1", "text": "Which calendar?", "ts": "1.1"},
               {"user": "U1", "text": "Home", "ts": "1.2"}]
    assert [m["text"] for m in asyncio.run(fetch_thread(client, "C1", "1.0"))][-2:] == [
        "Which calendar?", "Home",
    ]


def _long_thread_client(count: int, *, page: int = 40, fails_at: int | None = None):
    messages = [{"user": "U1", "text": str(n), "ts": f"1.{n:03d}"} for n in range(count)]

    async def replies(*, channel, ts, limit, cursor=None):
        start = int(cursor or 0)
        if fails_at is not None and start >= fails_at:
            raise TimeoutError("slow")
        end = start + min(page, limit)
        following = str(end) if end < count else ""
        return {"ok": True, "messages": messages[start:end],
                "response_metadata": {"next_cursor": following}}

    client = AsyncMock()
    client.conversations_replies = replies
    return client


def test_a_long_thread_keeps_its_first_message_and_the_newest() -> None:
    out = asyncio.run(fetch_thread(_long_thread_client(130), "C1", "1.0", limit=50))
    assert [m["text"] for m in out] == ["0", *map(str, range(81, 130))]


def test_a_thread_that_cannot_be_read_to_its_end_is_not_shown_as_whole() -> None:
    out = asyncio.run(fetch_thread(_long_thread_client(130, fails_at=80), "C1", "1.0", limit=50))
    assert out == []


def test_fetch_thread_returns_empty_on_api_error() -> None:
    client = AsyncMock()
    client.conversations_replies = AsyncMock(
        return_value={"ok": False, "error": "channel_not_found"}
    )

    out = asyncio.run(fetch_thread(client, "C", "1.0"))
    assert out == []


def test_format_thread_for_prompt_uses_user_names() -> None:
    msgs = [
        {"user": "U1", "text": "root message", "ts": "1.0"},
        {"user": "U2", "text": "a reply", "ts": "1.1"},
        {"bot_id": "B1", "text": "bot reply", "ts": "1.2"},
    ]
    out = format_thread_for_prompt(msgs, user_names={"U1": "Alice", "U2": "Bob"})
    assert "[Alice]: root message" in out
    assert "[Bob]: a reply" in out
    assert "[brain]: bot reply" in out


def test_format_thread_skips_empty_and_joins() -> None:
    msgs = [
        {"user": "U", "text": "", "ts": "1.0"},
        {"user": "U", "text": "something", "ts": "1.1"},
        {"subtype": "channel_join", "user": "U", "text": "joined", "ts": "1.2"},
    ]
    out = format_thread_for_prompt(msgs, user_names={"U": "P"})
    assert out == "[P]: something"


def test_format_thread_bounds_aggregate_prompt_text() -> None:
    out = format_thread_for_prompt([{"user": "U", "text": "x" * 20_000}])
    assert out.startswith("[earlier thread text truncated]")
    assert len(out) < 12_100
