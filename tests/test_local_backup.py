import sqlite3
import subprocess
from pathlib import Path

import pytest

from src.orchestrator import local_backup


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("BRAIN_BACKUP_STAMP_PATH", raising=False)
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("first\n")
    history = tmp_path / "history.git"
    subprocess.run(["git", "init", "-q", "--bare", str(history)], check=True)
    data = tmp_path / "data"
    data.mkdir()
    database = data / "vault.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (1)")
    return vault, history, database


def commits(history: Path) -> int:
    out = subprocess.run(["git", "--git-dir", str(history), "rev-list", "--count", "HEAD"],
                         capture_output=True, text=True, check=False)
    return int(out.stdout.strip() or 0)


def test_a_backup_commits_the_vault_copies_the_database_and_stamps(setup):
    vault, history, database = setup
    result = local_backup.run_backup(vault=vault, database=database, history=history)

    assert result.startswith("vault committed")
    assert commits(history) == 1
    [copy] = (database.parent / "backups").glob("vault-*.db")
    assert sqlite3.connect(copy).execute("SELECT x FROM t").fetchall() == [(1,)]
    assert copy.stat().st_mode & 0o777 == 0o600
    stamp = database.parent / "local-backup.stamp"
    assert stamp.stat().st_mode & 0o777 == 0o600 and stamp.read_text().strip().endswith("+00:00")


def test_an_unchanged_vault_makes_no_new_commit(setup):
    vault, history, database = setup
    local_backup.run_backup(vault=vault, database=database, history=history)
    assert local_backup.run_backup(vault=vault, database=database, history=history).startswith("vault unchanged")
    assert commits(history) == 1


def test_a_failed_vault_snapshot_does_not_advance_the_stamp(setup):
    vault, _history, database = setup
    with pytest.raises(local_backup.BackupError, match="missing"):
        local_backup.run_backup(vault=vault, database=database, history=vault.parent / "nowhere.git")
    assert not (database.parent / "local-backup.stamp").exists()


def test_a_git_error_is_reported_not_read_as_no_changes(setup, monkeypatch):
    vault, history, database = setup
    real = local_backup._git

    def refusing(history_dir, vault_dir, *args):
        if args[:1] == ("add",):
            return subprocess.CompletedProcess(args, 128, "", "error: open(\".x\"): Operation not permitted")
        return real(history_dir, vault_dir, *args)

    monkeypatch.setattr(local_backup, "_git", refusing)
    with pytest.raises(local_backup.BackupError, match="Operation not permitted"):
        local_backup.run_backup(vault=vault, database=database, history=history)


def test_only_the_newest_seven_database_copies_are_kept(setup):
    _vault, _history, database = setup
    for day in range(1, 10):
        local_backup.copy_database(database, today=f"2026-10-0{day}")
    kept = sorted(p.name for p in (database.parent / "backups").glob("vault-*.db"))
    assert kept == [f"vault-2026-10-0{day}.db" for day in range(3, 10)]


# A backup that would hide a loss


def test_a_folder_that_cannot_be_read_fails_the_backup(setup):
    vault, history, database = setup
    people = vault / "People"
    people.mkdir()
    (people / "one.md").write_text("one\n")
    local_backup.run_backup(vault=vault, database=database, history=history)
    stamp = local_backup.stamp_path(database)
    stamp.unlink()
    (vault / "note.md").write_text("second\n")
    people.chmod(0)
    try:
        with pytest.raises(local_backup.BackupError, match="People"):
            local_backup.run_backup(vault=vault, database=database, history=history)
    finally:
        people.chmod(0o700)

    assert commits(history) == 1 and not stamp.exists()
    assert local_backup.run_backup(vault=vault, database=database, history=history).startswith(
        "vault committed"
    )
    shown = subprocess.run(
        ["git", "--git-dir", str(history), "show", "--name-status", "--format=", "HEAD"],
        capture_output=True, text=True, check=True,
    )
    assert shown.stdout.split() == ["M", "note.md"]


def test_a_vault_without_notes_fails_the_backup(setup):
    vault, history, database = setup
    local_backup.run_backup(vault=vault, database=database, history=history)
    (vault / "note.md").unlink()

    with pytest.raises(local_backup.BackupError, match="no notes"):
        local_backup.run_backup(vault=vault, database=database, history=history)
    assert commits(history) == 1


def _many(vault: Path, count: int) -> list[Path]:
    notes = [vault / f"n{number}.md" for number in range(count)]
    for number, note in enumerate(notes):
        note.write_text(f"note number {number}\n")
    return notes


