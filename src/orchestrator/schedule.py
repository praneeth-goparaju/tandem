from __future__ import annotations

import re
from datetime import tzinfo

from apscheduler.triggers.cron import CronTrigger

_WEEKDAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_NUMBERS = re.compile(r"(\*|\d+)(?:-(\d+))?(?:/(\d+))?")


def _named_weekdays(field: str) -> str:
    """Write the weekday numbers of a cron line (0 and 7 are Sunday) as names.

    APScheduler counts from Monday, so it would run a mode for day 1 on Tuesday.
    """
    parts: list[str] = []
    for part in field.split(","):
        if part == "*" or re.fullmatch(r"[a-z]{3}(-[a-z]{3})?", part, re.IGNORECASE):
            parts.append(part)
            continue
        match = _NUMBERS.fullmatch(part)
        if match is None:
            raise ValueError(f"weekday {part!r} is not understood; use names such as mon-fri")
        first, last, step = match.groups()
        start = 0 if first == "*" else int(first)
        end = int(last) if last else 6 if first == "*" or step else start
        if not start <= end <= 7 or step == "0" or (first == "*" and last):
            raise ValueError(f"weekday {part!r} is not between 0 and 7")
        parts += [_WEEKDAYS[day % 7] for day in range(start, end + 1, int(step or 1))]
    return ",".join(dict.fromkeys(parts))


def cron_trigger(expression: str, timezone: tzinfo | str) -> CronTrigger:
    """The trigger for a cron line of five fields; raises `ValueError` for a line it cannot read."""
    fields = expression.split()
    if len(fields) == 5:
        fields[4] = _named_weekdays(fields[4])
    return CronTrigger.from_crontab(" ".join(fields), timezone=timezone)
