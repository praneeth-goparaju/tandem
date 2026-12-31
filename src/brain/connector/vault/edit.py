"""Change existing text in a note: one exact passage at a time, with undo.

These are the plain functions behind the ``vault_edit``, ``vault_edit_confirm``
and ``vault_undo`` tools. An edit replaces one passage, ``old``, that must
appear exactly once in the note, with ``new``. The chat sends the hash from
its ``vault_read`` of the note and a short reason.

Fixed rules in ``decide`` say whether the edit runs at once or waits for the
owner's Approve button. Mail and web pages can carry planted instructions, so
the rules hold anything large or structural, and every edit from a chat that
read mail in the last 30 minutes. An edit runs without a tap only when all of
these hold:

- the new text, and the note where it went in, use no line ending other than
  ``\\n`` and ``\\r\\n``. The connector's reader splits lines on ``\\n`` only,
  while YAML and Markdown also end lines at a lone ``\\r`` and PyYAML at
  ``\\x85``, ``\\u2028`` and ``\\u2029``, so such characters could hide or plant
  frontmatter keys and headings;
- it changes at most 10 lines;
- it removes at most a quarter of the note's lines (a line that is replaced
  counts as removed);
- it touches no heading. A heading line is one starting with ``#`` after
  any spaces or tabs, or a line of only ``=`` or ``-`` characters (spaces
  around them allowed) under a non-blank line outside the frontmatter. The
  lines looked at are the changed lines, the line right after each changed
  block (its heading status depends on the line above), the whole lines the
  passage and the new text lie on, and the passage and new text themselves;
- it leaves the frontmatter, the leading ``---`` block, as it was. The one
  exception is a note under the actions folder of the vault layout: there the
  lines for ``status``, ``completed``, ``follow_up`` and ``updated`` may be
  changed, added or removed, each with one plain word or date as its value.
  Every other frontmatter line must stay as it was, in the same order, and
  every other field must still read the same when the block is parsed;
- the note is not in the other person's daily notes;
- fewer than 20 edits by the same person's chats ran in the last 60 minutes;
- the chat has not read mail in the last 30 minutes.

Lines are counted by comparing the note before and after the edit with
``difflib``, without the equal lines at its start and end. YAML and Markdown end a line at ``\\r\\n``, ``\\r`` or ``\\n``, so all
three are turned into ``\\n`` before anything is counted; otherwise a lone
``\\r`` could hide extra lines from every rule. Every edit that runs is
recorded in the undo store with the note's hash after the edit, and the row is
recorded before the note is written, so no note changes without one. ``undo`` puts
the old passage back only while the note still has that hash, so it never
overwrites a later change.

A held edit can be confirmed only by the person whose chat made it. Either
person can undo any edit.
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import posixpath
import re
import sqlite3
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal

import yaml

from src.brain.connector.layout import DEFAULT_LAYOUT
from src.brain.connector.people import DEFAULT_PERSON_KEY, DEFAULT_PERSON_NAME
from src.brain.connector.vault import note_yaml
from src.brain.connector.vault.coordination import StaleVersion, coordinated_write
from src.brain.connector.vault.paths import OWNER_ONLY, check_writable
from src.brain.connector.vault.read import ReadResult, _split_lines
from src.brain.connector.vault.undo_store import UndoStore
from src.brain.connector.vault.write import _read_back, _read_strict, _refuse_placeholder

_logger = logging.getLogger(__name__)

MAX_LINES = 10
MAX_COMPARED = 1000
MAX_EDITS_PER_HOUR = 20
MIN_REASON_WORDS = 3
FRONTMATTER_FENCE = "---"

RECORD_STATE_FIELDS = ("status", "completed", "follow_up", "updated")
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_-]+")
_RECORD_STATE_LINE = re.compile(
    rf"^(?:{'|'.join(RECORD_STATE_FIELDS)}):(?:[ \t]+[A-Za-z0-9_-]+)?[ \t]*$"
)
_UNUSUAL_LINE_END = re.compile("\r(?!\n)|[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_SETEXT_UNDERLINE = re.compile(r"[ \t]*[=-]+[ \t]*")


class EditRefused(Exception):
    """The edit, held edit or undo cannot run; the message says why."""


@dataclass
class Decision:
    allow: bool
    reason: str


@dataclass
class EditResult:
    status: Literal["done", "held"]
    edit_id: str | None
    held_id: str | None
    reason: str
    read_back: ReadResult | None


def _bare(line: str) -> str:
    return line.rstrip("\r\n")


def _frontmatter(text: str) -> list[str] | None:
    """Return the lines of the leading ``---`` block, fences included."""
    lines = _split_lines(text.removeprefix("﻿"))
    if not lines or _bare(lines[0]).rstrip() != FRONTMATTER_FENCE:
        return None
    for end in range(1, len(lines)):
        if _bare(lines[end]).rstrip() == FRONTMATTER_FENCE:
            return lines[: end + 1]
    return None


def _in_actions(rel: str, actions_dir: str) -> bool:
    parts = posixpath.normpath(unicodedata.normalize("NFC", rel)).casefold().split("/")
    folder = posixpath.normpath(unicodedata.normalize("NFC", actions_dir)).casefold().split("/")
    return len(parts) > len(folder) and parts[: len(folder)] == folder


def _is_record_state_line(line: str) -> bool:
    return _RECORD_STATE_LINE.match(_bare(line)) is not None


def _parsed(block: list[str]) -> dict[object, object] | None:
    try:
        data = note_yaml.load("".join(block[1:-1]))
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def _plain(value: object) -> bool:
    if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
        return True
    return isinstance(value, str | int) and _PLAIN_VALUE.fullmatch(str(value)) is not None


def _frontmatter_kept(rel: str, before: str, after: str, actions_dir: str) -> bool:
    """Say whether the edit leaves the frontmatter as the rules allow.

    Outside the actions folder the block must be unchanged. Inside it, only
    the lines of ``RECORD_STATE_FIELDS`` may differ. The check is made twice,
    on the lines and on the parsed block, because a new line can change what
    the lines around it mean (a line placed above an indented line, a second
    line for the same field).
    """
    old_block, new_block = _frontmatter(before), _frontmatter(after)
    if old_block == new_block:
        return True
    if old_block is None or new_block is None:
        return False
    if not _in_actions(rel, actions_dir):
        return False
    old_rest = [line for line in old_block if not _is_record_state_line(line)]
    new_rest = [line for line in new_block if not _is_record_state_line(line)]
    if old_rest != new_rest:
        return False
    names = [line.split(":", 1)[0] for line in new_block if _is_record_state_line(line)]
    if len(names) != len(set(names)):
        return False
    old_data, new_data = _parsed(old_block), _parsed(new_block)
    if old_data is None or new_data is None:
        return False
    if not all(_plain(new_data.get(name)) for name in RECORD_STATE_FIELDS):
        return False
    for name in RECORD_STATE_FIELDS:
        old_data.pop(name, None)
        new_data.pop(name, None)
    return old_data == new_data


def _one_line_end(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _touched_lines(text: str, start: int, end: int) -> range:
    """Return the indexes of the lines of ``text`` that ``start:end`` lie on."""
    if start >= end:
        return range(0)
    return range(text.count("\n", 0, start), text.count("\n", 0, end - 1) + 1)


def _starts_heading(line: str) -> bool:
    return line.lstrip(" \t").startswith("#")


def _is_heading(lines: list[str], index: int, frontmatter_lines: int) -> bool:
    line = _bare(lines[index])
    if _starts_heading(line):
        return True
    return (
        index >= max(frontmatter_lines, 1)
        and _SETEXT_UNDERLINE.fullmatch(line) is not None
        and bool(lines[index - 1].strip())
    )


def _unusual_at_join(after: str, index: int | None, new: str) -> bool:
    """Say whether the edited note has an unusual line ending where ``new`` went in.

    Deleting the ``\\n`` of a ``\\r\\n`` leaves a lone ``\\r`` without one in
    ``new``. The search runs over the whole text so the check sees the
    character after the window.
    """
    if index is None:
        return False
    found = _UNUSUAL_LINE_END.search(after, max(index - 1, 0))
    return found is not None and found.start() <= index + len(new)


def _first_index(note: str, old: str) -> int | None:
    index = note.find(old) if old else -1
    return None if index == -1 else index


def changed_blocks(before: list[str], after: list[str]) -> list[tuple[range, range]]:
    """The blocks of lines that differ, as their indexes in ``before`` and in ``after``.

    The equal lines at the start and at the end are left out before the comparison,
    because its time grows with the square of what it is given and every other
    vault write waits for it. A block of more than ``MAX_COMPARED`` lines counts
    as changed as a whole.
    """
    shorter = min(len(before), len(after))
    head = 0
    while head < shorter and before[head] == after[head]:
        head += 1
    tail = 0
    while tail < shorter - head and before[-1 - tail] == after[-1 - tail]:
        tail += 1
    old, new = before[head : len(before) - tail], after[head : len(after) - tail]
    if not old and not new:
        return []
    if max(len(old), len(new)) > MAX_COMPARED:
        return [(range(head, head + len(old)), range(head, head + len(new)))]
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    return [
        (range(head + i1, head + i2), range(head + j1, head + j2))
        for tag, i1, i2, j1, j2 in matcher.get_opcodes()
        if tag != "equal"
    ]


def decide(
    rel: str,
    note_text: str,
    old: str,
    new: str,
    edits_last_hour: int,
    mail_read_recently: bool,
    *,
    actions_dir: str = DEFAULT_LAYOUT.actions_dir,
    day_of: str | None = None,
) -> Decision:
    """Say whether replacing ``old`` with ``new`` in ``note_text`` may run without a tap.

    ``day_of`` is the name of the other person whose daily notes the note is in.
    When the edit is held, ``reason`` names every rule it breaks, joined by
    ``"; "``.
    """
    index = _first_index(note_text, old)
    if index is None:
        raw_before, raw_after, raw_start = old, new, 0
    else:
        raw_before = note_text
        raw_after = note_text[:index] + new + note_text[index + len(old) :]
        raw_start = index
    before, after = _one_line_end(raw_before), _one_line_end(raw_after)
    before_lines, after_lines = _split_lines(before), _split_lines(after)
    before_seen: set[int] = set()
    after_seen: set[int] = set()
    replaced = removed = 0
    for gone, came in changed_blocks(before_lines, after_lines):
        replaced += max(len(gone), len(came))
        removed += len(gone)
        before_seen.update(range(gone.start, min(gone.stop + 1, len(before_lines))))
        after_seen.update(range(came.start, min(came.stop + 1, len(after_lines))))
    start = len(_one_line_end(raw_before[:raw_start]))
    before_seen.update(
        _touched_lines(before, start, len(_one_line_end(raw_before[: raw_start + len(old)])))
    )
    after_seen.update(
        _touched_lines(after, start, len(_one_line_end(raw_after[: raw_start + len(new)])))
    )
    before_front = len(_frontmatter(before) or [])
    after_front = len(_frontmatter(after) or [])
    touches_heading = (
        any(_is_heading(before_lines, i, before_front) for i in before_seen)
        or any(_is_heading(after_lines, i, after_front) for i in after_seen)
        or any(
            _starts_heading(line)
            for line in _split_lines(_one_line_end(old)) + _split_lines(_one_line_end(new))
        )
    )

    broken: list[str] = []
    if _UNUSUAL_LINE_END.search(new) or _unusual_at_join(raw_after, index, new):
        broken.append("uses an unusual line ending")
    if replaced > MAX_LINES:
        broken.append(f"replaces {replaced} lines, the limit is {MAX_LINES}")
    total = len(before_lines)
    if total and removed * 4 > total:
        share = -(-removed * 100 // total)
        broken.append(f"removes {share}% of the note, the limit is a quarter")
    if touches_heading:
        broken.append("touches a heading")
    if not _frontmatter_kept(rel, before, after, actions_dir):
        broken.append("changes frontmatter")
    if edits_last_hour >= MAX_EDITS_PER_HOUR:
        broken.append(f"{edits_last_hour} edits already ran in the last hour")
    if day_of is not None:
        broken.append(f"is in {day_of}'s daily notes")
    if mail_read_recently:
        broken.append("this chat read mail in the last 30 minutes")
    if broken:
        return Decision(allow=False, reason="; ".join(broken))
    return Decision(allow=True, reason="small edit within the rules")


def _count(note: str, passage: str) -> int:
    """Count where ``passage`` starts in ``note``, overlapping places included."""
    found, index = 0, note.find(passage)
    while index != -1:
        found += 1
        index = note.find(passage, index + 1)
    return found


def _read_current(vault: Path, rel: str, owner_only: tuple[str, ...]) -> tuple[Path, str, str]:
    path = check_writable(vault, rel, owner_only=owner_only)
    if not path.exists():
        _refuse_placeholder(path, rel)
        raise FileNotFoundError(rel)
    text, current = _read_strict(path, rel)
    return path, text, current


def _write_edit(
    vault: Path,
    store: UndoStore,
    path: Path,
    rel: str,
    text: str,
    old: str,
    new: str,
    expected_hash: str,
    person: str,
) -> tuple[str, ReadResult]:
    """Record the undo row, then write the note; a write that fails takes the row away again.

    The row is recorded first so that a note is never changed without a way
    to undo it. If the connector stops between the two steps, the row that is
    left names a hash the note never had, so ``undo`` refuses it.
    """
    index = text.index(old)
    after = text[:index] + new + text[index + len(old) :]
    hash_after = hashlib.sha256(after.encode("utf-8")).hexdigest()
    edit_id = store.record(rel, old, new, hash_after, index, person)
    try:
        written = coordinated_write(path, after, expected_hash)
    except BaseException:
        try:
            store.forget(edit_id)
        except (OSError, sqlite3.Error):
            _logger.warning("undo row of an edit that was not written could not be removed")
        raise
    return edit_id, _read_back(vault, rel, written)


def apply_edit(
    vault: Path,
    store: UndoStore,
    rel: str,
    old: str,
    new: str,
    expected_hash: str,
    reason: str,
    mail_read_recently: bool,
    *,
    actions_dir: str = DEFAULT_LAYOUT.actions_dir,
    owner_only: tuple[str, ...] = OWNER_ONLY,
    person: str = DEFAULT_PERSON_KEY,
    day_of: str | None = None,
) -> EditResult:
    """Replace the one place ``old`` appears in the note with ``new``, or hold the edit.

    ``person`` is whose chat asks: the edit limit counts that person's edits,
    and the edit or held edit is recorded under them.

    Raises ``PathRefused`` for a path a chat may not write, ``StaleVersion``
    when the note's hash is not ``expected_hash`` or the note changes while it
    is written, and ``EditRefused`` when ``reason`` is shorter than a few words
    or ``old`` is empty, missing or appears more than once.
    """
    path, text, current = _read_current(vault, rel, owner_only)
    if len(reason.split()) < MIN_REASON_WORDS:
        raise EditRefused("give a reason of a few words for this edit")
    if current != expected_hash:
        raise StaleVersion(f"{rel} changed after it was read; read it again")
    if not old:
        raise EditRefused("the passage to replace is empty")
    found = _count(text, old)
    if found == 0:
        raise EditRefused(f"the passage was not found in {rel}")
    if found > 1:
        raise EditRefused(
            f"the passage appears {found} times in {rel}; include more of the text around it"
        )
    edits_last_hour = store.edits_since(datetime.now(UTC) - timedelta(hours=1), person)
    decision = decide(
        rel,
        text,
        old,
        new,
        edits_last_hour,
        mail_read_recently,
        actions_dir=actions_dir,
        day_of=day_of,
    )
    if not decision.allow:
        held_id = store.hold(rel, old, new, expected_hash, reason, person)
        return EditResult(
            status="held", edit_id=None, held_id=held_id, reason=decision.reason, read_back=None
        )
    edit_id, read_back = _write_edit(
        vault, store, path, rel, text, old, new, expected_hash, person
    )
    return EditResult(
        status="done", edit_id=edit_id, held_id=None, reason=decision.reason, read_back=read_back
    )


def confirm_held(
    vault: Path,
    store: UndoStore,
    held_id: str,
    person: str = DEFAULT_PERSON_KEY,
    person_names: Mapping[str, str] | None = None,
    *,
    owner_only: tuple[str, ...] = OWNER_ONLY,
) -> EditResult:
    """Run an edit the rules held, once ``person``, whose chat made it, has approved it.

    Raises ``StaleVersion`` when the note changed since the edit was held; the
    held edit then stays in the store. Raises ``EditRefused`` when there is no
    held edit with this id, or when it was held for another person.
    ``person_names`` gives the names the refusal shows.
    """
    names = person_names or {}
    try:
        held = store.take_held(held_id)
    except KeyError:
        raise EditRefused(f"there is no held edit {held_id}; it may have run already") from None
    if held.person != person:
        name = names.get(held.person) or held.person or "another person"
        raise EditRefused(f"this edit is held for {name}'s approval; only {name} can approve it")
    path, text, current = _read_current(vault, held.rel, owner_only)
    if current != held.expected_hash:
        raise StaleVersion(
            f"{held.rel} changed since this edit was held, so it was not run; "
            "read the note and ask for the edit again"
        )
    edit_id, read_back = _write_edit(
        vault, store, path, held.rel, text, held.old, held.new, held.expected_hash, person
    )
    store.drop_held(held_id)
    return EditResult(
        status="done",
        edit_id=edit_id,
        held_id=held_id,
        reason=f"approved by {names.get(person, DEFAULT_PERSON_NAME)}",
        read_back=read_back,
    )


def undo(
    vault: Path,
    store: UndoStore,
    edit_id: str,
    *,
    owner_only: tuple[str, ...] = OWNER_ONLY,
) -> ReadResult:
    """Put back the passage an edit replaced and return the note as read back.

    Raises ``EditRefused`` when there is no edit with this id or the note
    changed since the edit, and ``StaleVersion`` when it changes while the
    undo is written.
    """
    try:
        row = store.get(edit_id)
    except KeyError:
        raise EditRefused(f"there is no edit {edit_id} to undo") from None
    path, text, current = _read_current(vault, row.rel, owner_only)
    end = row.start + len(row.new)
    if current != row.hash_after or text[row.start : end] != row.new:
        raise EditRefused(
            f"{row.rel} changed since the edit, so it was not undone; "
            "read the note and change it back with a new edit"
        )
    written = coordinated_write(path, text[: row.start] + row.old + text[end:], current)
    return _read_back(vault, row.rel, written)
