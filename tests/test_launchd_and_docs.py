"""launchd templates and documents may only name programs and files that exist.

A template that starts a deleted module, or a restore guide that names one, is found out
only when somebody needs it.
"""

from __future__ import annotations

import importlib.util
import plistlib
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = sorted([*(ROOT / "deploy/launchd").glob("*.example"), *(ROOT / "ops").glob("*.example")])
DOCUMENTS = sorted([*(ROOT / "docs").glob("*.md"), ROOT / "README.md", ROOT / ".env.example"])
_PATH = re.compile(r"(?<![\w/~.-])((?:ops|deploy|scripts|tools|examples|src)/[\w./-]*\w)")
# The owner's own word list. Git ignores it on purpose.
_PRIVATE = {"tools/pii_blocklist.txt"}
_MODULE = re.compile(r"python -m (src[\w.]+)")


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda path: path.name)
def test_a_template_starts_something_that_exists(template: Path) -> None:
    job = plistlib.loads(template.read_bytes())
    arguments = job["ProgramArguments"]
    if "-m" in arguments:
        module = arguments[arguments.index("-m") + 1]
        assert importlib.util.find_spec(module) is not None, module
    for argument in arguments:
        if argument.startswith("__REPO_ROOT__/") and "/.venv/" not in argument:
            assert (ROOT / argument.removeprefix("__REPO_ROOT__/")).exists(), argument


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda path: path.name)
def test_a_document_names_only_files_and_modules_that_exist(document: Path) -> None:
    text = document.read_text(encoding="utf-8")
    missing = {path for path in _PATH.findall(text) if not (ROOT / path).exists()} - _PRIVATE
    missing |= {name for name in _MODULE.findall(text) if importlib.util.find_spec(name) is None}
    assert sorted(missing) == []
