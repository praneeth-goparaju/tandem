"""scripts/vault_snapshot.sh must not record a vault it could not read as a deletion."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "vault_snapshot.sh"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    folder = tmp_path / "vault"
    (folder / "People").mkdir(parents=True)
    (folder / "People" / "one.md").write_text("one\n", encoding="utf-8")
    for number in range(30):
        (folder / f"n{number}.md").write_text(f"note number {number}\n", encoding="utf-8")
    return folder


def _run(vault: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), str(vault), str(vault.parent / "history.git"), *extra],
        capture_output=True, text=True, check=False,
    )


def _commits(vault: Path) -> int:
    out = subprocess.run(
        ["git", "--git-dir", str(vault.parent / "history.git"), "rev-list", "--count", "HEAD"],
        capture_output=True, text=True, check=True,
    )
    return int(out.stdout)


def test_a_folder_that_cannot_be_read_stops_the_snapshot(vault: Path) -> None:
    assert _run(vault).returncode == 0
    (vault / "n1.md").write_text("changed\n", encoding="utf-8")
    (vault / "People").chmod(0)
    try:
        failed = _run(vault)
    finally:
        (vault / "People").chmod(0o700)
    assert failed.returncode != 0 and "People" in failed.stderr
    assert _commits(vault) == 1


def test_an_empty_vault_stops_the_snapshot(vault: Path) -> None:
    assert _run(vault).returncode == 0
    for note in vault.rglob("*.md"):
        note.unlink()
    failed = _run(vault)
    assert failed.returncode != 0 and "no notes" in failed.stderr
    assert _commits(vault) == 1


def test_losing_most_notes_needs_the_owners_word(vault: Path) -> None:
    assert _run(vault).returncode == 0
    for number in range(20):
        (vault / f"n{number}.md").unlink()
    failed = _run(vault)
    assert failed.returncode != 0 and "--allow-mass-deletion" in failed.stderr
    assert _commits(vault) == 1
    assert _run(vault, "--allow-mass-deletion").returncode == 0
    assert _commits(vault) == 2
