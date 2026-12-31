"""The examples in the documents have to work with the shipped configuration."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]


def test_the_all_morning_example_does_not_run_the_night_agents_again():
    """User modes replace shipped ones by name, so the shipped night mode still runs."""
    text = (REPO / "docs" / "AGENT_AUTHORING.md").read_text()
    blocks = [yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", text, re.S) if "all_morning:" in block]
    night = yaml.safe_load((REPO / "config" / "modes.yaml").read_text())["modes"]["night"]["sequential"]
    assert blocks and night
    for block in blocks:
        mode = block["modes"]["all_morning"]
        agents = [*mode.get("pre", []), *mode.get("parallel", []), *mode.get("sequential", [])]
        assert not set(agents) & set(night)
