"""Nightly local backup, run by launchd: the vault's history and a copy of the database.

The vault is committed into a separate Git directory (`BRAIN_VAULT_HISTORY`,
default `~/brain-vault.git`) whose work tree is the vault, so the vault itself
holds no `.git`. The database is copied with SQLite's online backup API into
`<database folder>/backups/`, keeping the newest `KEEP_DATABASE_COPIES`. Both
stay on this Mac. After both succeed, `local-backup.stamp` is advanced, which
`check_backup_freshness` reads. The off-machine backup has a stamp of its own. A failure leaves the stamp as it was
and is written to `backup-last-error.txt` beside it; the connector's health job
alerts the owner once the stamp is too old.

A backup that would record a loss as a change fails instead: a folder that could
not be read, a vault without notes, most of the files gone, or a damaged
database, which would push out the good copies one by one.
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from src.brain.atomic_io import atomic_write_text, read_regular_text

log = logging.getLogger("brain.local_backup")

KEEP_DATABASE_COPIES = 7
_GIT_TIMEOUT_SECONDS = 600
_UNREADABLE = ("could not open directory", "Permission denied", "Operation not permitted")
_FEW_FILES = 10  # losing this many is never refused
_MAX_REASON = 500


class BackupError(RuntimeError):
    """A backup step failed; the success stamp was not advanced."""


def vault_history_dir() -> Path:
    return Path(os.getenv("BRAIN_VAULT_HISTORY", "~/brain-vault.git")).expanduser()


def stamp_path(database: Path) -> Path:
    return database.parent / "local-backup.stamp"


def error_path(database: Path) -> Path:
    return stamp_path(database).with_name("backup-last-error.txt")


def last_error(database: Path) -> str | None:
    """Why the last run failed, or None when it worked."""
    try:
        return read_regular_text(error_path(database)).strip() or None
    except OSError:
        return None


def _git(history: Path, vault: Path, *args: str) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git", path=os.environ.get("PATH", "/usr/bin:/bin"))
    if git is None:
        raise BackupError("git was not found on PATH")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", ""),
        "GIT_DIR": str(history),
        "GIT_WORK_TREE": str(vault),
        "LC_ALL": "C",  # its messages are read below
    }
    try:
        return subprocess.run(  # noqa: S603
            [git, *args], cwd=vault, env=env, capture_output=True, text=True,
            timeout=_GIT_TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        (history / "index.lock").unlink(missing_ok=True)  # left by the git that was just stopped
        raise BackupError(f"git took longer than {_GIT_TIMEOUT_SECONDS} seconds and was stopped") from exc


def _has_notes(vault: Path) -> bool:
    for _here, dirs, files in os.walk(vault):
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        if any(name.endswith(".md") for name in files):
            return True
    return False


def _refuse_nested_repositories(history: Path, vault: Path) -> None:
    """Fail for a folder with a .git of its own: git keeps a reference to it, not its files."""
    listed = _git(history, vault, "ls-files", "-s", "-z")
    if listed.returncode != 0:
        raise BackupError(f"git ls-files failed: {listed.stderr.strip()[:_MAX_REASON]}")
    nested = [entry.split("\t", 1)[1] for entry in listed.stdout.split("\0") if entry.startswith("160000 ")]
    if nested:
        raise BackupError(
            "these folders are Git repositories of their own, so their files would not be saved: "
            f"{', '.join(nested)[:_MAX_REASON]}. Move them out of the vault, or remove their .git folder"
        )


def _refuse_mass_deletion(history: Path, vault: Path) -> None:
    """Fail when more than half of the files of the last snapshot are gone, not moved."""
    before = _git(history, vault, "ls-tree", "-r", "--name-only", "-z", "HEAD")
    if before.returncode != 0:
        return  # the first snapshot
    gone = _git(
        history, vault, "diff", "--cached", "-M", "-l0", "--diff-filter=D", "--name-only", "-z"
    )
    if gone.returncode != 0:
        raise BackupError(f"git diff failed: {gone.stderr.strip()[:_MAX_REASON]}")
    total, lost = before.stdout.count("\0"), gone.stdout.count("\0")
    if lost > _FEW_FILES and lost * 2 > total:
        raise BackupError(
            f"{lost} of {total} files are gone from the vault, so nothing was committed. If that "
            "is right, run python -m src.orchestrator.local_backup --allow-mass-deletion once"
        )


def snapshot_vault(
    vault: Path, history: Path, *, today: str, allow_mass_deletion: bool = False
) -> str:
    """Commit every change in the vault; say whether anything was new."""
    if not history.is_dir():
        raise BackupError(f"vault history {history} is missing; create it with git init --bare")
    if not _has_notes(vault):
        raise BackupError(f"no notes were found in {vault}, so nothing was committed")
    added = _git(history, vault, "add", "-A")
    if added.returncode != 0:
        raise BackupError(f"git add failed: {(added.stderr or added.stdout).strip()[:_MAX_REASON]}")
    unread = [line for line in added.stderr.splitlines() if any(word in line for word in _UNREADABLE)]
    if unread:  # git only warns, and would commit the notes in there as deleted
        raise BackupError(f"part of the vault could not be read: {'; '.join(unread)[:_MAX_REASON]}")
    _refuse_nested_repositories(history, vault)
    if not allow_mass_deletion:
        _refuse_mass_deletion(history, vault)
    staged = _git(history, vault, "diff", "--cached", "--quiet")
    if staged.returncode == 0:
        return "vault unchanged"
    if staged.returncode != 1:
        raise BackupError(f"git diff failed: {staged.stderr.strip()[:500]}")
    committed = _git(
        history, vault, "-c", "user.name=tandem", "-c", "user.email=tandem@localhost",
        "commit", "-q", "-m", f"auto: nightly backup {today}",
    )
    if committed.returncode != 0:
        raise BackupError(f"git commit failed: {(committed.stderr or committed.stdout).strip()[:500]}")
    return "vault committed"


def copy_database(database: Path, *, today: str) -> Path:
    """Copy the live database with SQLite's backup API; keep the newest few copies."""
    folder = database.parent / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    target = folder / f"{database.stem}-{today}.db"
    partial = target.with_suffix(".db.partial")
    partial.unlink(missing_ok=True)
    source = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        copy = sqlite3.connect(partial)
        try:
            source.backup(copy)
            check = str(copy.execute("PRAGMA quick_check(1)").fetchone()[0])
        except sqlite3.DatabaseError as exc:
            check = str(exc)
        finally:
            copy.close()
    finally:
        source.close()
    if check != "ok":
        partial.unlink(missing_ok=True)
        raise BackupError(
            f"the database {database.name} is damaged ({check[:_MAX_REASON]}); the older copies in "
            f"{folder} were kept"
        )
    os.chmod(partial, 0o600)
    os.replace(partial, target)
    copies = sorted(folder.glob(f"{database.stem}-*.db"))
    for old in copies[:-KEEP_DATABASE_COPIES]:
        old.unlink()
    return target


