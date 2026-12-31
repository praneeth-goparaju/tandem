"""Search, read and list notes in the vault.

These are the plain functions behind the ``vault_search``, ``vault_read`` and
``vault_list`` tools. Every path from a chat goes through ``resolve_in_vault``; reading and listing use
``check_readable``, which also refuses hidden paths.

Search is a substring match on lines of Markdown notes. Only when no line holds
the query as it was typed does it look for lines, and then for notes, that hold
every word of it in any order. Both the query and each
line are normalised to NFC and case-folded, so ``führerschein`` finds
``Führerschein`` whether the note was stored in NFC or NFD, while
``fuhrerschein`` does not. Folders and files whose name starts with ``.`` are
skipped. That covers ``.obsidian``, ``.trash`` and ``.claude``, and also the
``.X.md.icloud`` placeholder iCloud leaves for a note it has offloaded.

Results use vault-relative paths with ``/`` separators in NFC. Line numbers are
1-based and count lines ended by ``\\n``.
"""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePath, PurePosixPath

import yaml

from src.brain.connector.vault import note_yaml
from src.brain.connector.vault.paths import ICLOUD_SUFFIX, check_readable, resolve_in_vault

NOTE_SUFFIX = ".md"
MAX_READ_CHARS = 100_000
FRONTMATTER_FENCE = "---"
DAY = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")


_MIN_NAME_CHARS = 5
_MAX_NAMED_NOTES = 3
AS_TYPED = "as typed"
WORDS_IN_LINE = "every word in one line"
WORDS_IN_NOTE = "every word in one note or its file name"


class NotDownloaded(Exception):
    """The note exists only as an iCloud placeholder and is not on this Mac yet."""


class NoSuchFolder(Exception):
    """The place to search is neither a folder of the vault nor a note."""


@dataclass
class Match:
    path: str
    line: int
    text: str


@dataclass
class SearchResult:
    matches: list[Match]
    total: int  # every hit in the vault, also the ones left out of ``matches``
    left_out: tuple[str, ...] = ()  # whose notes were not searched
    not_read: int = 0  # notes only in iCloud, or that could not be opened
    found_by: str = AS_TYPED


@dataclass
class ReadResult:
    path: str
    text: str
    hash: str
    total_lines: int
    cut_after: int | None = None  # the last line returned, when the size limit cut the text
    cut_in_line: bool = False  # that one line is itself over the limit, so its end is missing
    changed_again: bool = False  # after a write: something else changed the note right after it


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def _fold(text: str) -> str:
    return _nfc(_nfc(text).casefold())


def _root(vault: Path) -> Path:
    return vault.expanduser().resolve(strict=False)


def _relative(path: Path, root: Path) -> str:
    return _nfc(PurePosixPath(path.relative_to(root).as_posix()).as_posix())


def _relative_or_none(path: Path, root: Path) -> PurePosixPath | None:
    try:
        return PurePosixPath(
            PurePath(_nfc(str(path))).relative_to(PurePath(_nfc(str(root)))).as_posix()
        )
    except ValueError:
        return None


