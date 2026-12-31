from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("brain.slack_thread")

_DEFAULT_LIMIT = 50
_PAGE = 200
_MAX_PAGES = 25
_MAX_PROMPT_CHARS = 12_000


async def fetch_thread(
    client: Any,
    channel: str,
    thread_ts: str,
    *,
    limit: int = _DEFAULT_LIMIT,
) -> list[dict]:
    """Return a Slack thread in order: its first message and the newest ones, `limit` in all.

    Each message dict has at least {user, text, ts, thread_ts?}. Slack is asked every
    time, because the message before the one being answered may be seconds old. It gives a
    thread from its start, so every page is read. Returns [] on error (logged; never raises).
    """
    messages: list[dict] = []
    cursor: str | None = None
    for _ in range(_MAX_PAGES):
        try:
            resp = await client.conversations_replies(
                channel=channel, ts=thread_ts, limit=_PAGE, **({"cursor": cursor} if cursor else {})
            )
        except Exception as e:  # noqa: BLE001
            log.warning(f"conversations.replies failed for {channel}/{thread_ts}: {e}")
            return []
        if not resp.get("ok"):
            log.warning(
                f"conversations.replies not ok for {channel}/{thread_ts}: {resp.get('error')}"
            )
            return []
        messages += resp.get("messages") or []
        cursor = (resp.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    else:
        log.warning(f"thread {channel}/{thread_ts} is too long to read to its end")
    if len(messages) <= limit:
        return messages
    return [messages[0], *messages[-(limit - 1):]]


def format_thread_for_prompt(
    messages: list[dict],
    *,
    user_names: dict[str, str] | None = None,
) -> str:
    """Render a thread as a chronological transcript for an agent prompt.

    `user_names` maps Slack user ids to display names. Unknown users show as
    their raw id.
    """
    user_names = user_names or {}
    lines: list[str] = []
    for m in messages:
        if m.get("subtype") in {"channel_join", "channel_leave"}:
            continue
        speaker = m.get("username") or user_names.get(m.get("user", ""), m.get("user", "?"))
        if m.get("bot_id") and not m.get("username"):
            speaker = "brain"
        text = (m.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"[{speaker}]: {text}")
    transcript = "\n".join(lines)
    if len(transcript) <= _MAX_PROMPT_CHARS:
        return transcript
    return "[earlier thread text truncated]\n" + transcript[-_MAX_PROMPT_CHARS:]
