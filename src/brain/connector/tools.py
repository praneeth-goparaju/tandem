"""The vault connector's vault tools: one table, and the bodies behind it.

``run_tool`` checks the arguments against the schema, runs the body and turns
every exception into text that starts with ``ERROR:``, without the vault
folder's place on disk, so no exception leaves a tool.

The vault functions run in worker threads. Every vault write (append, create,
open item, edit, confirm, undo) holds ``ToolEnv.write_lock``, so one vault
write runs at a time. A body runs to its end once started, even when the call
is cancelled, so a cancel never releases the lock while a write is running.
"""

from __future__ import annotations

import asyncio
import logging
import os
import posixpath
import unicodedata
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from zoneinfo import ZoneInfo

import anyio

from src.brain.connector.config import system_timezone
from src.brain.connector.layout import DEFAULT_LAYOUT, VaultLayout, owner_only_paths
from src.brain.connector.people import DEFAULT_PERSON_KEY, DEFAULT_PERSON_NAME
from src.brain.connector.vault import actions, edit, read, write
from src.brain.connector.vault.coordination import StaleVersion
from src.brain.connector.vault.edit import EditRefused, EditResult
from src.brain.connector.vault.paths import PathRefused
from src.brain.connector.vault.read import NotDownloaded, ReadResult
from src.brain.connector.vault.undo_store import UndoStore
from src.brain.connector.vault.write import NameExists
from src.gateway.validation import SchemaValidationError, validate_arguments

_logger = logging.getLogger(__name__)

class ICloudCall(Protocol):
    """Run one iCloud brain tool by name with its arguments and return its text.

    The third argument, given only when it is not empty, is extra environment
    for the tool's process: the iCloud account of the person who calls.
    """

    def __call__(
        self, name: str, arguments: dict[str, Any], extra_env: Mapping[str, str] | None = ..., /
    ) -> str: ...


@dataclass
class ToolEnv:
    """What every tool body shares."""

    vault: Path
    undo: UndoStore
    icloud: ICloudCall | None = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    zone: ZoneInfo = field(default_factory=lambda: ZoneInfo(system_timezone()))
    layout: VaultLayout = DEFAULT_LAYOUT
    person_names: Mapping[str, str] = field(default_factory=dict)
    layouts: Mapping[str, VaultLayout] = field(default_factory=dict)  # by person key
    protected: tuple[str, ...] = ()  # the settings' protected_paths: read, never written


def no_write_paths(env: ToolEnv) -> tuple[str, ...]:
    """The paths no chat may write: every layout's owner-only paths and the settings' own."""
    layouts = (env.layout, *env.layouts.values())
    return (*(path for layout in layouts for path in owner_only_paths(layout)), *env.protected)


def _parts(path: str) -> list[str]:
    clean = posixpath.normpath(unicodedata.normalize("NFC", path)).casefold()
    return [part for part in clean.split("/") if part != "."]


def _day_owner(env: ToolEnv, rel: str) -> str | None:
    """The key of the person whose daily notes folder holds ``rel``, or None.

    One person's folder can be inside another's, so the longest folder counts.
    """
    parts = _parts(rel)
    held = [
        (len(folder), key)
        for key, layout in env.layouts.items()
        if parts[: len(folder := _parts(layout.daily_notes_dir))] == folder
    ]
    return max(held)[1] if held else None


def _others_day(env: ToolEnv, call: Call, rel: str) -> str | None:
    """The key of the other person whose daily notes ``rel`` is in, or None."""
    owner = _day_owner(env, rel)
    return None if owner is None or owner == call.person else owner


@dataclass(frozen=True)
class Call:
    """What one call knows about who makes it: the person, their layout, lists and calendars."""

    mail_read_recently: bool = False
    person: str = DEFAULT_PERSON_KEY
    person_name: str = DEFAULT_PERSON_NAME
    layout: VaultLayout | None = None  # None: the connector's own layout, ``ToolEnv.layout``
    reminder_lists: tuple[str, ...] | None = None
    calendars: tuple[str, ...] | None = None
    icloud_apple_id: str | None = None
    icloud_imap_user: str | None = None
    default_icloud: bool = True  # the Mac's own iCloud account is used only at the empty prefix


ToolFunc = Callable[[ToolEnv, Call, dict[str, Any]], Awaitable[str]]


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    schema: dict[str, Any]
    func: ToolFunc
    full: bool
    limited: bool
    read_only: bool
    destructive: bool


# Text helpers