def _split_lines(text: str) -> list[str]:
    """Split on ``\\n`` only, keeping the line ends."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _frontmatter(text: str) -> dict[object, object] | None:
    """Return the leading ``---`` block as a dict, or None if absent, broken or with an alias."""
    lines = _split_lines(text.removeprefix("﻿"))
    if not lines or lines[0].rstrip() != FRONTMATTER_FENCE:
        return None
    for end, line in enumerate(lines[1:], start=1):
        if line.rstrip() == FRONTMATTER_FENCE:
            try:
                data = note_yaml.load("".join(lines[1:end]))
            except yaml.YAMLError:
                return None
            return data if isinstance(data, dict) else None
    return None


def _has_field(text: str, field: tuple[str, str]) -> bool:
    data = _frontmatter(text)
    if data is None:
        return False
    key, wanted = field
    if key not in data:
        return False
    if not wanted:
        return True
    value = data[key]
    return any(
        _fold(str(item)) == _fold(wanted)
        for item in (value if isinstance(value, list) else [value])
        if not isinstance(item, (list, dict))
    )


def _placeholders(
    start: Path, root: Path, leave_out: Callable[[str], str | None] | None
) -> int:
    """How many notes under ``start`` are only in iCloud, so only their placeholder is here."""
    count = 0
    for here, dirs, files in os.walk(start):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if name.startswith(".") and name.endswith(NOTE_SUFFIX + ICLOUD_SUFFIX):
                note = Path(here) / name[1 : -len(ICLOUD_SUFFIX)]
                if leave_out is None or leave_out(_relative(note, root)) is None:
                    count += 1
    return count


def _note_files(start: Path, root: Path) -> list[Path]:
    """Find notes under ``start`` by the names they have on disk.

    A file whose real path leaves the vault, through a symlink, is skipped.
    """
    found: list[Path] = []
    for here, dirs, files in os.walk(start):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith(".") or not name.endswith(NOTE_SUFFIX):
                continue
            path = Path(here) / name
            real = path.resolve(strict=False)
            if _relative_or_none(real, root) is None:
                continue
            found.append(real)
    return found


def _day(value: object) -> date | None:
    """The day a text or date starts with, written YYYY-MM-DD, or None.

    A list or mapping is not looked at: YAML aliases can make a short one
    enormous once it is written out as text.
    """
    if not isinstance(value, (str, date)):
        return None
    found = DAY.match(str(value))
    if found is None:
        return None
    try:
        return date.fromisoformat(found.group())
    except ValueError:
        return None


def _note_day(path: Path, text: str) -> date:
    """The day a note is from, for sorting.

    The first date in the file name, else ``updated`` or ``date`` in the
    frontmatter, else the day the file last changed. A value that is not a
    date, such as a template's placeholder, is passed over.
    """
    for found in DAY.finditer(path.name):
        if (day := _day(found.group())) is not None:
            return day
    fields = _frontmatter(text) or {}
    for key in ("updated", "date"):
        if (day := _day(fields.get(key))) is not None:
            return day
    try:
        return date.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return date.min


def _shares(counts: list[int], limit: int) -> list[int]:
    """How many hits each note may show, for notes in the order they are shown.

    Every note gets one before any note gets a second, and so on, so one long
    note never uses up the limit.
    """
    shares = [0] * len(counts)
    left = min(limit, sum(counts))
    while left:
        for index, count in enumerate(counts):
            if left and shares[index] < count:
                shares[index] += 1
                left -= 1
    return shares


def notes_named_like(
    vault: Path, rel: str, leave_out: Callable[[str], str | None] | None = None
) -> list[str]:
    """Where the notes are whose file name is that of ``rel``, or else begins with it."""
    wanted = _fold(PurePosixPath(rel).name.removesuffix(NOTE_SUFFIX).strip())
    if len(wanted) < _MIN_NAME_CHARS:
        return []
    root = _root(vault)
    same: list[str] = []
    longer: list[str] = []
    for path in _note_files(root, root):
        name, found = _fold(path.stem), _relative(path, root)
        if name.startswith(wanted) and (leave_out is None or leave_out(found) is None):
            (same if name == wanted else longer).append(found)
    return (same or longer)[:_MAX_NAMED_NOTES]


def search(
    vault: Path,
    query: str,
    folder: str | None = None,
    field: tuple[str, str] | None = None,
    limit: int = 50,
    leave_out: Callable[[str], str | None] | None = None,
) -> SearchResult:
    """Find lines containing ``query`` in the vault's notes, newest notes first.

    ``folder`` limits the search to one vault folder, or to one note when it is a
    note's path; ``NoSuchFolder`` is raised when it is neither. ``field`` keeps
    only notes whose frontmatter has that key with that value, or with a list
    that holds it, ignoring case, or with any value when it is empty; a note whose frontmatter cannot be parsed
    never matches. A folder whose own path has a part starting with ``.`` is
    not searched.

    When no line contains ``query`` as typed, the lines that hold all its words
    are returned, and when there are none, one line of every note that holds
    them all, counting its file name. ``found_by`` says which of the three it was.

    At most ``limit`` matches are returned, shared out by ``_shares``; a note
    that has more hits than its share shows its last ones, because new entries
    stand at the end of a note. The lines of one note stay together and in
    order. ``total`` counts every hit, also the ones left out.

    With an empty ``query`` and a ``field``, every matching note is listed once,
    at line 1 with its first line. An empty ``query`` alone finds nothing.

    ``leave_out`` names whose note a path is when that note is not to be
    searched, and the result lists those names once each.
    """
    start = resolve_in_vault(vault, folder or "")
    root = _root(vault)
    wanted = _fold(query)
    nothing = SearchResult([], 0)
    if limit <= 0 or (not wanted and field is None):
        return nothing
    inside = _relative_or_none(start, root)
    if inside is None or any(part.startswith(".") for part in inside.parts):
        return nothing
    one_note = start.is_file() and start.name.endswith(NOTE_SUFFIX)
    if not one_note and not start.is_dir():
        raise NoSuchFolder(folder)
    words = list(dict.fromkeys(wanted.split()))
    found: dict[str, list[tuple[date, list[Match]]]] = {
        AS_TYPED: [], WORDS_IN_LINE: [], WORDS_IN_NOTE: [],
    }
    skipped: dict[str, None] = {}
    not_read = 0 if one_note else _placeholders(start, root, leave_out)
    for path in [start] if one_note else _note_files(start, root):
        whose = leave_out(_relative(path, root)) if leave_out is not None else None
        if whose is not None:
            skipped[whose] = None
            continue
        try:
            text = path.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            not_read += 1
            continue
        if field is not None and not _has_field(text, field):
            continue
        rel = _relative(path, root)
        lines = _split_lines(text)
        if wanted:
            hits = [
                Match(path=rel, line=number, text=_nfc(line.rstrip("\r\n")))
                for number, line in enumerate(lines, start=1)
                if wanted in _fold(line)
            ]
        else:
            hits = [Match(path=rel, line=1, text=_nfc(lines[0].rstrip("\r\n")) if lines else "")]
        look = wanted and not hits and not found[AS_TYPED]
        in_line, in_note = _word_hits(rel, lines, words) if look else ([], [])
        for how, lines_found in (
            (AS_TYPED, hits), (WORDS_IN_LINE, in_line), (WORDS_IN_NOTE, in_note),
        ):
            if lines_found:
                found[how].append((_note_day(path, text), lines_found))
    found_by = next((how for how, notes in found.items() if notes), AS_TYPED)
    notes = found[found_by]
    notes.sort(key=lambda note: note[0], reverse=True)  # stable: one day's notes stay in path order
    counts = [len(hits) for _, hits in notes]
    matches: list[Match] = []
    for (_, hits), share in zip(notes, _shares(counts, limit), strict=True):
        matches.extend(hits[len(hits) - share :])
    return SearchResult(matches, sum(counts), tuple(skipped), not_read, found_by)


def _word_hits(rel: str, lines: list[str], words: list[str]) -> tuple[list[Match], list[Match]]:
    """The lines that hold every word; and, when the note and its file name hold them all
    together, the one line with the most of them."""
    in_line: list[Match] = []
    best, most, missing = 0, 0, set(words)
    for index, line in enumerate(lines):
        folded = _fold(line)
        present = {word for word in words if word in folded}
        missing -= present
        if len(present) > most:
            best, most = index, len(present)
        if len(present) == len(words):
            in_line.append(Match(path=rel, line=index + 1, text=_nfc(line.rstrip("\r\n"))))
    name = _fold(PurePosixPath(rel).stem)
    if any(word not in name for word in missing):
        return in_line, []
    text = _nfc(lines[best].rstrip("\r\n")) if lines else ""
    return in_line, [Match(path=rel, line=best + 1, text=text)]


def _within(lines: list[str], max_chars: int) -> tuple[str, int, bool]:
    """The whole lines from the front of ``lines`` that fit in ``max_chars``.

    Returns the text, how many lines it holds, and whether the last one was
    cut. A first line that is over the limit by itself is cut to the limit, so
    a read always returns something.
    """
    size = 0
    for count, line in enumerate(lines):
        size += len(line)
        if size > max_chars:
            if count == 0:
                return line[:max_chars], 1, True
            return "".join(lines[:count]), count, False
    return "".join(lines), len(lines), False


def read_note(
    vault: Path,
    rel: str,
    start: int | None = None,
    end: int | None = None,
    *,
    max_chars: int | None = None,
) -> ReadResult:
    """Read a note, or the lines ``start`` to ``end`` (1-based, inclusive).

    ``hash`` is the SHA-256 of the whole file's bytes even when a range is
    asked for or the text is cut, and ``total_lines`` counts the whole file.
    With ``max_chars``, text longer than that many characters is cut at the
    end of the last whole line that fits; ``cut_after`` then names that line,
    so the next read can start at the line after it. Raises
    ``ValueError`` when ``start`` or ``end`` is below 1, and ``NotDownloaded``
    when only the iCloud placeholder is on disk.
    """
    if (start is not None and start < 1) or (end is not None and end < 1):
        raise ValueError("start and end are 1-based line numbers")
    path = check_readable(vault, rel)
    if not path.exists():
        if path.with_name(f".{path.name}.icloud").exists():
            raise NotDownloaded(f"{rel} is in iCloud and not downloaded to this Mac yet")
        raise FileNotFoundError(rel)
    raw = path.read_bytes()
    lines = _split_lines(raw.decode("utf-8", errors="replace"))
    first = start if start is not None else 1
    last = end if end is not None else len(lines)
    wanted = lines[first - 1 : last]
    text, cut_after, cut_in_line = "".join(wanted), None, False
    if max_chars is not None and len(text) > max_chars:
        text, kept, cut_in_line = _within(wanted, max_chars)
        cut_after = first + kept - 1
    return ReadResult(
        path=_relative(path, _root(vault)),
        text=text,
        hash=hashlib.sha256(raw).hexdigest(),
        total_lines=len(lines),
        cut_after=cut_after,
        cut_in_line=cut_in_line,
    )


def list_folder(vault: Path, rel: str = "") -> list[str]:
    """List a vault folder: sorted names, folders with a trailing ``/``.

    Names starting with ``.`` are hidden, which also hides iCloud placeholders.
    """
    path = check_readable(vault, rel)
    if not path.is_dir():
        raise FileNotFoundError(rel)
    names = []
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.name.startswith("."):
                continue
            names.append(_nfc(entry.name) + ("/" if entry.is_dir() else ""))
    return sorted(names)
