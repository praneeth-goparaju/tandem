"""CI must report a broken test even when a dependency has a known weakness.

The dependency audit fails on days when nobody changed the code. As an early step it hid
lint, types and tests behind it.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
_IGNORED = re.compile(r"--ignore-vuln[ =](\S+)")


def _steps() -> list[dict]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    return workflow["jobs"]["lint-and-test"]["steps"]


def test_the_dependency_audit_runs_last_and_also_after_a_failure() -> None:
    [*_, last] = _steps()

    assert "pip-audit" in last["run"]
    assert last["if"] == "${{ !cancelled() }}"
    assert sum("pip-audit" in step.get("run", "") for step in _steps()) == 1


def test_ci_and_make_audit_accept_the_same_known_weaknesses() -> None:
    in_ci = set(_IGNORED.findall(_steps()[-1]["run"]))
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    commands = [line for line in makefile.splitlines() if "-m pip_audit" in line]

    assert commands
    for command in commands:
        assert set(_IGNORED.findall(command)) == in_ci, command