def visible(text: str) -> str:
    """``text`` with invisible and control characters written out, ``repr`` style.

    A line break is shown as ``\\n`` and then kept, so the passage still reads
    line by line.
    """
    out: list[str] = []
    for char in text:
        if char == "\n":
            out.append("\\n\n")
        elif char == "\t":
            out.append("\\t")
        elif char == "\r":
            out.append("\\r")
        elif char == "\\":
            out.append("\\\\")
        elif char != " " and unicodedata.category(char)[0] in "CZ":
            code = ord(char)
            out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            out.append(char)
    return "".join(out)


def _note(result: ReadResult, first: str) -> str:
    if result.changed_again:
        first += (
            "\nThe note was changed again right after this write, by Obsidian, a plugin or "
            "iCloud. Below is what it holds now. Write again only what is missing there."
        )
    return f"{first}\npath: {result.path}\nhash: {result.hash}\nlines: {result.total_lines}\n\n{result.text}"


HELD_MARK = "Edit held for "
HELD_RULE = "Rule that held it: "


def held_prefix(name: str) -> str:
    """The first line of a held edit's text, naming the person who must approve it."""
    return f"{HELD_MARK}{name}'s approval; nothing was written."


def _held(rel: str, old: str, new: str, result: EditResult, name: str) -> str:
    return (
        f"{held_prefix(name)}\n"
        f"{HELD_RULE}{result.reason}\n"
        f"Note: {rel}\n"
        f"Old passage:\n{visible(old)}\n"
        f"New passage:\n{visible(new)}\n"
        f"held_id: {result.held_id}\n"
        "Call vault_edit_confirm with this id to run it.\n"
        f"Before that, ask {name} with a question card (Approve / Skip) that shows the note, the "
        "old text and the new text, and confirm only after Approve. If no question card is "
        "available, ask in plain text. In a scheduled run with nobody there, list this held edit "
        "and its held_id in today's daily note and do not confirm it."
    )


def _done(result: EditResult) -> str:
    assert result.read_back is not None
    return _note(
        result.read_back,
        f"Done. edit_id: {result.edit_id} (vault_undo with this id puts the old passage back)\n"
        f"Rule check: {result.reason}",
    )


def _text_arg(args: Mapping[str, Any], name: str, default: str = "") -> str:
    value = args.get(name)
    return value if isinstance(value, str) else default


def _date_arg(args: Mapping[str, Any], name: str) -> date | None:
    value = _text_arg(args, name).strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{name} must be a date written YYYY-MM-DD") from None


# Vault bodies


