from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
import vobject

from src.brain.actions.handlers.update_calendar_event import (
    _apply_patch,
    _coerce,
    execute,
)


def test_coerce_existing_date_preserves_date_type() -> None:
    out = _coerce("2026-05-12", existing=date(2026, 1, 1))
    assert isinstance(out, date) and not isinstance(out, datetime)


def test_coerce_existing_datetime_preserves_datetime() -> None:
    out = _coerce("2026-05-12T14:00:00Z", existing=datetime(2026, 1, 1, 12, 0))
    assert isinstance(out, datetime)


def test_coerce_z_suffix_becomes_utc_datetime() -> None:
    out = _coerce("2026-05-12T14:00:00Z", existing=datetime(2026, 1, 1, 12, 0))
    assert out.utcoffset().total_seconds() == 0


def test_all_day_absolute_alarm_moves_with_new_start_date() -> None:
    cal = vobject.readOne(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "UID:u\r\nSUMMARY:old\r\nDTSTART;VALUE=DATE:20260512\r\n"
        "DTEND;VALUE=DATE:20260513\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\n"
        "DESCRIPTION:old\r\nTRIGGER;VALUE=DATE-TIME:20260512T070000Z\r\n"
        "END:VALARM\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    _apply_patch(cal.vevent, {"start": "2026-05-19"})

    assert cal.vevent.valarm.trigger.value.astimezone(UTC) == datetime(
        2026, 5, 19, 7, tzinfo=UTC
    )


def test_relative_alarm_is_unchanged_when_start_moves() -> None:
    cal = vobject.readOne(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "UID:u\r\nSUMMARY:old\r\nDTSTART;VALUE=DATE:20260512\r\n"
        "DTEND;VALUE=DATE:20260513\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\n"
        "DESCRIPTION:old\r\nTRIGGER:-PT15M\r\nEND:VALARM\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    _apply_patch(cal.vevent, {"start": "2026-05-19"})

    assert cal.vevent.valarm.trigger.value == timedelta(minutes=-15)


_ICLOUD_URL = "https://p15-caldav.icloud.com/u/calendars/home/event.ics"


def _mock_client() -> MagicMock:
    from caldav.lib.url import URL

    client = MagicMock()
    client.url = URL.objectify("https://p15-caldav.icloud.com/")
    return client


def test_execute_rejects_empty_patch() -> None:
    result = asyncio.run(execute({"event_url": _ICLOUD_URL}))
    assert result["ok"] is False
    assert "no fields to update" in result["result"]


def test_execute_rejects_missing_event_url() -> None:
    result = asyncio.run(execute({"summary": "x"}))
    assert result["ok"] is False
    assert "missing event_url" in result["result"]


def test_execute_rejects_non_icloud_url() -> None:
    result = asyncio.run(execute({"event_url": "https://evil.example/x", "summary": "x"}))
    assert result["ok"] is False
    assert "iCloud" in result["result"]


def _fake_412_error() -> Exception:
    try:
        from caldav.lib.error import PutError  # type: ignore[import-not-found]
    except ImportError:
        pytest.skip("caldav.lib.error.PutError not importable")
    err = PutError("412 Precondition Failed")
    err.reason = 412
    return err


def _fake_event_factory(save_side_effects):
    saves = iter(save_side_effects)

    def _save():
        next_eff = next(saves)
        if isinstance(next_eff, Exception):
            raise next_eff
        return next_eff

    fake = MagicMock()
    fake.load = MagicMock()
    fake.save = MagicMock(side_effect=lambda: _save())
    fake.data = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "UID:u\r\nSUMMARY:old\r\nDTSTART:20260101T120000Z\r\n"
        "DTEND:20260101T130000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    return fake


def test_etag_412_retries_once_then_succeeds() -> None:
    fake = _fake_event_factory([_fake_412_error(), None])
    with patch(
        "src.brain.mcp.tools._icloud.caldav_client", return_value=_mock_client(),
    ), patch("caldav.Event", return_value=fake):
        result = asyncio.run(execute({"event_url": _ICLOUD_URL, "summary": "new"}))
    assert result["ok"] is True, result
    assert fake.load.call_count == 2
    assert fake.save.call_count == 2


def test_etag_412_twice_surfaces_failure() -> None:
    fake = _fake_event_factory([_fake_412_error(), _fake_412_error()])
    with patch(
        "src.brain.mcp.tools._icloud.caldav_client", return_value=_mock_client(),
    ), patch("caldav.Event", return_value=fake):
        result = asyncio.run(execute({"event_url": _ICLOUD_URL, "summary": "new"}))
    assert result["ok"] is False
    assert "412" in result["result"] or "ETag" in result["result"]


def test_etag_bare_exception_not_misclassified() -> None:
    fake = _fake_event_factory([Exception("412 Precondition Failed"), None])
    with patch(
        "src.brain.mcp.tools._icloud.caldav_client", return_value=_mock_client(),
    ), patch("caldav.Event", return_value=fake):
        result = asyncio.run(execute({"event_url": _ICLOUD_URL, "summary": "new"}))
    assert result["ok"] is False
    assert fake.save.call_count == 1


def test_lost_update_response_is_ambiguous_not_retryable() -> None:
    fake = _fake_event_factory([TimeoutError("response lost")])
    with patch(
        "src.brain.mcp.tools._icloud.caldav_client", return_value=_mock_client(),
    ), patch("caldav.Event", return_value=fake):
        result = asyncio.run(execute({"event_url": _ICLOUD_URL, "summary": "new"}))

    assert result["ok"] is False
    assert result["ambiguous"] is True
    assert result.get("retryable") is not True


def test_save_with_real_caldav_event_puts_to_the_same_url() -> None:
    # Regression: caldav 3.x save() resolves the event path against its parent
    # calendar's URL. An Event built from only client and url has no parent, and
    # save() raised AttributeError: 'NoneType' object has no attribute 'url'.
    client = _mock_client()
    client.request.return_value = MagicMock(
        status=200,
        headers={"ETag": '"e1"'},
        raw=(
            "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
            "UID:u\r\nSUMMARY:old\r\nDTSTART:20260101T120000Z\r\n"
            "DTEND:20260101T130000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
        ),
    )
    client.put.return_value = MagicMock(status=204, headers={})
    with patch("src.brain.mcp.tools._icloud.caldav_client", return_value=client):
        result = asyncio.run(execute({"event_url": _ICLOUD_URL, "summary": "new"}))

    assert result["ok"] is True, result
    put_url, put_body = client.put.call_args.args[:2]
    assert str(put_url) == _ICLOUD_URL
    assert "SUMMARY:new" in put_body


def test_etag_mismatch_error_retries_once_then_succeeds() -> None:
    # caldav 3.x raises ETagMismatchError (not a PutError) for a 412 on an
    # event loaded with an ETag; it must still count as a lost ETag race.
    from caldav.lib.error import ETagMismatchError

    fake = _fake_event_factory([ETagMismatchError("412 Precondition Failed"), None])
    with patch(
        "src.brain.mcp.tools._icloud.caldav_client", return_value=_mock_client(),
    ), patch("caldav.Event", return_value=fake):
        result = asyncio.run(execute({"event_url": _ICLOUD_URL, "summary": "new"}))
    assert result["ok"] is True, result
    assert fake.save.call_count == 2


def _two_alarm_event(start_line: str = "DTSTART:20260512T140000Z",
                     end_line: str = "DTEND:20260512T150000Z") -> vobject.base.Component:
    return vobject.readOne(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        f"UID:u\r\nSUMMARY:old\r\n{start_line}\r\n{end_line}\r\n"
        "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:old\r\nTRIGGER:-PT15M\r\n"
        "END:VALARM\r\n"
        "BEGIN:VALARM\r\nACTION:AUDIO\r\nTRIGGER:-P1D\r\nEND:VALARM\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )


def _alarm_blocks(ics: str) -> list[str]:
    text = ics.replace("\r\n", "\n")
    blocks = []
    while "BEGIN:VALARM" in text:
        head, _, rest = text.partition("BEGIN:VALARM")
        body, _, text = rest.partition("END:VALARM")
        blocks.append(body)
    return blocks


def test_update_replaces_alarm_not_duplicates() -> None:
    cal = _two_alarm_event()

    _apply_patch(cal.vevent, {"alert_minutes": 60})

    blocks = _alarm_blocks(cal.serialize())
    assert len(blocks) == 1
    assert "ACTION:DISPLAY" in blocks[0]
    assert "TRIGGER:-PT60M" in blocks[0]


def test_update_alert_zero_is_at_start() -> None:
    cal = _two_alarm_event()

    _apply_patch(cal.vevent, {"alert_minutes": 0})

    blocks = _alarm_blocks(cal.serialize())
    assert len(blocks) == 1
    assert "TRIGGER:-PT0M" in blocks[0]


def test_update_adds_alarm_when_event_has_none() -> None:
    cal = vobject.readOne(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "UID:u\r\nSUMMARY:old\r\nDTSTART:20260512T140000Z\r\n"
        "DTEND:20260512T150000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )

    _apply_patch(cal.vevent, {"alert_minutes": 30})

    blocks = _alarm_blocks(cal.serialize())
    assert len(blocks) == 1
    assert "TRIGGER:-PT30M" in blocks[0]


def test_update_without_alert_minutes_leaves_alarms_alone() -> None:
    cal = _two_alarm_event()

    _apply_patch(cal.vevent, {"summary": "new"})
    _apply_patch(cal.vevent, {"summary": "newer", "alert_minutes": None})

    blocks = _alarm_blocks(cal.serialize())
    assert len(blocks) == 2
    assert "TRIGGER:-PT15M" in blocks[0]


def test_update_all_day_alert_is_local_morning_of_the_new_start() -> None:
    cal = _two_alarm_event("DTSTART;VALUE=DATE:20260512", "DTEND;VALUE=DATE:20260513")

    _apply_patch(cal.vevent, {"start": "2026-05-19", "alert_minutes": 60})

    assert len(cal.vevent.valarm_list) == 1
    assert cal.vevent.valarm.trigger.value.astimezone(UTC) == datetime(
        2026, 5, 19, 6, tzinfo=UTC
    )


@pytest.mark.parametrize("value", [True, -1, "5", 1.5, 10081])
def test_update_rejects_bad_alert_minutes_without_loading(value) -> None:
    with patch("src.brain.mcp.tools._icloud.caldav_client") as client:
        result = asyncio.run(execute({"event_url": _ICLOUD_URL, "alert_minutes": value}))

    assert result["ok"] is False
    assert "alert_minutes" in result["result"]
    client.assert_not_called()


def test_update_with_only_alert_minutes_is_a_real_update() -> None:
    fake = _fake_event_factory([None])
    with patch(
        "src.brain.mcp.tools._icloud.caldav_client", return_value=_mock_client(),
    ), patch("caldav.Event", return_value=fake):
        result = asyncio.run(execute({"event_url": _ICLOUD_URL, "alert_minutes": 45}))

    assert result["ok"] is True, result
    assert "TRIGGER:-PT45M" in fake.data


def test_update_with_only_none_alert_minutes_has_nothing_to_update() -> None:
    result = asyncio.run(execute({"event_url": _ICLOUD_URL, "alert_minutes": None}))

    assert result["ok"] is False
    assert "no fields to update" in result["result"]


_BERLIN = (
    "BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\n"
    "BEGIN:STANDARD\r\nDTSTART:19961027T030000\r\nRRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r\n"
    "TZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\nTZNAME:CET\r\nEND:STANDARD\r\n"
    "BEGIN:DAYLIGHT\r\nDTSTART:19810329T020000\r\nRRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r\n"
    "TZOFFSETFROM:+0100\r\nTZOFFSETTO:+0200\r\nTZNAME:CEST\r\nEND:DAYLIGHT\r\nEND:VTIMEZONE\r\n"
)
_START = "DTSTART;TZID=Europe/Berlin:20261214T090000"
_END = "DTEND;TZID=Europe/Berlin:20261214T100000"
_SERIES = (
    "DTSTART;TZID=Europe/Berlin:20260903T160000",
    "DTEND;TZID=Europe/Berlin:20260903T170000",
    "RRULE:FREQ=WEEKLY;UNTIL=20270128T150000Z",
    "EXDATE;TZID=Europe/Berlin:20261001T160000",
    "EXDATE:20261224T150000Z",
)


def _ics(*lines: str, zone: str = _BERLIN) -> str:
    body = "".join(f"{line}\r\n" for line in lines)
    return (
        f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{zone}BEGIN:VEVENT\r\nUID:u\r\nSUMMARY:Swimming\r\n"
        f"{body}END:VEVENT\r\nEND:VCALENDAR\r\n"
    )


def _updated(ics: str, payload: dict) -> tuple[dict, str | None]:
    """The outcome of ``payload`` on the stored event ``ics``, and what was saved, if anything."""
    event = MagicMock()
    event.data = ics
    with (
        patch("src.brain.mcp.tools._icloud.caldav_client", return_value=_mock_client()),
        patch("src.brain.actions.handlers.update_calendar_event._event_at", return_value=event),
    ):
        outcome = asyncio.run(execute({"event_url": _ICLOUD_URL, **payload}))
    return outcome, event.data if event.save.called else None


def _times(ics: str | None) -> tuple[str, str]:
    """Start and end as ``calendar_list`` reads them, which is through icalendar."""
    import icalendar

    assert ics is not None
    (event,) = icalendar.Calendar.from_ical(ics).walk("VEVENT")
    return event.decoded("DTSTART").isoformat(), event.decoded("DTEND").isoformat()


def _occurrences(ics: str | None, first: date, last: date) -> list[str]:
    import icalendar
    import recurring_ical_events

    assert ics is not None
    calendar = icalendar.Calendar.from_ical(ics)
    found = recurring_ical_events.of(calendar).between(first, last)
    return sorted(event.decoded("DTSTART").isoformat() for event in found)


@pytest.mark.parametrize("zone", [_BERLIN, ""], ids=["with VTIMEZONE", "zone name only"])
def test_a_moved_event_keeps_its_zone_and_shows_the_time_that_was_asked_for(zone: str) -> None:
    outcome, saved = _updated(
        _ics(_START, _END, zone=zone),
        {"start": "2026-12-17T17:00:00+01:00", "end": "2026-12-17T18:30:00+01:00"},
    )

    assert outcome["ok"], outcome
    assert _times(saved) == ("2026-12-17T17:00:00+01:00", "2026-12-17T18:30:00+01:00")
    assert saved is not None and "DTSTART;TZID=Europe/Berlin:20261217T170000\r\n" in saved


def test_an_unknown_zone_name_is_replaced_by_utc() -> None:
    outcome, saved = _updated(
        _ics("DTSTART;TZID=My Zone:20261214T090000", "DTEND;TZID=My Zone:20261214T100000", zone=""),
        {"start": "2026-12-17T17:00:00+01:00"},
    )

    assert outcome["ok"], outcome
    assert saved is not None and "My Zone" not in saved
    assert _times(saved) == ("2026-12-17T16:00:00+00:00", "2026-12-17T17:00:00+00:00")


@pytest.mark.parametrize(
    ("lines", "start", "times"),
    [
        (
            (_START, _END),
            "2026-12-16T15:00:00+01:00",
            ("2026-12-16T15:00:00+01:00", "2026-12-16T16:00:00+01:00"),
        ),
        (
            ("DTSTART:20261214T080000Z", "DTEND:20261214T093000Z"),
            "2026-12-16T15:00:00+01:00",
            ("2026-12-16T14:00:00+00:00", "2026-12-16T15:30:00+00:00"),
        ),
        (
            ("DTSTART;VALUE=DATE:20261214", "DTEND;VALUE=DATE:20261217"),
            "2026-12-20",
            ("2026-12-20", "2026-12-23"),
        ),
    ],
    ids=["zone", "UTC", "all day"],
)
def test_a_new_start_alone_keeps_the_length(
    lines: tuple[str, ...], start: str, times: tuple[str, str]
) -> None:
    outcome, saved = _updated(_ics(*lines), {"start": start})

    assert outcome["ok"], outcome
    assert _times(saved) == times


def test_a_duration_stays_until_an_end_is_given() -> None:
    lines = (_START, "DURATION:PT45M")
    _, moved = _updated(_ics(*lines), {"start": "2026-12-16T15:00:00+01:00"})
    _, ended = _updated(_ics(*lines), {"end": "2026-12-14T11:00:00+01:00"})

    assert moved is not None and "DURATION:PT45M" in moved and "DTEND" not in moved
    assert ended is not None and "DURATION" not in ended
    assert _times(ended) == ("2026-12-14T09:00:00+01:00", "2026-12-14T11:00:00+01:00")


@pytest.mark.parametrize(
    "payload",
    [
        {"end": "2026-12-14T08:00:00+01:00"},
        {"start": "2026-12-16T15:00:00+01:00", "end": "2026-12-16T14:00:00+01:00"},
    ],
)
def test_an_end_before_the_start_is_refused(payload: dict) -> None:
    outcome, saved = _updated(_ics(_START, _END), payload)

    assert not outcome["ok"] and "ends before it starts" in outcome["result"]
    assert saved is None


@pytest.mark.parametrize("field", ["start", "end"])
def test_a_date_without_a_time_is_refused_for_an_event_with_a_time(field: str) -> None:
    outcome, saved = _updated(_ics(_START, _END), {field: "2026-12-16"})

    assert not outcome["ok"] and "needs a time" in outcome["result"]
    assert saved is None


@pytest.mark.parametrize(
    "repeat",
    ["RRULE:FREQ=WEEKLY", "RDATE;TZID=Europe/Berlin:20261221T090000"],
)
@pytest.mark.parametrize("change", [{"summary": "Diving"}, {"cancelled": True}])
def test_a_repeating_event_is_not_changed_without_the_go_ahead(repeat: str, change: dict) -> None:
    ics = _ics(_START, _END, repeat)

    refused, untouched = _updated(ics, change)
    outcome, saved = _updated(ics, {**change, "whole_series": True})

    assert not refused["ok"] and refused["repeats"] is True
    assert "every occurrence" in refused["result"] and untouched is None
    assert outcome["ok"] and saved is not None


def test_a_series_with_changed_occurrences_is_left_to_the_calendar_app() -> None:
    single = "END:VEVENT\r\nBEGIN:VEVENT\r\nUID:u\r\nRECURRENCE-ID;TZID=Europe/Berlin:20260910T160000"
    ics = _ics(*_SERIES[:3], single, "DTSTART;TZID=Europe/Berlin:20260910T180000")

    outcome, saved = _updated(ics, {"summary": "Diving", "whole_series": True})

    assert not outcome["ok"] and "Calendar app" in outcome["result"] and "repeats" not in outcome
    assert saved is None


def test_a_series_cannot_be_moved_to_another_date() -> None:
    """The date asked for is nearly always one occurrence, and the ones before it would vanish."""
    payload = {"start": "2026-12-17T17:00:00+01:00"}

    for go_ahead in ({}, {"whole_series": True}):
        outcome, saved = _updated(_ics(*_SERIES), {**payload, **go_ahead})
        assert not outcome["ok"] and "2026-09-03" in outcome["result"]
        assert "repeats" not in outcome and saved is None


def test_a_new_time_for_a_series_keeps_every_occurrence_and_every_exception() -> None:
    before = _ics(*_SERIES)
    outcome, saved = _updated(before, {"start": "2026-09-03T17:30:00+02:00", "whole_series": True})

    assert outcome["ok"], outcome
    span = (date(2026, 9, 1), date(2027, 3, 1))
    old, new = _occurrences(before, *span), _occurrences(saved, *span)
    assert [day[:10] for day in new] == [day[:10] for day in old]
    assert {"2026-10-01", "2026-12-24"}.isdisjoint(day[:10] for day in new)
    assert new[0] == "2026-09-03T17:30:00+02:00" and new[-1] == "2027-01-28T17:30:00+01:00"