def run_backup(
    *,
    vault: Path,
    database: Path,
    history: Path | None = None,
    allow_mass_deletion: bool = False,
) -> str:
    """Back up the database and the vault; advance the success stamp only when both worked.

    The database comes first, because a vault that needs the owner can stay so for days.
    """
    today = datetime.now().strftime("%Y-%m-%d")
    database_problem = None
    try:
        copy = copy_database(database, today=today)
    except (BackupError, OSError, sqlite3.Error) as exc:
        database_problem = f"database copy failed: {exc}"
    vault_result = snapshot_vault(
        vault, history or vault_history_dir(), today=today, allow_mass_deletion=allow_mass_deletion
    )
    if database_problem:
        raise BackupError(database_problem)
    atomic_write_text(
        stamp_path(database), datetime.now(UTC).isoformat(timespec="seconds") + "\n",
        mode=0o600, preserve_existing_mode=False,
    )
    return f"{vault_result}; database copied to {copy.name}"


def run_and_record(*, vault: Path, database: Path, allow_mass_deletion: bool = False) -> str:
    """Run the backup and keep the reason of a failure where the doctor and the health check read it."""
    try:
        result = run_backup(vault=vault, database=database, allow_mass_deletion=allow_mass_deletion)
    except (BackupError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        reason = f"{datetime.now():%Y-%m-%d %H:%M} {exc}"
        atomic_write_text(
            error_path(database), reason + "\n", mode=0o600, preserve_existing_mode=False
        )
        raise BackupError(reason) from exc
    error_path(database).unlink(missing_ok=True)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    from src.orchestrator.config import MEMORY_DB_PATH, VAULT_PATH

    parser = argparse.ArgumentParser(description="Back up the vault's history and the database.")
    parser.add_argument(
        "--allow-mass-deletion",
        action="store_true",
        help="commit although more than half of the vault's files are gone",
    )
    allow = parser.parse_args(argv).allow_mass_deletion
    try:
        result = run_and_record(
            vault=Path(VAULT_PATH), database=Path(MEMORY_DB_PATH), allow_mass_deletion=allow
        )
    except BackupError as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
