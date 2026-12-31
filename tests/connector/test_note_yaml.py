"""Frontmatter that would grow without limit, and values nobody expects, in every note reader."""

from __future__ import annotations

import ast
from pathlib import Path

from src.brain.connector.vault import read
from src.brain.connector.vault.edit import apply_edit
from src.brain.connector.vault.undo_store import UndoStore

SOURCE = Path(__file__).resolve().parents[2] / "src" / "brain" / "connector"


def _bomb(levels: int = 6) -> str:
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x, x]"]
    for level in range(1, levels):
        inside = ", ".join([f"*a{level - 1}"] * 10)
        lines.append(f"a{level}: &a{level} [{inside}]")
    return "\n".join([*lines, f"status: *a{levels - 1}"])


def _note(vault: Path, rel: str, text: str) -> None:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_an_edit_in_an_open_item_does_not_unfold_aliases(tmp_path: Path) -> None:
    text = f"---\ntype: action\n{_bomb()}\nupdated: 2026-12-01\n---\n# X\n"
    _note(tmp_path, "Actions/A.md", text)
    digest = read.read_note(tmp_path, "Actions/A.md").hash

    result = apply_edit(
        tmp_path,
        UndoStore(tmp_path / "undo.db"),
        "Actions/A.md",
        "updated: 2026-12-01",
        "updated: 2026-12-02",
        digest,
        "note the new date",
        False,
    )

    assert result.status == "held"


def test_notes_are_parsed_only_with_the_loader_that_refuses_aliases() -> None:
    """A note is text a chat can write, so no reader may use PyYAML's own loaders on one."""
    found = []
    for path in sorted((SOURCE / "vault").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "yaml"
                and node.attr in ("safe_load", "load", "full_load", "unsafe_load", "safe_load_all")
                and path.name != "note_yaml.py"
            ):
                found.append(f"{path.name}:{node.lineno}")
    assert found == []


# What a search could not read


def test_a_search_counts_the_notes_it_could_not_read(tmp_path: Path) -> None:
    _note(tmp_path, "Notes/Here.md", "the contract\n")
    _note(tmp_path, "Notes/.Contract 2026.md.icloud", "")
    _note(tmp_path, "Other/.Else.md.icloud", "")
    _note(tmp_path, ".trash/.Old.md.icloud", "")
    locked = tmp_path / "Notes" / "Locked.md"
    locked.write_text("the contract\n", encoding="utf-8")
    locked.chmod(0)
    try:
        assert read.search(tmp_path, "contract").not_read == 3
        assert read.search(tmp_path, "contract", folder="Notes").not_read == 2
        assert read.search(tmp_path, "contract", folder="Notes/Here.md").not_read == 0
    finally:
        locked.chmod(0o600)


def test_a_search_for_a_field_does_not_unfold_aliases(tmp_path: Path) -> None:
    _note(tmp_path, "Notes/planted.md", f"---\n{_bomb(9)}\n---\nText\n")
    _note(tmp_path, "Notes/real.md", "---\nstatus: open\n---\nText\n")

    found = read.search(tmp_path, "", None, ("status", "open"))

    assert [match.path for match in found.matches] == ["Notes/real.md"]
