"""Only the same task may be left out as a duplicate; a similar one is created and named."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from src.brain.plugins.tasks import _dedup, todoist


def _backend(pending=(), completed=()) -> AsyncMock:
    backend = AsyncMock()
    backend.list_pending = AsyncMock(return_value=list(pending))
    backend.list_completed = AsyncMock(return_value=list(completed))
    backend.add = AsyncMock(return_value={"id": "new-1"})
    return backend


def _add(backend, title: str, **options) -> dict:
    return asyncio.run(_dedup.dedup_and_add(backend, title, **options))


@pytest.mark.parametrize(
    "open_task, wanted",
    [
        ("Renew passport for Tom", "Renew passport for Eva"),
        ("Pay electricity bill January", "Pay electricity bill February"),
        ("Send invoice 1041 to the client", "Send invoice 1042 to the client"),
    ],
)
def test_a_task_that_only_looks_similar_is_created_and_the_other_one_is_named(
    isolated_db, open_task, wanted
) -> None:
    backend = _backend(pending=[{"id": "1", "content": open_task}])

    out = _add(backend, wanted)

    backend.add.assert_awaited_once()
    assert out["deduped"] is False and out["id"] == "new-1"
    assert open_task in out["result"]


def test_the_same_open_task_is_not_created_twice(isolated_db) -> None:
    backend = _backend(pending=[{"id": "1", "content": "Renew the passport for Tom!"}])
    out = _add(backend, "renew passport for Tom")
    backend.add.assert_not_awaited()
    assert out["deduped"] is True


def test_the_same_title_on_another_day_is_another_task(isolated_db) -> None:
    january = {"id": "1", "content": "Pay the rent", "due": {"date": "2027-01-01"}}

    backend = _backend(pending=[january])
    assert _add(backend, "Pay the rent", due="2027-02-01")["deduped"] is False
    backend.add.assert_awaited_once()

    # The first request is remembered for its own day only.
    backend = _backend()
    assert _add(backend, "Pay the rent", due="2027-03-01")["deduped"] is False
    assert _add(backend, "Pay the rent", due="2027-02-01")["deduped"] is True


def test_the_same_title_and_day_is_the_same_task(isolated_db) -> None:
    january = {"id": "1", "content": "Pay the rent", "due": {"date": "2027-01-01"}}
    for due in ("2027-01-01", "2027-01-01T09:00:00+01:00", None):
        backend = _backend(pending=[january])
        assert _add(backend, "Pay the rent", due=due)["deduped"] is True, due


@pytest.fixture
def todoist_api(monkeypatch):
    """A fake Todoist with 230 open and 120 completed tasks, at most 200 a page."""
    seen: list[httpx.Request] = []
    stock = {
        "/api/v1/tasks": ("results", [{"id": str(n), "content": f"Task {n}"} for n in range(230)]),
        "/api/v1/tasks/completed/by_completion_date": (
            "items", [{"id": f"d{n}", "content": f"Done {n}"} for n in range(120)],
        ),
    }

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        field, rows = stock[request.url.path]
        start = int(request.url.params.get("cursor") or 0)
        size = min(int(request.url.params.get("limit") or 50), 200)
        after = start + size
        return httpx.Response(
            200, json={field: rows[start:after], "next_cursor": str(after) if after < len(rows) else None}
        )

    monkeypatch.setattr(todoist, "_token", lambda: "test")
    monkeypatch.setattr(
        todoist, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer))
    )
    return seen


def test_every_open_task_is_read_not_only_the_first_page(todoist_api) -> None:
    tasks = asyncio.run(todoist.TodoistTaskManager().list_pending(project="p1"))
    assert len(tasks) == 230
    assert {request.url.params["project_id"] for request in todoist_api} == {"p1"}


def test_completed_tasks_are_those_of_the_asked_hours(todoist_api) -> None:
    tasks = asyncio.run(todoist.TodoistTaskManager().list_completed(since_hours=24, limit=70))
    assert len(tasks) == 70
    params = todoist_api[0].url.params
    since = datetime.fromisoformat(params["since"].replace("Z", "+00:00"))
    until = datetime.fromisoformat(params["until"].replace("Z", "+00:00"))
    assert round((until - since).total_seconds()) == 24 * 3600
    assert abs((datetime.now(UTC) - until).total_seconds()) < 60


def test_a_list_that_never_ends_is_an_error_and_not_a_partial_answer(monkeypatch) -> None:
    monkeypatch.setattr(todoist, "_token", lambda: "test")
    endless = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"results": [{"id": "1"}], "next_cursor": "again"})
    )
    monkeypatch.setattr(todoist, "_client", lambda: httpx.AsyncClient(transport=endless))
    with pytest.raises(RuntimeError, match="more tasks"):
        asyncio.run(todoist.TodoistTaskManager().list_pending())
