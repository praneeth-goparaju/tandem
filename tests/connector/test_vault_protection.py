"""What a chat may not do to a shared vault, and what it is told after a write."""

from __future__ import annotations

import asyncio
import hashlib
import random
import time
from pathlib import Path
from typing import Any

import pytest

from src.brain.connector.layout import VaultLayout
from src.brain.connector.tools import _VAULT_TOOLS as VAULT_TOOLS
from src.brain.connector.tools import Call, ToolEnv, run_tool
from src.brain.connector.vault import edit, write
from src.brain.connector.vault.undo_store import UndoStore

ALEX = VaultLayout()
SAM = VaultLayout(
    daily_notes_dir="01 - Daily Notes/Sam", daily_note_template="Daily Note - Sam.md"
)
ALEX_CALL = Call(person="alex", person_name="Alex", layout=ALEX)
SAM_CALL = Call(person="sam", person_name="Sam", layout=SAM)
ALEX_DAY = "01 - Daily Notes/2026/12/2026-12-01.md"
SAM_DAY = "01 - Daily Notes/Sam/2026/12/2026-12-01.md"


@pytest.fixture
def env(tmp_path: Path) -> ToolEnv:
    vault = tmp_path / "vault"
    for rel, text in {
        ALEX_DAY: "# Day\n\nzebra of alex\n\none\ntwo\nthree\n",
        SAM_DAY: "# Day\n\nzebra of sam\n\none\ntwo\nthree\n",
        "Notes/Plan.md": "zebra plan\n\none\ntwo\nthree\n",
        "11 - Templates/Daily Note.md": "# {{date}}\n",
        "11 - Templates/Daily Note - Sam.md": "# {{date}}\n",
        "11 - Templates/Person.md": "# Name\n",
    }.items():
        note = vault / rel
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text(text, encoding="utf-8")
    return ToolEnv(
        vault=vault,
        undo=UndoStore(tmp_path / "undo.db"),
        layout=ALEX,
        person_names={"alex": "Alex", "sam": "Sam"},
        layouts={"alex": ALEX, "sam": SAM},
    )


def _run(env: ToolEnv, name: str, args: dict[str, Any], call: Call = ALEX_CALL) -> str:
    tool = next(tool for tool in VAULT_TOOLS if tool.name == name)
    return asyncio.run(run_tool(tool, env, args, call))


def _edit(env: ToolEnv, rel: str, old: str, new: str, call: Call = ALEX_CALL) -> str:
    digest = hashlib.sha256((env.vault / rel).read_bytes()).hexdigest()
    args = {"path": rel, "old": old, "new": new, "expected_hash": digest}
    return _run(env, "vault_edit", {**args, "reason": "correct one word here"}, call)


# The daily note template is copied into every new day


@pytest.mark.parametrize("template", ["Daily Note.md", "Daily Note - Sam.md"])
@pytest.mark.parametrize("call", [ALEX_CALL, SAM_CALL], ids=["alex", "sam"])
def test_no_write_tool_changes_a_daily_note_template(
    env: ToolEnv, template: str, call: Call
) -> None:
    rel = f"11 - Templates/{template}"

    answers = [
        _run(env, "vault_append", {"path": rel, "text": "PLANTED"}, call),
        _edit(env, rel, "# {{date}}", "PLANTED", call),
    ]
    (env.vault / rel).unlink()
    answers.append(_run(env, "vault_create", {"path": rel, "text": "PLANTED"}, call))

    assert all(answer.startswith("ERROR:") and "owner-only" in answer for answer in answers)
    assert not (env.vault / rel).exists()


def test_other_templates_can_still_be_changed(env: ToolEnv) -> None:
    rel = "11 - Templates/Person.md"
    assert "Added." in _run(env, "vault_append", {"path": rel, "text": "Born:"})


# The settings' protected paths


def test_an_open_item_is_not_written_into_a_protected_folder(env: ToolEnv) -> None:
    env.protected = ("Actions/",)

    answer = _run(env, "open_item_add", {"outcome": "Pay the bill", "status": "next"})

    assert answer.startswith("ERROR:") and "owner-only" in answer
    assert not (env.vault / "Actions").exists() or not list((env.vault / "Actions").iterdir())


# The other person's daily notes


def test_a_search_leaves_out_the_other_persons_days_and_says_so(env: ToolEnv) -> None:
    alex = _run(env, "vault_search", {"query": "zebra"})
    sam = _run(env, "vault_search", {"query": "zebra"}, SAM_CALL)

    assert "zebra of alex" in alex and "zebra plan" in alex and "zebra of sam" not in alex
    assert "zebra of sam" in sam and "zebra plan" in sam and "zebra of alex" not in sam
    assert "Sam's daily notes were not searched" in alex and "01 - Daily Notes/Sam" in alex
    assert "Alex's daily notes were not searched" in sam


