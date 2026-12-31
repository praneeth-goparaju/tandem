from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any
from zoneinfo import ZoneInfo

_STOP = {"the", "a", "an", "to", "for", "of", "and", "or", "in", "on", "at", "with"}

_HASH_TTL = timedelta(days=30)
_SEQ_THRESHOLD = 0.85
_OVERLAP_THRESHOLD = 0.65


def _tokens(title: str) -> list[str]:
    s = re.sub(r"[^\w\s]", " ", title.lower())
    return [t for t in s.split() if t and t not in _STOP]


def normalize_title(title: str) -> str:
    """The words that count, in their order: "Berlin to Rome" is not "Rome to Berlin"."""
    return " ".join(_tokens(title))


def _day(due: str | None) -> str | None:
    """The local day of an ISO date or time, or None for words like ``tomorrow``."""
    if not due:
        return None
    try:
        moment = datetime.fromisoformat(due.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        from src.orchestrator import config

        moment = moment.astimezone(ZoneInfo(config.TIMEZONE))
    return moment.date().isoformat()


def title_hash(title: str, due: str | None = None) -> str:
    key = normalize_title(title)
    if due:
        # Words such as "tomorrow" mean another day when they are said another day.
        key += "|" + (_day(due) or f"{due.strip().casefold()}|{datetime.now(UTC).date()}")
    return hashlib.sha256(key.encode()).hexdigest()


def _same_task(title: str, due: str | None, other: dict[str, Any]) -> bool:
    """Whether ``other`` is this very task: the same words, and the same day when one is given."""
    if normalize_title(title) != normalize_title(_title(other)):
        return False
    if not due:
        return True
    theirs = other.get("due")
    day = theirs.get("date") if isinstance(theirs, dict) else theirs
    return _day(due) is not None and _day(due) == _day(str(day) if day else None)


def _title(task: dict[str, Any]) -> str:
    return task.get("content") or task.get("title") or ""


def fuzzy_match(a: str, b: str) -> bool:
    na, nb = " ".join(sorted(_tokens(a))), " ".join(sorted(_tokens(b)))
    if not na or not nb:
        return False
    if SequenceMatcher(None, na, nb).ratio() >= _SEQ_THRESHOLD:
        return True
    ta, tb = set(_tokens(a)), set(_tokens(b))
    if len(ta) < 3 or len(tb) < 3:
        return False
    overlap = len(ta & tb) / min(len(ta), len(tb))
    return overlap >= _OVERLAP_THRESHOLD


def check_local_hash(conn: sqlite3.Connection, h: str) -> dict | None:
    row = conn.execute(
        "SELECT original_title, todoist_id, created_at FROM task_hashes "
        "WHERE content_hash = ? AND expires_at >= ?",
        (h, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S")),
    ).fetchone()
    if not row:
        return None
    return {"original_title": row[0], "todoist_id": row[1], "created_at": row[2]}


def record_hash(
    conn: sqlite3.Connection, title: str, todoist_id: str | None, due: str | None = None
) -> None:
    now = datetime.now(UTC)
    conn.execute(
        "INSERT OR REPLACE INTO task_hashes "
        "(content_hash, normalized_title, original_title, todoist_id, created_at, expires_at) "
        "VALUES (?,?,?,?,?,?)",
        (
            title_hash(title, due),
            normalize_title(title),
            title,
            todoist_id,
            now.isoformat(),
            (now + _HASH_TTL).isoformat(),
        ),
    )
    conn.commit()


async def dedup_and_add(
    manager,
    title: str,
    *,
    description: str = "",
    project: str | None = None,
    priority: int | None = None,
    due: str | None = None,
    labels: list[str] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Create a task with the given TaskManager, unless this very task exists already.

    The same task has the same words, and the same day when one is given. A task that only
    looks similar ("passport for Tom", "passport for Eva") is created, and the result names
    the similar one so that the caller can close it if both mean the same.

    Returns {'ok': True, 'deduped': bool, 'result': str[, 'id': str]}.
    Backend errors propagate: callers own the error envelope.
    """
    from src.db import get_db

    conn = get_db()

    prior = check_local_hash(conn, title_hash(title, due))
    if prior:
        return {
            "ok": True,
            "deduped": True,
            "result": f"DEDUP (local hash): matched prior task '{prior['original_title'][:60]}'",
        }

    pending = await manager.list_pending()
    for where, tasks in (("pending", pending), ("completed", None)):
        for t in tasks if tasks is not None else await manager.list_completed(limit=100):
            if _same_task(title, due, t):
                record_hash(conn, title, str(t.get("id", "")) or None, due)
                return {
                    "ok": True,
                    "deduped": True,
                    "result": f"DEDUP ({where}): the same task exists: '{_title(t)[:60]}'",
                }
    similar = next((_title(t) for t in pending if fuzzy_match(title, _title(t))), "")

    result = await manager.add(
        title,
        description=description,
        project=project,
        priority=priority,
        due=due,
        labels=labels,
        idempotency_key=idempotency_key,
    )
    record_hash(conn, title, str(result.get("id", "")) or None, due)
    said = f"created task id={result.get('id', '?')}"
    if similar:
        said += f"; a similar task is open too: '{similar[:60]}'"
    return {"ok": True, "deduped": False, "id": result.get("id"), "result": said}
