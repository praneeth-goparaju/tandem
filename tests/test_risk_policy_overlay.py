"""The owner's own risk_policy.yaml counts wherever USER_DIR is, and doctor reads it too."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.brain.doctor import checks
from src.brain.mcp.tools import actions


@pytest.fixture
def policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("USER_DIR", str(tmp_path))
    actions._risk_policy.cache_clear()

    def write(text: str) -> Path:
        path = tmp_path / "risk_policy.yaml"
        path.write_text(text, encoding="utf-8")
        actions._risk_policy.cache_clear()
        return path

    yield write
    actions._risk_policy.cache_clear()


def _issues() -> list[str]:
    root = Path(actions.__file__).resolve().parents[4]
    return [issue.message for issue in checks.check_risk_policy(None, root)]


def test_a_policy_in_a_folder_outside_the_repository_is_used(policy) -> None:
    policy("defaults:\n  push_notification: confirm\n")
    assert actions._risk_policy()["push_notification"] == "confirm"
    assert _issues() == []


@pytest.mark.parametrize(
    "text, named",
    [
        ("defaults:\n  push_notifications: confirm\n", "push_notifications"),
        ("defaults:\n  push_notification: ask\n", "ask"),
        ("defaults: [\n", "risk_policy.yaml"),
        ("push_notification: confirm\n", "defaults"),
        ("defaults:\n  - push_notification\n", "defaults"),
    ],
)
def test_doctor_reports_a_policy_that_does_nothing(policy, text, named) -> None:
    policy(text)
    assert actions._risk_policy()["push_notification"] == "auto"
    [message] = _issues()
    assert named in message


def test_the_policy_that_is_shipped_is_valid(policy) -> None:
    assert _issues() == []