async def _vault_search(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    field_name, field_value = _text_arg(args, "field_name"), _text_arg(args, "field_value")
    if field_value and not field_name:
        raise ValueError("field_value needs field_name")
    folder = _text_arg(args, "folder")
    named = _others_day(env, call, folder) if folder else None

    def leave_out(rel: str) -> str | None:
        owner = _others_day(env, call, rel)
        return None if owner == named else owner

    try:
        result = await asyncio.to_thread(
            read.search,
            env.vault,
            _text_arg(args, "query"),
            folder or None,
            (field_name, field_value) if field_name else None,
            int(args.get("limit", 50)),
            leave_out,
        )
    except read.NoSuchFolder:
        return f"No such folder: {folder}"
    unread = []
    if result.not_read:
        notes = "1 note" if result.not_read == 1 else f"{result.not_read} notes"
        unread = [
            f"{notes} could not be searched: not downloaded from iCloud or not readable."
        ]
    not_searched = [
        f"{env.person_names.get(key, key)}'s daily notes were not searched. "
        f"Give {env.layouts[key].daily_notes_dir!r} as the folder to search them."
        for key in result.left_out
    ]
    if not result.matches:
        return "\n".join(["No matches.", *unread, *not_searched])
    shown, left_out = len(result.matches), result.total - len(result.matches)
    first = f"All {shown} hits shown."
    if left_out:
        first = (
            f"Showing {shown} of {result.total} hits, newest notes first. "
            f"{left_out} hits not shown, from these notes or older ones."
        )
    if result.found_by != read.AS_TYPED:
        first = f"No line has these words as you typed them. Below: {result.found_by}. {first}"
    hits = [f"{m.path}:{m.line}: {m.text}" for m in result.matches]
    return "\n".join([first, *unread, *hits, *not_searched])


def _cut_notice(result: ReadResult) -> str:
    """Say where a long read was cut and how to read on."""
    if result.cut_after is None:
        return ""
    limit = f"{read.MAX_READ_CHARS:,}"
    if result.cut_in_line:
        notice = (
            f" CUT: line {result.cut_after} is longer than the limit of {limit} characters, "
            "so only its beginning is shown."
        )
    else:
        notice = (
            f" CUT: the text is longer than the limit of {limit} characters, so it stops "
            f"after line {result.cut_after} of {result.total_lines}."
        )
    if result.cut_after < result.total_lines:
        notice += f" Call vault_read with start={result.cut_after + 1} to read on."
    return notice + " The hash is still the hash of the whole note."


async def _vault_read(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    start, end = args.get("start"), args.get("end")
    result = await asyncio.to_thread(
        partial(
            read.read_note, env.vault, args["path"], start, end, max_chars=read.MAX_READ_CHARS
        )
    )
    first = "Note read."
    if start is not None or end is not None or result.cut_after is not None:
        shown_to = result.cut_after or min(end or result.total_lines, result.total_lines)
        first = f"Lines {start or 1} to {shown_to} of the note."
    return _note(result, first + _cut_notice(result))


async def _vault_list(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    names = await asyncio.to_thread(read.list_folder, env.vault, _text_arg(args, "path"))
    return "\n".join(names) if names else "The folder is empty."


async def _vault_append(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    """Append to a note, by default the caller's daily note, made from the caller's template.

    The owner-only paths come from the connector's layout, never the caller's.
    """
    now = datetime.now(env.zone)
    layout = call.layout or env.layout
    rel = _text_arg(args, "path") or write.daily_note_path(now, layout)
    heading = _text_arg(args, "heading") or None
    async with env.write_lock:
        result = await asyncio.to_thread(
            partial(
                write.append,
                env.vault,
                rel,
                args["text"],
                heading,
                now,
                layout=layout,
                owner_only=no_write_paths(env),
            )
        )
    return _note(result, "Added. The note now reads:")


async def _vault_create(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    async with env.write_lock:
        result = await asyncio.to_thread(
            partial(
                write.create,
                env.vault,
                args["path"],
                args["text"],
                layout=env.layout,
                owner_only=no_write_paths(env),
            )
        )
    return _note(result, "Created. The note reads:")


async def _vault_edit(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    rel, old, new = args["path"], args["old"], args["new"]
    day_of = _others_day(env, call, rel)
    async with env.write_lock:
        result = await asyncio.to_thread(
            edit.apply_edit,
            env.vault,
            env.undo,
            rel,
            old,
            new,
            args["expected_hash"],
            args["reason"],
            call.mail_read_recently,
            actions_dir=env.layout.actions_dir,
            owner_only=no_write_paths(env),
            person=call.person,
            day_of=env.person_names.get(day_of, day_of) if day_of is not None else None,
        )
    if result.status == "held":
        return _held(rel, old, new, result, call.person_name)
    return _done(result)


async def _vault_edit_confirm(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    async with env.write_lock:
        result = await asyncio.to_thread(
            edit.confirm_held,
            env.vault,
            env.undo,
            args["held_id"],
            call.person,
            {**env.person_names, call.person: call.person_name},
            owner_only=no_write_paths(env),
        )
    return _done(result)


async def _vault_undo(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    async with env.write_lock:
        result = await asyncio.to_thread(
            edit.undo,
            env.vault,
            env.undo,
            args["edit_id"],
            owner_only=no_write_paths(env),
        )
    return _note(result, "Undone. The note now reads:")


async def _open_item_add(env: ToolEnv, call: Call, args: dict[str, Any]) -> str:
    """Add an open item; it belongs to the caller unless ``owner`` names someone else.

    A connector without people writes no owner, as before people existed.
    """
    status = cast(Literal["next", "waiting"], args["status"])
    due, follow_up = _date_arg(args, "due"), _date_arg(args, "follow_up")
    named = call.person != DEFAULT_PERSON_KEY
    owner = (_text_arg(args, "owner") or call.person) if named else None
    async with env.write_lock:
        result = await asyncio.to_thread(
            partial(
                actions.open_item_add,
                env.vault,
                args["outcome"],
                status,
                due,
                _text_arg(args, "waiting_on") or None,
                follow_up,
                _text_arg(args, "source"),
                datetime.now(env.zone).date(),
                owner=owner,
                assigned_by=call.person if named else None,
                layout=env.layout,
                owner_only=no_write_paths(env),
            )
        )
    return _note(result, "Open item created:")


# Schemas


def string_schema(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def object_schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


_PATH = string_schema("Path of the note inside the vault, for example 'Notes/Appointments.md'.")
_DATE = "A date written YYYY-MM-DD."

_VAULT_TOOLS: tuple[ToolDef, ...] = (
    ToolDef(
        name="vault_search",
        description=(
            "Search the vault's notes for words, optionally inside one folder or only in notes "
            "whose frontmatter field has a given value, and return the matching lines; it never "
            "changes anything. Newest notes first. The first line says whether hits were left "
            "out. Search results are single lines: before you answer about a topic, open its "
            "note with vault_read."
        ),
        schema=object_schema(
            {
                "query": string_schema("Words to find, matched without regard to case."),
                "folder": string_schema("Only search inside this vault folder."),
                "field_name": string_schema("Only notes whose frontmatter has this field..."),
                "field_value": string_schema("...with this value. Left out: with any value."),
                "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            }
        ),
        func=_vault_search,
        full=True,
        limited=True,
        read_only=True,
        destructive=False,
    ),
    ToolDef(
        name="vault_read",
        description=(
            "Read a note, or a range of its lines, and return its text with the content hash "
            "that vault_edit needs; a read longer than 100,000 characters is cut at a line end "
            "and says which line to start the next read at; it never changes anything."
        ),
        schema=object_schema(
            {
                "path": _PATH,
                "start": {"type": "integer", "minimum": 1, "description": "First line, from 1."},
                "end": {"type": "integer", "minimum": 1, "description": "Last line, included."},
            },
            ["path"],
        ),
        func=_vault_read,
        full=True,
        limited=True,
        read_only=True,
        destructive=False,
    ),
    ToolDef(
        name="vault_list",
        description="List the notes and folders in a vault folder; it never changes anything.",
        schema=object_schema(
            {"path": string_schema("Folder inside the vault; empty for the top.")}
        ),
        func=_vault_list,
        full=True,
        limited=True,
        read_only=True,
        destructive=False,
    ),
    ToolDef(
        name="vault_append",
        description=(
            "Add text to the end of a note or of one heading's section, creating today's daily "
            "note from the template when it is missing; it never overwrites or removes text."
        ),
        schema=object_schema(
            {
                "path": string_schema("Path of the note; leave it out for today's daily note."),
                "text": string_schema("The text to add."),
                "heading": string_schema(
                    "Add under this heading; a new one is made if none matches."
                ),
            },
            ["text"],
        ),
        func=_vault_append,
        full=True,
        limited=True,
        read_only=False,
        destructive=False,
    ),
    ToolDef(
        name="vault_create",
        description=(
            "Create a new note, its name ending in .md; it never replaces a note and refuses a "
            "name that any note in the vault already has."
        ),
        schema=object_schema(
            {"path": _PATH, "text": string_schema("The whole note.")}, ["path", "text"]
        ),
        func=_vault_create,
        full=True,
        limited=True,
        read_only=False,
        destructive=False,
    ),
    ToolDef(
        name="vault_edit",
        description=(
            "Replace one exact passage in a note you have just read, at once when the change is "
            "small and otherwise held until the person you are working with approves it; it never deletes or moves a note."
        ),
        schema=object_schema(
            {
                "path": _PATH,
                "old": string_schema(
                    "The exact passage to replace; it must appear once in the note."
                ),
                "new": string_schema("The text to put in its place."),
                "expected_hash": string_schema("The hash vault_read returned for this note."),
                "reason": string_schema("One sentence saying why."),
            },
            ["path", "old", "new", "expected_hash", "reason"],
        ),
        func=_vault_edit,
        full=True,
        limited=False,
        read_only=False,
        destructive=False,
    ),
    ToolDef(
        name="vault_edit_confirm",
        description=(
            "Run an edit that vault_edit held, once the owner has approved it; it never runs when "
            "the note changed after the edit was held."
        ),
        schema=object_schema(
            {"held_id": string_schema("The held_id vault_edit returned.")}, ["held_id"]
        ),
        func=_vault_edit_confirm,
        full=True,
        limited=False,
        read_only=False,
        destructive=True,
    ),
    ToolDef(
        name="vault_undo",
        description=(
            "Put back the passage an earlier vault_edit replaced; it never overwrites a note that "
            "changed after that edit."
        ),
        schema=object_schema(
            {"edit_id": string_schema("The edit_id the edit returned.")}, ["edit_id"]
        ),
        func=_vault_undo,
        full=True,
        limited=False,
        read_only=False,
        destructive=True,
    ),
    ToolDef(
        name="open_item_add",
        description=(
            "Record one thing that is left open as a new note in the open-items folder, with status next or "
            "waiting; it never changes an existing open item."
        ),
        schema=object_schema(
            {
                "outcome": string_schema("What done looks like, in a few words."),
                "status": {"type": "string", "enum": ["next", "waiting"]},
                "due": string_schema(f"Optional due date. {_DATE}"),
                "waiting_on": string_schema("Who it waits on; needed for status waiting."),
                "follow_up": string_schema(
                    f"When to follow up; needed for status waiting. {_DATE}"
                ),
                "source": string_schema("Where it came from, in a few words."),
            },
            ["outcome", "status"],
        ),
        func=_open_item_add,
        full=True,
        limited=True,
        read_only=False,
        destructive=False,
    ),
)


OWNER_BOTH = "both"


def _with_owner(tool: ToolDef, people: tuple[str, ...]) -> ToolDef:
    """``open_item_add`` with an ``owner`` argument naming each person, or both."""
    schema = deepcopy(tool.schema)
    schema["properties"]["owner"] = {
        "type": "string",
        "enum": [*people, OWNER_BOTH],
        "description": "Whose task this is. Default: the person you are working with.",
    }
    return replace(tool, schema=schema)


def vault_tools(people: tuple[str, ...] = ()) -> list[ToolDef]:
    """A new list of the vault tools.

    ``people`` are the keys of the people in the settings; with more than one,
    ``open_item_add`` takes an ``owner``.
    """
    if len(people) < 2:
        return list(_VAULT_TOOLS)
    return [
        _with_owner(tool, people) if tool.name == "open_item_add" else tool
        for tool in _VAULT_TOOLS
    ]


_TARGET_KEYS = (
    "path",
    "held_id",
    "edit_id",
    "id",
    "uid",
    "event_url",
    "outcome",
    "title",
    "summary",
    "query",
    "folder",
    "list_name",
    "date_from",
)
_LONG_TEXT_KEYS = frozenset({"old", "new", "text", "content", "notes", "description"})


def audit_target(args: Mapping[str, Any]) -> str:
    """What a call acts on, for the audit log: the first of the usual argument names it has."""
    for key in _TARGET_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def audit_args(args: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments for the audit log, with note and passage text replaced by its length.

    The text an edit replaces belongs in the undo store, not in the audit log.
    """
    return {
        key: f"<{len(value)} characters>"
        if key in _LONG_TEXT_KEYS and isinstance(value, str)
        else value
        for key, value in args.items()
    }


def _plain(message: str, env: ToolEnv) -> str:
    """``message`` without the vault folder's place on disk."""
    for root in sorted(
        {str(env.vault.expanduser().resolve()), str(env.vault)}, key=len, reverse=True
    ):
        message = message.replace(root + os.sep, "").replace(root, "the vault")
    return message


def _as_listed(args: dict[str, Any], schema: Mapping[str, Any]) -> dict[str, Any]:
    """``args`` with a value such as 'Outlook' written as the schema lists it, 'outlook'."""
    result = dict(args)
    for name, rule in schema.get("properties", {}).items():
        value = result.get(name)
        if isinstance(value, str) and value not in (listed := rule.get("enum") or [value]):
            same = [item for item in listed if str(item).casefold() == value.strip().casefold()]
            result[name] = same[0] if len(same) == 1 else value
    return result


def _nearby(env: ToolEnv, call: Call, missing: str) -> str:
    """Where a note with the missing note's name is; never the other person's daily note."""
    found = read.notes_named_like(env.vault, missing, lambda rel: _others_day(env, call, rel))
    return f". Did you mean {' or '.join(found)}?" if found else ""


async def run_tool(tool: ToolDef, env: ToolEnv, args: dict[str, Any], call: Call) -> str:
    """Run one call of ``tool`` and return its text; every failure becomes ``ERROR: ...`` text."""
    try:
        args = _as_listed(args, tool.schema)
        validate_arguments(args, tool.schema)
        with anyio.CancelScope(shield=True):
            text = await tool.func(env, call, args)
        return text
    except SchemaValidationError as error:
        return f"ERROR: invalid arguments for {tool.name}: {error}"
    except FileNotFoundError as error:
        missing = error.filename or (error.args[0] if error.args else "")
        text = _plain(f"ERROR: nothing at {missing}", env)
        if not isinstance(args.get("path"), str) or args["path"] != missing:
            return text
        return text + await asyncio.to_thread(_nearby, env, call, missing)
    except (PathRefused, StaleVersion, NotDownloaded, NameExists, EditRefused, ValueError) as error:
        return _plain(f"ERROR: {error}", env)
    except Exception as error:
        _logger.warning("tool %s failed: %s", tool.name, type(error).__name__)
        return _plain(f"ERROR: {type(error).__name__}: {error}", env)
