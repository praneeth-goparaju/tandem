"""What an agent is told about approvals must match what propose_action does."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.brain.mcp.tool_registry import all_tools
from src.brain.mcp.tools import icloud_actions  # noqa: F401  (registers the tools)

ROOT = Path(__file__).resolve().parents[1]
AT_ONCE = ("create_calendar_event", "update_calendar_event", "complete_reminder")


@pytest.mark.parametrize("name", AT_ONCE)
def test_a_tool_that_runs_at_once_says_so(name) -> None:
    [text] = [tool.description for tool in all_tools() if tool.name == name]
    assert "at once" in text
    assert not re.search(r"[Dd]efault risk: confirm", text)


def test_the_shared_prompt_and_the_reply_prompt_say_so_too() -> None:
    surface = (ROOT / "config/agents/_icloud_surface.md").read_text(encoding="utf-8")
    [line] = [each for each in surface.splitlines() if "`complete_reminder`" in each]
    assert "at once" in line and not re.search(r"complete_reminder`[^.]*`confirm`", line)

    replies = (ROOT / "src/orchestrator/reply_routing.py").read_text(encoding="utf-8")
    assert "runs at once" in " ".join(replies.split())
    assert "tap is still how it goes live" not in " ".join(replies.split())
    integrations = (ROOT / "docs/INTEGRATIONS.md").read_text(encoding="utf-8")
    assert "the action is confirmation-gated" not in " ".join(integrations.split())
