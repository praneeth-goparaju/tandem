from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from src.brain.mcp.tools import icloud_read


class _Date:
    def __init__(self, when: datetime) -> None:
        self._when = when

    def timeIntervalSince1970(self) -> float:  # noqa: N802 - EventKit name
        return self._when.timestamp()


class _Components:
    def __init__(self, when: datetime) -> None:
        self._when = when

    def date(self) -> _Date:
        return _Date(self._when)


class _Calendar:
    def title(self) -> str:
        return "Family"


class _Reminder:
    def __init__(
        self, title: str, due: datetime | None, completed: datetime | None = None
    ) -> None:
        self._title = title
        self._due = due
        self._completed = completed

    def title(self) -> str:
        return self._title

    def calendar(self) -> _Calendar:
        return _Calendar()

    def isCompleted(self) -> bool:  # noqa: N802
        return self._completed is not None

    def completionDate(self) -> _Date | None:  # noqa: N802
        return None if self._completed is None else _Date(self._completed)

    def priority(self) -> int:
        return 0

    def dueDateComponents(self) -> _Components | None:  # noqa: N802
        return None if self._due is None else _Components(self._due)

    def alarms(self) -> list[Any]:
        return []

    def calendarItemIdentifier(self) -> str:  # noqa: N802
        return f"id-{self._title}"


NOW = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)


def _three() -> list[_Reminder]:
    return [
        _Reminder("tomorrow", NOW + timedelta(days=1)),
        _Reminder("last week", NOW - timedelta(days=7)),
        _Reminder("no due", None),
    ]


def test_ordered_for_listing_puts_overdue_first_and_undated_last() -> None:
    items = _three()

    ordered = icloud_read._ordered_for_listing(items, icloud_read._reminder_due_local)

    assert [r.title() for r in ordered] == ["last week", "tomorrow", "no due"]


def test_undated_reminders_keep_their_order() -> None:
    items = [_Reminder("b", None), _Reminder("a", None)]

    ordered = icloud_read._ordered_for_listing(items, icloud_read._reminder_due_local)

    assert [r.title() for r in ordered] == ["b", "a"]


def test_limit_one_returns_the_overdue_reminder(monkeypatch) -> None:
    class Store:
        def calendarsForEntityType_(self, kind):  # noqa: N802
            return [_Calendar()]

        def predicateForIncompleteRemindersWithDueDateStarting_ending_calendars_(  # noqa: N802
            self, start, end, calendars
        ):
            return object()

        def fetchRemindersMatchingPredicate_completion_(self, predicate, callback):  # noqa: N802
            callback(_three())

    monkeypatch.setattr(icloud_read, "eventkit_store", lambda: Store())

    result = asyncio.run(icloud_read.reminders_list({"limit": 1}))

    text = result["content"][0]["text"]
    assert "last week" in text
    assert "tomorrow" not in text


def _store(items: list[_Reminder]) -> Any:
    class Store:
        def calendarsForEntityType_(self, kind):  # noqa: N802
            return [_Calendar()]

        def predicateForRemindersInCalendars_(self, calendars):  # noqa: N802
            return object()

        def fetchRemindersMatchingPredicate_completion_(self, predicate, callback):  # noqa: N802
            callback(items)

    return Store


def test_completed_reminders_follow_the_open_ones_last_completed_first(monkeypatch) -> None:
    old = [
        _Reminder(f"old {n}", NOW - timedelta(days=400), NOW - timedelta(days=300 + n))
        for n in range(3)
    ]
    items = [*old, _Reminder("yesterday", None, NOW - timedelta(days=1)), *_three()]
    monkeypatch.setattr(icloud_read, "eventkit_store", _store(items))

    result = asyncio.run(icloud_read.reminders_list({"include_completed": True, "limit": 5}))

    lines = result["content"][0]["text"].splitlines()
    titles = [line.split("title=[")[1].split("]")[0] for line in lines[:-1]]
    assert titles == ["last week", "tomorrow", "no due", "yesterday", "old 0"]
    assert "| completed=2026-11-17 " in lines[3] and "completed=" not in lines[0]
    assert lines[-1] == "NOTE: only the first 5 reminders are listed; there are more."


def test_a_complete_list_has_no_note(monkeypatch) -> None:
    monkeypatch.setattr(icloud_read, "eventkit_store", _store(_three()))

    result = asyncio.run(icloud_read.reminders_list({"include_completed": True, "limit": 3}))

    assert "NOTE" not in result["content"][0]["text"]
