"""The checks between a commit and the public repository: secrets in the history, and private author addresses."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools" / "check_author.py"
PUBLIC = "someone@users.noreply.github.com"


def _git(folder: Path, *args: str, **env: str) -> str:
    base = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    base |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, **env}
    return subprocess.run(["git", *args], cwd=folder, env=base, check=True, capture_output=True, text=True).stdout.strip()


def _commit(folder: Path, *, author: str = PUBLIC, committer: str = PUBLIC) -> str:
    _git(
        folder, "commit", "-q", "--allow-empty", "-m", "change",
        GIT_AUTHOR_NAME="A", GIT_AUTHOR_EMAIL=author, GIT_COMMITTER_NAME="C", GIT_COMMITTER_EMAIL=committer,
    )
    return _git(folder, "rev-parse", "HEAD")


def _check(folder: Path, first: str, last: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PRE_COMMIT_FROM_REF": first, "PRE_COMMIT_TO_REF": last}
    return subprocess.run([sys.executable, str(TOOL)], cwd=folder, env=env, capture_output=True, text=True)


@pytest.fixture
def clone(tmp_path):
    _git(tmp_path, "init", "-q")
    return tmp_path


@pytest.mark.parametrize("who", ["author", "committer"])
def test_a_push_with_a_private_address_is_refused_without_repeating_it(clone, who):
    published = _commit(clone, author="old@private.example")
    _commit(clone)
    last = _commit(clone, **{who: "hidden.name@private.example"})
    result = _check(clone, published, last)
    assert result.returncode == 1
    assert last[:7] in result.stdout and who in result.stdout and published[:7] not in result.stdout
    assert "noreply.github.com" in result.stdout
    assert "hidden.name" not in result.stdout + result.stderr


def test_a_push_with_only_no_reply_addresses_passes(clone):
    published = _commit(clone, author="old@private.example")
    last = _commit(clone, committer="noreply@github.com")
    assert _check(clone, published, last).returncode == 0


def test_an_address_that_only_looks_like_the_no_reply_one_is_refused(clone):
    published = _commit(clone)
    last = _commit(clone, author="me@noreply.github.com.example.org")
    assert _check(clone, published, last).returncode == 1


def test_an_address_chosen_on_purpose_is_accepted(clone):
    published = _commit(clone)
    last = _commit(clone, author="me@my-project.example")
    _git(clone, "config", "--add", "publicauthor.email", "me@my-project.example")
    assert _check(clone, published, last).returncode == 0


def test_a_range_git_does_not_know_is_an_error_and_not_a_pass(clone):
    last = _commit(clone)
    assert _check(clone, "0123456789" * 4, last).returncode == 2


def _hooks() -> dict[str, dict]:
    config = yaml.safe_load((REPO / ".pre-commit-config.yaml").read_text())
    return {hook.get("alias", hook["id"]): hook for repo in config["repos"] for hook in repo["hooks"]}


def test_the_author_check_runs_before_every_push():
    config = yaml.safe_load((REPO / ".pre-commit-config.yaml").read_text())
    assert set(config["default_install_hook_types"]) == {"pre-commit", "pre-push"}
    hook = _hooks()["check-author"]
    assert hook["stages"] == ["pre-push"] and hook["always_run"] is True and "check_author.py" in hook["entry"]


def test_ci_scans_every_commit_for_secrets_and_proves_that_the_scan_finds_one():
    history = _hooks()["gitleaks-history"]
    assert history["entry"].startswith("gitleaks detect") and "--staged" not in history["entry"]

    job = yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())["jobs"]["lint-and-test"]
    checkout = next(step for step in job["steps"] if "actions/checkout@" in step.get("uses", ""))
    assert checkout["with"]["fetch-depth"] == 0
    scripts = "\n".join(step.get("run", "") for step in job["steps"])
    assert "pre-commit run gitleaks-history --hook-stage manual --all-files" in scripts
    assert "bash tools/check_secret_scan.sh" in scripts
    assert "pre-commit run gitleaks --all-files" not in scripts
