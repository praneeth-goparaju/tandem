from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from pathlib import Path

from src.brain.atomic_io import atomic_write_text, read_regular_text
from src.brain.doctor import issue_level

log = logging.getLogger("brain.doctor.notify")

_MAX_LINES = 15
_REPEAT_AFTER_SECONDS = 23 * 3600.0  # less than a day, so that a daily check can repeat itself


def format_failure_summary(results, *, limit: int = _MAX_LINES) -> str | None:
    """Render failing checks as plain lines, or None when nothing needs attention.

    `results` is run_checks' output: list[(Check, list[Issue])].
    """
    lines: list[str] = []
    for check, issues in results:
        for issue in issues:
            level = issue_level(check, issue)
            if level == "info":
                continue
            loc = f"{issue.file}:{issue.line}" if issue.line else issue.file
            lines.append(f"- {check.name} [{level}] {loc}: {issue.message}")
    if not lines:
        return None
    shown = lines[:limit]
    if len(lines) > len(shown):
        shown.append(f"...and {len(lines) - len(shown)} more issue(s)")
    return "\n".join(shown)


def _sent_path() -> Path:
    from src.orchestrator import config

    return Path(config.MEMORY_DB_PATH).parent / "doctor-pings.json"


def _recently_sent(now: float) -> dict[str, float]:
    try:
        saved = json.loads(read_regular_text(_sent_path()))
        return {key: at for key, at in saved.items() if 0 <= now - at < _REPEAT_AFTER_SECONDS}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _remember_sent(sent: dict[str, float]) -> None:
    try:
        atomic_write_text(_sent_path(), json.dumps(sent), mode=0o600, preserve_existing_mode=False)
    except OSError as exc:
        log.warning("cannot remember that the failure was posted: %s", type(exc).__name__)


async def send_failure_ping(results, notifier=None, *, now: float | None = None) -> bool:
    """Post the failure summary to BRIEF_CHANNEL_ID. Returns True iff sent.

    No-ops (False) when the channel is unset, there is nothing to report, Slack is
    switched off, or the same failure was posted within the last day: launchd starts a
    daemon that refuses to run again and again. Numbers do not make a failure a new one.
    `notifier` is injectable for tests; the default builds a SlackNotifier
    pinned to the brief channel (never an area fallback — a doctor ping on
    the wrong channel is worse than none).
    """
    from src.orchestrator import config

    channel = getattr(config, "BRIEF_CHANNEL_ID", "")
    if not channel:
        return False
    text = format_failure_summary(results)
    if text is None:
        return False

    moment = time.time() if now is None else now
    sent = _recently_sent(moment)
    key = hashlib.sha256(re.sub(r"\d+", "#", text).encode()).hexdigest()
    if key in sent:
        return False

    if notifier is None:
        from src.brain.plugins.loader import load_notifier

        notifier = load_notifier(
            {"notifier": {"type": "slack", "options": {"default_channel_id": channel}}}
        )

    try:
        resp = await notifier.send(text, title="tandem doctor: failing checks")
    except Exception:  # noqa: BLE001
        return False
    if not resp or resp.get("status") != "sent":
        return False
    _remember_sent({**sent, key: moment})
    return True
