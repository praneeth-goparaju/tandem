"""Changing the start or end of a calendar event that is already stored.

The new time is written in the zone the event already has, because a client that
reads ``DTSTART;TZID=Europe/Berlin:20261217T160000Z`` may believe either the zone
or the ``Z``. The length stays the same unless a new end is given, and a series
keeps its occurrences and its exceptions.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo
from datetime import date as _date
from typing import Any

from vobject.icalendar import utc as _VOBJECT_UTC

from src.brain.actions.alarms import configured_timezone

_ZONE_PARAMS = ("TZID", "X-VOBJ-ORIGINAL-TZID")
_UNTIL = re.compile(r"UNTIL=(\d{8}T\d{6})(Z?)", re.IGNORECASE)
_STAMP = "%Y%m%dT%H%M%S"

Parse = Callable[[str, Any], Any]


def vevent_repeats(vev: Any) -> bool:
    return any(vev.contents.get(name) for name in ("rrule", "rdate", "recurrence-id"))


def _zone(value: Any) -> tzinfo:
    return value.tzinfo or configured_timezone()


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=configured_timezone())


def _local(moment: datetime, zone: tzinfo) -> datetime:
    """The clock time of ``moment`` in ``zone``, without a zone."""
    return _aware(moment).astimezone(zone).replace(tzinfo=None)


def _write(prop: Any, value: Any) -> None:
    """Write ``value`` in the zone of ``prop``, or in UTC when its zone cannot be read."""
    if isinstance(value, datetime):
        zone = prop.value.tzinfo
        if zone is None:
            for name in _ZONE_PARAMS:
                prop.params.pop(name, None)
            value = value.astimezone(UTC).replace(tzinfo=_VOBJECT_UTC)
        else:
            value = value.astimezone(zone)
    prop.value = value


def _read(field: str, text: str, existing: Any, parse: Parse) -> Any:
    if isinstance(existing, datetime):
        try:
            _date.fromisoformat(text)
        except ValueError:
            pass
        else:
            raise ValueError(f"{field} needs a time, because this event has one")
    return parse(text, existing)


def _length(start: Any, end: Any) -> timedelta:
    if isinstance(start, datetime) and isinstance(end, datetime):
        return _aware(end).astimezone(UTC) - _aware(start).astimezone(UTC)
    return end - start


def _moved(moment: Any, zone: tzinfo, by: timedelta) -> Any:
    if isinstance(moment, tuple):
        raise ValueError("this series has extra dates of a kind that only the Calendar app can move")
    if not isinstance(moment, datetime):
        return moment
    shifted = (_local(moment, zone) + by).replace(tzinfo=zone)
    return shifted.astimezone(moment.tzinfo) if moment.tzinfo else shifted.replace(tzinfo=None)


def _move_series_dates(vev: Any, zone: tzinfo, by: timedelta) -> None:
    """Move the skipped dates, the extra dates and the last date of a series with its time.

    They name occurrences by their exact time, so a skipped date that stays behind
    would come back and the last occurrence could be lost.
    """
    for name in ("exdate", "rdate"):
        for prop in vev.contents.get(name, []):
            prop.value = [_moved(moment, zone, by) for moment in prop.value]

    def until(found: re.Match[str]) -> str:
        moment = datetime.strptime(found.group(1), _STAMP)
        if found.group(2):
            moment = _moved(moment.replace(tzinfo=UTC), zone, by)
        else:
            moment += by
        return f"UNTIL={moment.strftime(_STAMP)}{found.group(2)}"

    for rule in vev.contents.get("rrule", []):
        rule.value = _UNTIL.sub(until, rule.value)


def _set_start(vev: Any, new: Any) -> None:
    old = vev.dtstart.value
    timed = isinstance(old, datetime)
    zone = _zone(old) if timed else None
    before = _local(old, zone) if zone is not None else old
    after = _local(new, zone) if zone is not None else new
    if vevent_repeats(vev):
        first = before.date() if timed else before
        if (after.date() if timed else after) != first:
            raise ValueError(
                f"this event repeats and its first date is {first.isoformat()}. A start on another "
                "date would remove or move its other dates. To change the time of every occurrence, "
                "give the first date with the new time. One occurrence alone can only be changed in "
                "the Calendar app"
            )
        if zone is not None and after != before:
            _move_series_dates(vev, zone, after - before)
    _write(vev.dtstart, new)


def _set_end(vev: Any, new: Any) -> None:
    if not hasattr(vev, "dtend"):
        vev.contents.pop("duration", None)
        vev.add("dtend").value = vev.dtstart.value
    _write(vev.dtend, new)


def change_times(vev: Any, start: str | None, end: str | None, parse: Parse) -> None:
    """Give ``vev`` a new start, a new end or both; ``parse`` reads the text of a time.

    Raises ``ValueError`` when the event would end before it starts, or when a
    series would move to another date.
    """
    old_start = vev.dtstart.value
    old_end = vev.dtend.value if hasattr(vev, "dtend") else None
    if start is not None:
        new_start = _read("start", start, old_start, parse)
        _set_start(vev, new_start)
        if end is None and old_end is not None:
            _set_end(vev, new_start + _length(old_start, old_end))
    if end is not None:
        _set_end(vev, _read("end", end, old_start if old_end is None else old_end, parse))
    if hasattr(vev, "dtend") and _length(vev.dtstart.value, vev.dtend.value) < timedelta():
        raise ValueError("the event ends before it starts")
