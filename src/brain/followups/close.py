"""Close a follow-up item everywhere it shows: its row, and the Apple Reminders it set.

Every path that closes an item (a card button, a "done F-…" reply, a chat or
the owner's own Claude session through `follow_ups_update`) calls
`close_follow_up`, so Done in one place is Done in all of them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re

from src.brain.actions import queue

log = logging.getLogger("brain.followups.close")

CLOSING = ("done", "dismissed")
_REMINDER_ID = re.compile(r"created reminder id=(\S+)")
_TICKED = re.compile(r"^action \S+ executed:")


def linked_reminder_ids(item: dict) -> list[str]:
    """The Apple Reminders ids of the reminders this item's proposals created."""
    raw = item.get("action_ids") or []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = []
    found = []
    for action_id in raw:
        row = queue.get(str(action_id))
        if row is None or row.get("type") != "create_reminder" or row.get("status") not in ("executed", "partial"):
            continue
        match = _REMINDER_ID.search(str(row.get("result") or ""))
        if match:
            found.append(match.group(1).rstrip(",.;"))
    return list(dict.fromkeys(found))


def smart_reminder_rationale(follow_up_id: str) -> str:
    return f"smart reminder for {follow_up_id}"


def smart_reminder_actions(item: dict) -> list[dict]:
    """The queued actions of the Apple Reminders `remind_me` made for this item."""
    rows = [queue.get(str(action_id)) for action_id in json.loads(item.get("action_ids") or "[]")]
    return [
        row for row in rows
        if row is not None and row.get("type") == "create_reminder"
        and row.get("rationale") == smart_reminder_rationale(item["id"])
    ]


async def drop_smart_reminders(follow_up_id: str, actions: list[dict]) -> None:
    """Tick the Apple Reminders of these actions, because a new time replaced them."""
    from src.db import drop_follow_up_actions

    ids = [str(row["id"]) for row in actions]
    for row in actions:
        queue.transition_status(row["id"], "pending", "rejected", result="replaced by a new time")
        queue.transition_status(row["id"], "approved", "failed", result="replaced by a new time")
    for reminder_id in linked_reminder_ids({"action_ids": ids}):
        await _tick(reminder_id, follow_up_id, why="moved to a new time")
    drop_follow_up_actions(follow_up_id, ids)


async def _tick(reminder_id: str, follow_up_id: str, *, why: str = "closed") -> bool:
    """Complete one reminder; False when it is still open."""
    from src.brain.mcp.caller_context import ToolCaller, caller_scope
    from src.brain.mcp.tools.actions import propose_action

    caller = ToolCaller(
        agent="follow_ups", area="alfred_private", allowed_action_types=frozenset({"complete_reminder"}),
    )
    with caller_scope(caller):
        result = await propose_action({
            "type": "complete_reminder",
            "payload": {"id": reminder_id},
            "rationale": f"{follow_up_id} was {why}",
        })
    said = " ".join(str(block.get("text") or "") for block in result.get("content") or [])
    if result.get("is_error") or not _TICKED.search(said):
        log.warning("reminder %s for %s was not ticked: %s", reminder_id, follow_up_id, said)
        return False
    return True


def _close_row(follow_up_id: str, status: str, actor: str) -> dict | None:
    import src.db as db

    item = db.get_follow_up(follow_up_id)
    if item is None or item["status"] not in ("open", "raised"):
        return None
    if status == "dismissed":
        changed = db.dismiss_follow_up(follow_up_id)
    else:
        changed = db.update_follow_up(follow_up_id, status="done", expected_status=item["status"])
    if not changed:
        return None
    try:
        db.record_event(actor=actor, action="follow_up_closed", subject=follow_up_id, detail=status)
    except Exception as exc:  # noqa: BLE001
        log.warning("follow_up_closed for %s not journaled: %s", follow_up_id, exc)
    return item


async def close_follow_up(follow_up_id: str, status: str, *, actor: str) -> list[str] | None:
    """Set an open or raised item done or dismissed and tick its linked reminders.

    Returns the ids of the reminders that could not be ticked, or None when the item is
    unknown or already closed; nothing else changes then.
    The database work runs in a worker thread, off the event loop.
    """
    if status not in CLOSING:
        raise ValueError(f"status must be one of {', '.join(CLOSING)}")
    item = await asyncio.to_thread(_close_row, follow_up_id, status, actor)
    if item is None:
        return None
    return [
        reminder_id
        for reminder_id in await asyncio.to_thread(linked_reminder_ids, item)
        if not await _tick(reminder_id, follow_up_id)
    ]