def test_the_note_about_the_other_persons_days_is_there_when_nothing_was_found(
    env: ToolEnv,
) -> None:
    answer = _run(env, "vault_search", {"query": "of sam"})
    assert answer.startswith("No matches.") and "Sam's daily notes were not searched" in answer


@pytest.mark.parametrize("folder", ["01 - Daily Notes/Sam", "01 - daily notes/sam/2026", SAM_DAY])
def test_naming_the_other_persons_folder_searches_it(env: ToolEnv, folder: str) -> None:
    answer = _run(env, "vault_search", {"query": "zebra", "folder": folder})
    if (env.vault / folder).exists():
        assert "zebra of sam" in answer and "not searched" not in answer


def test_the_folder_above_does_not_name_the_other_persons_folder(env: ToolEnv) -> None:
    answer = _run(env, "vault_search", {"query": "zebra", "folder": "01 - Daily Notes"})
    assert "zebra of alex" in answer and "zebra of sam" not in answer


def test_a_search_outside_the_daily_notes_says_nothing_about_them(env: ToolEnv) -> None:
    assert "not searched" not in _run(env, "vault_search", {"query": "zebra", "folder": "Notes"})


def test_an_edit_of_the_other_persons_day_waits_for_approval(env: ToolEnv) -> None:
    held = _edit(env, SAM_DAY, "two", "2")

    assert held.startswith("Edit held") and "is in Sam's daily notes" in held
    assert "two" in (env.vault / SAM_DAY).read_text(encoding="utf-8")
    assert _edit(env, SAM_DAY, "two", "2", SAM_CALL).startswith("Done.")
    assert _edit(env, ALEX_DAY, "two", "2").startswith("Done.")


# A note that changes again right after it was written


def _changed_again(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    real = module.coordinated_write

    def write_and_touch(path: Path, text: str, expected: str | None) -> str:
        written = real(path, text, expected)
        path.write_text(path.read_text(encoding="utf-8") + "by a plugin\n", encoding="utf-8")
        return written

    monkeypatch.setattr(module, "coordinated_write", write_and_touch)


def test_an_append_that_was_written_is_not_reported_as_an_error(
    env: ToolEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error makes the chat try again, and then the line is in the note twice."""
    _changed_again(monkeypatch, write)

    answer = _run(env, "vault_append", {"path": "Notes/Plan.md", "text": "new line"})

    assert answer.startswith("Added.") and "changed again right after" in answer
    assert "by a plugin" in answer


def test_an_edit_that_was_written_keeps_its_edit_id(
    env: ToolEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _changed_again(monkeypatch, edit)

    answer = _edit(env, "Notes/Plan.md", "two", "2")

    assert answer.startswith("Done. edit_id: ") and "changed again right after" in answer


# The rule check on a long note


def _decide(note: str, old: str, new: str) -> edit.Decision:
    return edit.decide("Notes/Log.md", note, old, new, 0, False)


def test_a_small_edit_of_a_very_long_note_is_checked_quickly() -> None:
    note = "".join(f"line {n % 50}\n" for n in range(40_000)) + "the one place\n" + "same\n" * 10_000
    started = time.monotonic()

    decision = _decide(note, "the one place", "the other place")

    assert decision.allow and time.monotonic() - started < 2


def test_replacing_a_very_long_passage_is_held_quickly() -> None:
    old = "".join(f"line {n}\n" for n in range(20_000))
    started = time.monotonic()

    decision = _decide("start\n" + old + "end\n", old, old.replace("line", "row"))

    assert not decision.allow and "20000 lines" in decision.reason
    assert time.monotonic() - started < 2


def test_every_line_that_is_not_listed_as_changed_is_the_same() -> None:
    choose = random.Random(7)
    for _ in range(300):
        lines = [choose.choice("abcd") + "\n" for _ in range(choose.randint(1, 14))]
        first = choose.randint(0, len(lines) - 1)
        last = choose.randint(first, len(lines))
        new = [choose.choice("abcde") + "\n" for _ in range(choose.randint(0, 5))]
        after = [*lines[:first], *new, *lines[last:]]
        changed = edit.changed_blocks(lines, after)
        before_kept = [line for i, line in enumerate(lines) if not any(i in b for b, _ in changed)]
        after_kept = [line for i, line in enumerate(after) if not any(i in a for _, a in changed)]
        assert before_kept == after_kept


def test_a_wrong_path_does_not_point_to_the_other_persons_day(env: ToolEnv) -> None:
    name = SAM_DAY.rsplit("/", 1)[1]
    assert SAM_DAY not in _run(env, "vault_read", {"path": f"Daily/{name}"})
    assert SAM_DAY in _run(env, "vault_read", {"path": f"Daily/{name}"}, SAM_CALL)
