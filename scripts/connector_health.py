"""Check that the vault connector answers, and raise a reminder when it does not.

Run from launchd every 5 minutes:

    .venv/bin/python scripts/connector_health.py

It asks ``<public_url>/health``. After two failed checks in a row it creates one
reminder through the notify helper; a good check clears the count.

Settings that cannot be read count as a failed check, because the connector reads
the same file when it starts. The alert then goes to the list of the last good run.

The same job watches the backups: when the last success of one is too old, one
reminder says so and why.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import httpx  # noqa: E402
import yaml  # noqa: E402

from src.brain.atomic_io import atomic_write_text, read_regular_text  # noqa: E402
from src.brain.connector.config import (  # noqa: E402
    DEFAULT_DATA_DIR,
    AlertLists,
    ConnectorConfig,
    load_config,
    system_timezone,
)
from src.brain.connector.notify import notify  # noqa: E402

ALERT_TITLE = "Vault connector is down"
BACKUP_ALERT_TITLE = "A backup is not working"
STATE_FILE = "health.json"
SETTINGS_STATE_FILE = "health-settings.json"
ALERT_TARGET_FILE = "health-alert-target.json"
BACKUP_STATE_FILE = "health-backup.json"
FAILURES_BEFORE_ALERT = 2
REQUEST_TIMEOUT_SECONDS = 10.0
_STATE_MODE = 0o600
_REASON_BODY_CHARS = 80

Fetch = Callable[[str], tuple[int, str]]
NotifyFn = Callable[..., dict[str, Any]]


def fetch_health(url: str) -> tuple[int, str]:
    """GET ``url`` and return the status code and body. Redirects are not followed."""
    response = httpx.get(
        url, timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False, trust_env=False
    )
    return response.status_code, response.text


def _read_state(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(read_regular_text(path))
    except (OSError, ValueError):
        return {"failures": 0, "alerted": False}
    failures = raw.get("failures") if isinstance(raw, dict) else None
    alerted = raw.get("alerted") if isinstance(raw, dict) else None
    return {
        "failures": failures if isinstance(failures, int) and failures >= 0 else 0,
        "alerted": alerted is True,
    }


def _write_state(path: Path, state: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(state), mode=_STATE_MODE)


def _failure_reason(fetch: Fetch, url: str) -> str | None:
    """None when the connector is healthy, else a short plain reason."""
    try:
        status, body = fetch(url)
    except Exception as exc:  # noqa: BLE001
        return f"No answer from {url}: {str(exc) or type(exc).__name__}"
    if status == 200 and body.strip() == "ok":
        return None
    return f"{url} answered {status}: {body.strip()[:_REASON_BODY_CHARS]}"


def _count(
    path: Path, reason: str | None, alert: Callable[[str], dict[str, Any]], limit: int
) -> dict[str, Any]:
    """Count one good or bad check in ``path``, and alert once at ``limit`` bad ones in a row."""
    state = _read_state(path)
    if reason is None:
        state = {"failures": 0, "alerted": False}
    else:
        state["failures"] += 1
        if state["failures"] >= limit and not state["alerted"]:
            state["alerted"] = bool(alert(reason).get("ok"))
    _write_state(path, state)
    return state


def run_check(
    config: ConnectorConfig, fetch: Fetch, notify_fn: NotifyFn, now: datetime
) -> dict[str, Any]:
    """One health check. Returns the new state, ``{"failures": int, "alerted": bool}``."""
    reason = _failure_reason(fetch, f"{config.public_url.rstrip('/')}/health")
    return _count(
        config.data_dir / STATE_FILE,
        reason,
        lambda why: _alert(config, notify_fn, ALERT_TITLE, why, now),
        FAILURES_BEFORE_ALERT,
    )


def _alert(
    config: ConnectorConfig, notify_fn: NotifyFn, title: str, notes: str, now: datetime
) -> dict[str, Any]:
    return notify_fn(
        title,
        config.alert_lists.household,
        notes=notes,
        now=now,
        enabled=config.integrations.reminders,
        timezone=config.timezone,
    )


def backup_problem() -> str | None:
    """Why a backup needs the owner, or None. Off without BRAIN_BACKUP_EXPECTED."""
    from src.brain.doctor.checks import check_backup_freshness
    from src.orchestrator import config, local_backup

    issues = check_backup_freshness(None, REPO_ROOT)
    if not issues:
        return None
    reason = local_backup.last_error(Path(config.MEMORY_DB_PATH))
    said = "; ".join(issue.message for issue in issues)
    return said + (f". Last error of the local backup: {reason}" if reason else "")


def _keep_alert_target(config: ConnectorConfig, folder: Path) -> None:
    """Remember where alerts go, for a run that cannot read the settings."""
    target = {
        "list": config.alert_lists.household,
        "timezone": config.timezone,
        "reminders": config.integrations.reminders,
    }
    path = folder / ALERT_TARGET_FILE
    if _json(path) != target:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_state(path, target)


def _json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(read_regular_text(path))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _settings_check(folder: Path, reason: str | None) -> None:
    path = folder / SETTINGS_STATE_FILE
    if reason is None:
        path.unlink(missing_ok=True)
        return
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = _json(folder / ALERT_TARGET_FILE)
    _count(
        path,
        reason,
        lambda why: notify(
            ALERT_TITLE,
            str(target.get("list") or AlertLists().household),
            notes=why,
            now=datetime.now(UTC),
            enabled=target.get("reminders") is not False,
            timezone=str(target.get("timezone") or system_timezone()),
        ),
        FAILURES_BEFORE_ALERT,
    )


def main() -> int:
    folder = Path(DEFAULT_DATA_DIR).expanduser()  # the settings may not say another one
    try:
        config = load_config()
    except (OSError, ValueError, yaml.YAMLError) as exc:
        reason = f"Cannot read the connector settings: {exc}"
        print(reason, file=sys.stderr)
        _settings_check(folder, reason)
        return 2
    _settings_check(folder, None)
    _keep_alert_target(config, folder)
    now = datetime.now(UTC)
    run_check(config, fetch_health, notify, now)
    _count(
        config.data_dir / BACKUP_STATE_FILE,
        backup_problem(),
        lambda why: _alert(config, notify, BACKUP_ALERT_TITLE, why, now),
        1,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