def test_losing_most_notes_fails_the_backup_until_the_owner_allows_it(setup):
    vault, history, database = setup
    notes = _many(vault, 30)
    local_backup.run_backup(vault=vault, database=database, history=history)
    for note in notes[:20]:
        note.unlink()

    with pytest.raises(local_backup.BackupError, match="20 of 31 files.*--allow-mass-deletion"):
        local_backup.run_backup(vault=vault, database=database, history=history)
    assert commits(history) == 1

    local_backup.run_backup(
        vault=vault, database=database, history=history, allow_mass_deletion=True
    )
    assert commits(history) == 2


def test_moving_most_notes_is_not_a_loss(setup):
    vault, history, database = setup
    notes = _many(vault, 30)
    local_backup.run_backup(vault=vault, database=database, history=history)
    (vault / "Archive").mkdir()
    for note in notes:
        note.rename(vault / "Archive" / note.name)

    local_backup.run_backup(vault=vault, database=database, history=history)
    assert commits(history) == 2


def test_a_damaged_database_does_not_replace_a_good_copy(setup):
    _vault, _history, database = setup
    with sqlite3.connect(database) as conn:
        conn.executemany("INSERT INTO t VALUES (?)", [("x" * 500,) for _ in range(400)])
    for day in range(1, 8):
        local_backup.copy_database(database, today=f"2026-10-0{day}")
    raw = bytearray(database.read_bytes())
    for page in range(5, 12):
        raw[page * 4096 : page * 4096 + 200] = b"\xff" * 200
    database.write_bytes(bytes(raw))

    with pytest.raises(local_backup.BackupError, match="damaged"):
        local_backup.copy_database(database, today="2026-10-08")

    folder = database.parent / "backups"
    assert sorted(p.name for p in folder.iterdir()) == [
        f"vault-2026-10-0{day}.db" for day in range(1, 8)
    ]


def test_the_reason_of_a_failure_is_kept_for_the_alert_and_removed_after_a_success(
    setup, monkeypatch, capsys
):
    vault, history, database = setup
    from src.orchestrator import config

    monkeypatch.setattr(config, "VAULT_PATH", str(vault))
    monkeypatch.setattr(config, "MEMORY_DB_PATH", str(database))
    monkeypatch.setenv("BRAIN_VAULT_HISTORY", str(vault.parent / "nowhere.git"))

    assert local_backup.main([]) == 1
    reason = local_backup.last_error(database)
    assert reason is not None and "nowhere.git is missing" in reason
    assert "nowhere.git is missing" in capsys.readouterr().err
    assert local_backup.error_path(database).stat().st_mode & 0o777 == 0o600

    monkeypatch.setenv("BRAIN_VAULT_HISTORY", str(history))
    assert local_backup.main([]) == 0
    assert local_backup.last_error(database) is None


def test_the_database_is_copied_although_the_vault_needs_the_owner(setup):
    vault, history, database = setup
    (vault / "note.md").unlink()

    with pytest.raises(local_backup.BackupError, match="no notes"):
        local_backup.run_backup(vault=vault, database=database, history=history)

    assert len(list((database.parent / "backups").glob("vault-*.db"))) == 1
    assert not local_backup.stamp_path(database).exists()


def test_a_stopped_git_leaves_no_lock_for_the_next_run(setup, monkeypatch):
    vault, history, database = setup
    run = subprocess.run

    def too_slow(command, **kwargs):
        (history / "index.lock").touch()
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(local_backup.subprocess, "run", too_slow)
    with pytest.raises(local_backup.BackupError, match="longer than 600 seconds"):
        local_backup.run_backup(vault=vault, database=database, history=history)

    monkeypatch.setattr(local_backup.subprocess, "run", run)
    assert local_backup.run_backup(vault=vault, database=database, history=history).startswith(
        "vault committed"
    )


def test_a_repository_inside_the_vault_is_named_and_not_passed_as_saved(setup):
    vault, history, database = setup
    inner = vault / "project"
    inner.mkdir()
    (inner / "code.md").write_text("inner\n")
    git = ["git", "-C", str(inner), "-c", "user.name=t", "-c", "user.email=t@localhost"]
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "one"]):
        subprocess.run([*git, *command], check=True)

    with pytest.raises(local_backup.BackupError, match="Git repositories of their own.*project"):
        local_backup.run_backup(vault=vault, database=database, history=history)
    assert commits(history) == 0
