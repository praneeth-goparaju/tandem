import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import icalendar
import pytest

from src.brain.mcp.tools import icloud_read


class _Calendar:
    name = "Home"

    def __init__(self, seen):
        self.seen = seen

    def search(self, *, start, end, event, expand):
        self.seen.append((start, end))
        return []


def _run(monkeypatch, args):
    seen = []

    class _Principal:
        def calendars(self):
            return [_Calendar(seen)]

    class _Client:
        def principal(self):
            return _Principal()

    monkeypatch.setattr(icloud_read, "caldav_client", lambda: _Client())
    result = asyncio.run(icloud_read.calendar_list_events(args))
    return result, seen


def test_the_same_day_twice_means_that_whole_day(monkeypatch):
    result, seen = _run(monkeypatch, {"date_from": "2026-10-18", "date_to": "2026-10-18"})
    assert not result.get("is_error"), result
    [(start, end)] = seen
    assert (start, end) == icloud_read._local_day_window(date(2026, 10, 18), date(2026, 10, 19))


def test_an_end_before_the_start_is_refused(monkeypatch):
    result, seen = _run(monkeypatch, {"date_from": "2026-10-18", "date_to": "2026-10-17"})
    assert result["is_error"] and seen == []


def _event(summary, start):
    event = icalendar.Event()
    event.add("summary", summary)
    event.add("dtstart", start)
    event.add("dtend", start + timedelta(days=1))
    calendar = icalendar.Calendar()
    calendar.add_component(event)
    return SimpleNamespace(icalendar_instance=calendar, url=f"https://x/{summary}.ics")


def _list(monkeypatch, calendars, **args):
    """The answer for ``calendars``, a dict of calendar name to its events or an error."""

    def search(events):
        def run(**_window):
            if isinstance(events, Exception):
                raise events
            return events

        return run

    held = [SimpleNamespace(name=name, search=search(events)) for name, events in calendars.items()]
    client = SimpleNamespace(principal=lambda: SimpleNamespace(calendars=lambda: held))
    monkeypatch.setattr(icloud_read, "caldav_client", lambda: client)
    window = {"date_from": "2026-12-01", "date_to": "2027-01-01"}
    result = asyncio.run(icloud_read.calendar_list_events({**window, **args}))
    assert not result.get("is_error"), result
    return result["content"][0]["text"].splitlines()


def test_a_full_calendar_does_not_hide_the_next_one(monkeypatch):
    busy = [_event(f"Meeting {n}", date(2026, 12, 2) + timedelta(days=n % 25)) for n in range(124)]
    lines = _list(monkeypatch, {"Work": busy, "Family": [_event("Dentist", date(2026, 12, 1))]})

    assert "[Dentist]" in lines[0]
    assert len(lines) == 101
    assert lines[-1] == (
        "NOTE: showing the first 100 of 125 events. Ask for fewer days or one calendar to see the rest."
    )


def test_events_in_other_zones_are_in_the_order_they_happen(monkeypatch):
    first = _event("New York", datetime.fromisoformat("2026-12-05T08:00:00-05:00"))
    second = _event("Berlin", datetime.fromisoformat("2026-12-05T15:00:00+01:00"))

    lines = _list(monkeypatch, {"Family": [second, first]})

    assert [("New York" in line, "Berlin" in line) for line in lines] == [(True, False), (False, True)]


@pytest.mark.parametrize("limit", [1, 100])
def test_a_calendar_that_could_not_be_read_is_always_named(monkeypatch, limit):
    events = [_event("A", date(2026, 12, 2)), _event("B", date(2026, 12, 3))]
    calendars = {"Work": events, "Family": OSError("no answer")}

    lines = _list(monkeypatch, calendars, limit=limit)

    assert "NOTE: the calendar [Family] could not be read, so its events are missing here." in lines


def test_the_detail_of_an_event_on_a_numbered_host_can_be_read(monkeypatch):
    """iCloud serves events from another host than the sign-in address."""
    import caldav

    url = "https://p129-caldav.icloud.com:443/1/calendars/home/one.ics"
    client = caldav.DAVClient(url="https://caldav.icloud.com", username="x", password="y")
    asked = []

    def load(self, *args, **kwargs):
        asked.append(str(self.url))
        self.data = (
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:one\r\nSUMMARY:Swimming\r\n"
            "DTSTART:20261130T113000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        return self

    monkeypatch.setattr(caldav.Event, "load", load)
    monkeypatch.setattr(icloud_read, "caldav_client", lambda: client)

    result = asyncio.run(icloud_read.calendar_get_event({"event_url": url}))

    assert not result.get("is_error"), result
    assert "summary: [Swimming]" in result["content"][0]["text"] and asked == [url]
