"""The shared database connection: first start of several processes, and a write that failed."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_several_processes_can_start_on_a_new_database(tmp_path):
    code = "import sys; from src.db import get_db; print(flush=True); sys.stdin.readline(); get_db()"
    for number in range(5):
        path = str(tmp_path / f"new-{number}.db")
        started = [
            subprocess.Popen(
                [sys.executable, "-c", code], cwd=REPO, text=True,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={**os.environ, "MEMORY_DB_PATH": path, "VAULT_DB_PATH": path},
            )
            for _ in range(6)
        ]
        for process in started:
            assert process.stdout is not None
            process.stdout.readline()
        for process in started:
            assert process.stdin is not None
            process.stdin.write("go\n")
            process.stdin.flush()
        errors = [process.communicate(timeout=60)[1] for process in started]
        assert [process.returncode for process in started] == [0] * 6, errors


@pytest.fixture
def other(isolated_db):
    isolated_db.get_db().execute("PRAGMA busy_timeout=50")
    connection = sqlite3.connect(isolated_db.MEMORY_DB_PATH)
    yield connection
    connection.close()


def _count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]


def test_a_write_that_failed_does_not_block_later_ones(isolated_db, other):
    """After a swallowed error the old open transaction kept reads stale until a restart."""
    from src.brain.notifications_audit import record_notification

    def record(status: str) -> None:
        record_notification(agent="a", area=None, title="t", message="m", status=status, signal_ts=None,
                            finding_id=None, group_id=None)

    conn = isolated_db.get_db()
    other.execute("BEGIN IMMEDIATE")
    record("lost")
    assert not conn.in_transaction
    other.rollback()
    assert _count(conn) == 0
    other.execute("INSERT INTO notifications (id,agent,title,message,status,created_at) VALUES ('x','a','t','m','s','n')")
    other.commit()
    assert _count(conn) == 1
    record("sent")
    assert _count(conn) == 2


def test_a_refused_row_does_not_leave_a_transaction_open(isolated_db):
    conn = isolated_db.get_db()
    for statement in ("INSERT INTO findings (id) VALUES ('x')", "INSERT INTO nowhere VALUES (1)"):
        with pytest.raises(sqlite3.Error):
            conn.execute(statement)
        assert not conn.in_transaction


def test_an_error_inside_a_transaction_keeps_its_earlier_rows(isolated_db):
    conn = isolated_db.get_db()
    conn.execute("INSERT INTO daemon_state (key, value) VALUES ('a', '1')")
    with pytest.raises(sqlite3.Error):
        conn.execute("INSERT INTO findings (id) VALUES ('x')")
    conn.commit()
    assert conn.execute("SELECT value FROM daemon_state WHERE key='a'").fetchone() == ("1",)


def test_a_journal_file_that_disappears_during_the_check_is_no_error(tmp_path, monkeypatch):
    from src.brain import sqlite_security

    path = tmp_path / "new.db"
    path.touch()
    journal = tmp_path / "new.db-journal"
    journal.touch()
    real_chmod = os.chmod

    def another_process_ends_first(target, *args, **kwargs):
        if Path(target) == journal:
            journal.unlink()
        real_chmod(target, *args, **kwargs)

    monkeypatch.setattr(sqlite_security.os, "chmod", another_process_ends_first)
    sqlite_security.secure_sqlite_files(path)
    assert not journal.exists()
