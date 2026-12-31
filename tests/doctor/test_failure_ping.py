"""A daemon that restarts every few seconds must not post the same failure each time."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from src.brain.doctor import Check, Issue
from src.brain.doctor.notify import send_failure_ping


class _Notifier:
    def __init__(self, status: str = "sent") -> None:
        self.status = status
        self.sent: list[str] = []

    async def send(self, text: str, **_options) -> dict:
        self.sent.append(text)
        return {"status": self.status}


def _results(message: str) -> list:
    check = Check(name="check_example", severity="error", fn=lambda cfg, root: [])
    return [(check, [Issue(file="user/x.yaml", message=message)])]


def _ping(notifier, message: str, now: float) -> bool:
    return asyncio.run(send_failure_ping(_results(message), notifier=notifier, now=now))


@pytest.fixture(autouse=True)
def _channel(isolated_db, monkeypatch):
    monkeypatch.setattr("src.orchestrator.config.BRIEF_CHANNEL_ID", "C0123456789")


def test_the_same_failure_is_posted_once_a_day() -> None:
    notifier = _Notifier()
    # The hours in the text change from one start to the next; it is still the same failure.
    assert _ping(notifier, "backup is 37.1 hours old", 0) is True
    assert _ping(notifier, "backup is 37.2 hours old", 10) is False
    assert _ping(notifier, "another problem", 20) is True
    assert _ping(notifier, "backup is 38.0 hours old", 30) is False
    assert _ping(notifier, "backup is 61.1 hours old", 86_401) is True
    assert len(notifier.sent) == 3


def test_a_failure_that_could_not_be_posted_is_tried_again() -> None:
    assert _ping(_Notifier(status="error"), "bad file", 0) is False
    working = _Notifier()
    assert _ping(working, "bad file", 10) is True


def test_nothing_is_posted_while_slack_is_switched_off(monkeypatch) -> None:
    monkeypatch.setenv("BRAIN_SLACK_OFF", "1")

    async def fail(self, *args, **kwargs):
        raise AssertionError("Slack was called")

    monkeypatch.setattr("src.brain.plugins.notifiers.slack.SlackNotifier.send", fail)
    assert asyncio.run(send_failure_ping(_results("bad file"))) is False


def test_the_daemon_waits_before_it_starts_again_after_an_error() -> None:
    import plistlib

    template = Path(__file__).resolve().parents[2] / "ops/com.example.tandem.daemon.plist.example"
    job = plistlib.loads(template.read_bytes())
    assert job["KeepAlive"] is True and job["ThrottleInterval"] >= 300
