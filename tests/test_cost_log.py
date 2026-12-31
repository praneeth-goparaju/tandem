"""The cost check and the daily totals read run times, which are stored in UTC, as local days."""

from __future__ import annotations

import logging
import time
from datetime import datetime

import pytest

from src.orchestrator import runner


@pytest.fixture
def berlin(monkeypatch, isolated_db):
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    monkeypatch.setattr(runner, "get_db", isolated_db.get_db)
    yield isolated_db
    monkeypatch.undo()
    time.tzset()


def add_run(db, started_at: str, cost: float) -> None:
    db.insert_agent_run(
        db.get_db(), agent="discovery", provider="claude", model="m", status="success", duration_ms=1,
        started_at=started_at, completed_at=started_at, cost_usd=cost,
    )


def test_a_cycle_is_not_part_of_the_average_it_is_compared_with(berlin, caplog):
    for day in (1, 2, 3):
        add_run(berlin, f"2026-10-0{day}T05:00:00", 1.0)
    add_run(berlin, "2026-10-04T05:00:10", 2.2)  # 07:00:10 in Berlin
    with caplog.at_level(logging.INFO):
        runner._check_cost_anomaly("all_morning", [{"agent": "discovery"}], datetime(2026, 10, 4, 7, 0))
    assert "2.2× normal" in caplog.text


@pytest.mark.parametrize("now, total", [
    (datetime(2026, 10, 4, 0, 30), "$1.000"),   # 22:30 UTC the day before
    (datetime(2026, 10, 3, 23, 30), "$6.000"),
])
def test_the_daily_total_covers_the_local_day(berlin, monkeypatch, caplog, now, total):
    add_run(berlin, "2026-10-02T21:59:00", 8.0)  # 23:59 on the 2nd
    add_run(berlin, "2026-10-02T22:10:00", 2.0)  # 00:10 on the 3rd
    add_run(berlin, "2026-10-03T21:00:00", 4.0)
    add_run(berlin, "2026-10-03T22:10:00", 1.0)  # 00:10 on the 4th

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now

    monkeypatch.setattr(runner, "datetime", Clock)
    monkeypatch.setattr("src.db.get_db", berlin.get_db)
    with caplog.at_level(logging.INFO):
        runner._log_daily_rollup()
    assert f"date={now:%Y-%m-%d} agents=1 total={total}" in caplog.text
