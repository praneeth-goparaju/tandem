"""When modes run: weekday numbers, and the morning run after the Mac was off."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from src.orchestrator.schedule import cron_trigger

from src.orchestrator import registry, scheduler

BERLIN = ZoneInfo("Europe/Berlin")
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def fire_days(expression: str) -> list[str]:
    trigger = cron_trigger(expression, BERLIN)
    moment, days = datetime(2026, 10, 5, tzinfo=BERLIN), []  # a Monday
    for _ in range(7):
        fired = trigger.get_next_fire_time(None, moment)
        if fired and fired.date() == moment.date():
            days.append(DAYS[moment.weekday()])
        moment += timedelta(days=1)
    return days


@pytest.mark.parametrize("field, days", [
    ("*", DAYS),
    ("1", ["mon"]),
    ("0", ["sun"]),
    ("7", ["sun"]),
    ("1-5", DAYS[:5]),
    ("5-7", DAYS[4:]),
    ("0-2", ["mon", "tue", "sun"]),
    ("1,3,sat", ["mon", "wed", "sat"]),
    ("*/2", ["tue", "thu", "sat", "sun"]),
    ("1-5/2", ["mon", "wed", "fri"]),
    ("mon-fri", DAYS[:5]),
])
def test_weekday_numbers_mean_what_cron_means(field, days):
    assert fire_days(f"0 7 * * {field}") == days


@pytest.mark.parametrize("field", ["8", "5-1", "1-", "1-fri", "1/0", "x"])
def test_an_unclear_weekday_is_refused(field):
    with pytest.raises(ValueError):
        cron_trigger(f"0 7 * * {field}", BERLIN)


def test_every_schedule_is_read_by_the_same_function():
    """APScheduler counts weekdays from Monday, so its own reader runs numbers a day late."""
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "src"
    users = [p.name for p in source.rglob("*.py") if ".from_crontab(" in p.read_text()]
    assert users == ["schedule.py"]


@pytest.fixture
def morning(isolated_db, monkeypatch):
    """Start the daemon at a given time; returns the modes the catch-up ran."""
    def start(schedule: str | None, now: datetime) -> list[str]:
        ran: list[str] = []

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)

        def spawn(coro, _label, _logger):
            ran.append("all_morning")
            coro.close()

        specs = {} if schedule == "no mode" else {"all_morning": SimpleNamespace(schedule=schedule)}
        monkeypatch.setattr(registry, "MODE_SPECS", specs)
        monkeypatch.setattr(scheduler, "TZ", "Europe/Berlin")
        monkeypatch.setattr(scheduler, "datetime", Clock)
        monkeypatch.setattr(scheduler, "spawn_tracked", spawn)
        monkeypatch.delenv("BRAIN_AGENTS_PAUSED", raising=False)
        asyncio.run(scheduler._maybe_catch_up_morning())
        return ran
    return start


SATURDAY = datetime(2026, 10, 10, 7, 5, tzinfo=BERLIN)


@pytest.mark.parametrize("schedule, runs", [
    ("0 7 * * *", True),
    ("0 6,20 * * *", True),
    ("30 7 * * *", False),
    ("0 7 * * mon-fri", False),
    ("0 7 * * 1-5", False),
    (None, False),
    ("no mode", False),
])
def test_the_morning_is_caught_up_only_when_its_time_today_has_passed(morning, schedule, runs):
    assert morning(schedule, SATURDAY) == (["all_morning"] if runs else [])


def test_the_morning_is_caught_up_once(morning):
    assert morning("0 7 * * *", SATURDAY) == ["all_morning"]
    assert morning("0 7 * * *", SATURDAY + timedelta(hours=2)) == []
