from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from src.brain.occasions import store
from src.orchestrator import config

_log = logging.getLogger(__name__)


class CalendarUnavailable(RuntimeError):
    """The calendar could not be read, so "no meetings" would be a guess."""


def _fetch_events(d_from: date, d_to: date) -> tuple[list[dict], list[str]]:
    """The events, and a sentence for each part of the calendar that could not be read."""
    from src.brain.mcp.tools._icloud import ICloudNotConfigured, caldav_client
    from src.brain.mcp.tools.icloud_read import _event_summary_times

    try:
        cals = caldav_client().principal().calendars()
    except ICloudNotConfigured:
        return [], []
    except Exception as e:  # noqa: BLE001
        _log.warning("calendar fetch failed: %s: %s", type(e).__name__, e)
        raise CalendarUnavailable(f"the calendar could not be read: {type(e).__name__}") from e

    zone = ZoneInfo(config.TIMEZONE)
    start = datetime.combine(d_from, time.min, tzinfo=zone).astimezone(UTC)
    end = datetime.combine(d_to, time.min, tzinfo=zone).astimezone(UTC)
    out: list[dict] = []
    missing: list[str] = []
    for cal in cals:
        try:
            evs = cal.search(start=start, end=end, event=True, expand=True)
        except Exception as e:  # noqa: BLE001
            _log.warning("calendar search failed: %s: %s", type(e).__name__, e)
            missing.append("a calendar could not be read, so its meetings are missing here")
            continue
        for ev in evs:
            try:
                summary, start_value, end_value = _event_summary_times(ev)
            except Exception as e:  # noqa: BLE001
                _log.warning("skipping unreadable event: %s: %s", type(e).__name__, e)
                missing.append("an event could not be read and is missing here")
                continue
            out.append({"summary": summary, "start": start_value, "end": end_value})
    return out, missing


def _first_name(name: str | None) -> str:
    parts = (name or "").split()
    return parts[0] if parts else ""


def match_people_in_events(events: list[dict], people) -> list[dict]:
    patterns = []
    for p in people:
        names: set[str] = set()
        if p.name:
            names.add(p.name.lower())
        fn = _first_name(p.name).lower()
        if len(fn) >= 3:
            names.add(fn)
        if names:
            patterns.append((p, names))

    out: list[dict] = []
    for ev in events:
        title = (ev.get("summary") or "").lower()
        matched = [
            {"person_id": p.id, "name": p.name}
            for p, names in patterns
            if any(re.search(rf"\b{re.escape(n)}\b", title) for n in names)
        ]
        if matched:
            out.append({**ev, "matched": matched})
    return out


def meetings(scope: str = "today") -> tuple[list[dict], list[str]]:
    today = store.local_date()
    d = {"tomorrow": today + timedelta(days=1), "yesterday": today - timedelta(days=1)}.get(scope, today)
    events, missing = _fetch_events(d, d + timedelta(days=1))
    return match_people_in_events(events, store.load_people().people), missing
