from __future__ import annotations

import hashlib
import os
import shutil
import unicodedata
from datetime import datetime
from pathlib import Path

import pytest

from src.brain.connector.vault.paths import PathRefused
from src.brain.connector.vault.read import (
    AS_TYPED,
    WORDS_IN_LINE,
    WORDS_IN_NOTE,
    Match,
    NoSuchFolder,
    NotDownloaded,
    _day,
    list_folder,
    read_note,
)
from src.brain.connector.vault.read import search as search_vault

FIXTURE = Path(__file__).parent.parent / "fixtures" / "connector_vault"
DAILY = "01 - Daily Notes/2026/10/2026-10-21.md"


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    root = tmp_path / "Vault"
    shutil.copytree(FIXTURE, root)
    return root


def search(
    vault: Path,
    query: str,
    folder: str | None = None,
    field: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[Match]:
    """Only the matches, for the tests that do not look at the count."""
    return search_vault(vault, query, folder, field, limit).matches


def _write(vault: Path, rel: str, text: str, changed: str = "2020-01-01") -> None:
    path = vault / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    moment = datetime.fromisoformat(f"{changed}T12:00:00").timestamp()
    os.utime(path, (moment, moment))


def test_search_finds_line_with_number(vault: Path) -> None:
    matches = search(vault, "dentist")
    assert Match(path=DAILY, line=7, text="- Call the dentist about the appointment.") in matches
    assert Match(path="Household.md", line=8, text="- Book dentist appointment") in matches


def test_search_case_insensitive_and_unicode(vault: Path) -> None:
    assert search(vault, "FÜHRERSCHEIN", folder="Notes")
    assert search(vault, "führerschein", folder="Notes")
    assert search(vault, "fuhrerschein") == []
    nfd = unicodedata.normalize("NFD", "führerschein")
    assert search(vault, nfd, folder="Notes")


def test_search_finds_note_stored_with_nfd_name_and_nfd_text(vault: Path) -> None:
    nfd_name = unicodedata.normalize("NFD", "Straße Übersicht.md")
    body = unicodedata.normalize("NFD", "Führerschein verlängern\n")
    (vault / "Notes" / nfd_name).write_text(body, encoding="utf-8")
    matches = search(vault, "führerschein verlängern")
    assert [(m.path, m.line) for m in matches] == [("Notes/Straße Übersicht.md", 1)]
    assert matches[0].path == unicodedata.normalize("NFC", matches[0].path)
    assert matches[0].text == unicodedata.normalize("NFC", matches[0].text)


def test_search_on_disk_name_is_used_when_names_are_not_normalised(
    vault: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nfd_name = unicodedata.normalize("NFD", "Straße Übersicht.md")
    (vault / "Notes" / nfd_name).write_text("Führerschein\n", encoding="utf-8")
    original = Path.read_bytes

    def exact_name_only(self: Path) -> bytes:
        if self.name not in os.listdir(self.parent):
            raise FileNotFoundError(self)
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", exact_name_only)
    paths = {m.path for m in search(vault, "führerschein", folder="Notes")}
    assert "Notes/Straße Übersicht.md" in paths


def test_search_frontmatter_field(vault: Path) -> None:
    matches = search(vault, "dentist", field=("status", "active"))
    assert {m.path for m in matches} == {"Household.md"}


def test_search_field_skips_broken_yaml(vault: Path) -> None:
    matches = search(vault, "appointment", field=("status", "active"))
    paths = {m.path for m in matches}
    assert "Household.md" in paths
    assert "Notes/Broken Frontmatter.md" not in paths


def test_search_field_survives_impossible_date(vault: Path) -> None:
    matches = search(vault, "hello", field=("status", "active"))
    assert matches == []
    matches = search(vault, "dentist", field=("status", "active"))
    assert {m.path for m in matches} == {"Household.md"}
    assert search(vault, "hello", folder="Notes")


def test_search_without_field_still_reads_broken_yaml_note(vault: Path) -> None:
    paths = {m.path for m in search(vault, "appointment", limit=500)}
    assert "Notes/Broken Frontmatter.md" in paths


def test_search_skips_hidden_dirs(vault: Path) -> None:
    paths = {m.path for m in search(vault, "appointment", limit=500)}
    assert "Archive/Old Plan.md" in paths
    assert not any(part.startswith(".") for p in paths for part in p.split("/"))


def test_search_skips_icloud_placeholders(vault: Path) -> None:
    assert search(vault, "placeholder") == []


def test_search_limit(vault: Path) -> None:
    assert len(search(vault, "appointment", limit=3)) == 3


def test_search_folder_restricts(vault: Path) -> None:
    paths = {m.path for m in search(vault, "appointment", folder="Archive")}
    assert paths == {"Archive/Old Plan.md"}


@pytest.mark.parametrize("folder", [".trash", "Notes/../.trash", ".obsidian", "Notes/../.claude"])
def test_search_named_dot_folder_returns_nothing(vault: Path, folder: str) -> None:
    assert search(vault, "appointment", folder=folder) == []


def test_search_empty_query_with_field_lists_matching_notes(vault: Path) -> None:
    matches = search(vault, "", field=("status", "active"))
    assert {m.path for m in matches} == {"Household.md"}
    life = next(m for m in matches if m.path == "Household.md")
    assert life == Match(path="Household.md", line=1, text="---")
    assert len(search(vault, "", field=("status", "active"), limit=1)) == 1


def test_search_empty_query_without_field_returns_nothing(vault: Path) -> None:
    assert search(vault, "") == []


def test_search_folder_outside_vault_refused(vault: Path) -> None:
    with pytest.raises(PathRefused):
        search(vault, "x", folder="../")


@pytest.mark.parametrize("folder", ["No Such Folder", "Notes/No Such Note.md"])
def test_search_says_when_the_folder_does_not_exist(vault: Path, folder: str) -> None:
    with pytest.raises(NoSuchFolder):
        search(vault, "appointment", folder=folder)


def test_search_in_a_note_finds_only_its_lines(vault: Path) -> None:
    matches = search(vault, "appointment", folder="Household.md")
    assert {m.path for m in matches} == {"Household.md"}


def test_search_in_a_hidden_note_returns_nothing(vault: Path) -> None:
    assert search(vault, "e", folder=".trash/Old.md") == []


def test_search_shows_the_newest_note_first(vault: Path) -> None:
    _write(vault, "A/2026-10-24.md", "zebra\n", changed="2026-12-24")
    _write(vault, "B/2026-12-16.md", "zebra\n")
    _write(vault, "C/2026-12-01 Call.md", "zebra\n")
    assert [m.path for m in search(vault, "zebra")] == [
        "B/2026-12-16.md",
        "C/2026-12-01 Call.md",
        "A/2026-10-24.md",
    ]


def test_search_dates_a_note_by_name_then_frontmatter_then_change_time(vault: Path) -> None:
    _write(vault, "N/5 changed.md", "zebra\n", changed="2026-12-05")
    _write(vault, "N/4 date.md", "---\ndate: 2026-12-04\n---\nzebra\n", changed="2026-12-20")
    _write(
        vault,
        "N/3 updated.md",
        "---\ndate: 2026-12-20\nupdated: '2026-12-03'\n---\nzebra\n",
        changed="2026-12-20",
    )
    _write(
        vault,
        "N/2 name 2026-12-02.md",
        "---\nupdated: 2026-12-20\n---\nzebra\n",
        changed="2026-12-20",
    )
    _write(vault, "N/1 time.md", "---\nupdated: 2026-12-01T09:30:00\n---\nzebra\n")
    assert [m.path[2] for m in search(vault, "zebra")] == ["5", "4", "3", "2", "1"]


@pytest.mark.parametrize("value", ["'{{date}}'", "soon", "2026-13-45", "[2026-12-20]", "20261220"])
def test_search_passes_over_a_frontmatter_date_it_cannot_read(vault: Path, value: str) -> None:
    _write(vault, "N/a.md", f"---\nupdated: {value}\n---\nzebra\n", changed="2026-12-01")
    _write(vault, "N/b.md", "zebra\n", changed="2026-12-02")
    assert [m.path for m in search(vault, "zebra")] == ["N/b.md", "N/a.md"]


def test_a_nested_frontmatter_value_is_never_written_out_to_find_a_date() -> None:
    class Nested(list[object]):
        """Stands for YAML aliases that grow without end once written out as text."""

        def __str__(self) -> str:
            raise AssertionError("written out")

    assert _day(Nested()) is None


@pytest.mark.parametrize("repeat", ["again: *one", "<<: *one", "<<: [*one, *one]"])
def test_search_does_not_parse_frontmatter_that_repeats_a_value_by_alias(
    vault: Path, repeat: str
) -> None:
    """Aliases and merge keys can make a short frontmatter enormous while it is parsed."""
    head = f"---\nstatus: striped\nupdated: 2026-12-20\nbase: &one {{a: 1}}\n{repeat}\n---\n"
    _write(vault, "N/a.md", head + "zebra\n", changed="2026-12-01")
    _write(vault, "N/b.md", "zebra\n", changed="2026-12-02")
    assert [m.path for m in search(vault, "zebra")] == ["N/b.md", "N/a.md"]
    assert search(vault, "zebra", field=("status", "striped")) == []


def test_search_passes_over_an_impossible_date_in_the_name(vault: Path) -> None:
    _write(vault, "N/2026-13-45.md", "zebra\n", changed="2026-12-01")
    _write(vault, "N/b.md", "zebra\n", changed="2026-12-02")
    assert [m.path for m in search(vault, "zebra")] == ["N/b.md", "N/2026-13-45.md"]


def test_search_dates_a_name_with_a_range_by_its_first_date(vault: Path) -> None:
    _write(vault, "N/A Plan 2026-11-10 to 2027-02-09.md", "zebra\n")
    _write(vault, "N/Call 2026-12-16.md", "zebra\n")
    assert [m.path for m in search(vault, "zebra")] == [
        "N/Call 2026-12-16.md",
        "N/A Plan 2026-11-10 to 2027-02-09.md",
    ]


def test_search_keeps_the_lines_of_a_note_together_and_in_order(vault: Path) -> None:
    _write(vault, "N/2026-12-01.md", "zebra a\nother\nzebra b\n")
    _write(vault, "N/2026-12-02.md", "zebra c\nzebra d\n")
    assert [(m.path, m.line) for m in search(vault, "zebra")] == [
        ("N/2026-12-02.md", 1),
        ("N/2026-12-02.md", 2),
        ("N/2026-12-01.md", 1),
        ("N/2026-12-01.md", 3),
    ]


def test_search_long_note_leaves_room_and_keeps_its_last_hits(vault: Path) -> None:
    _write(vault, "N/2026-12-20.md", "".join(f"zebra {n}\n" for n in range(1, 5001)))
    _write(vault, "N/2026-12-19.md", "zebra\nzebra\n")
    _write(vault, "N/2026-12-18.md", "zebra\n")
    result = search_vault(vault, "zebra", limit=10)
    assert [(m.path, m.line) for m in result.matches] == [
        *(("N/2026-12-20.md", line) for line in range(4994, 5001)),
        ("N/2026-12-19.md", 1),
        ("N/2026-12-19.md", 2),
        ("N/2026-12-18.md", 1),
    ]
    assert result.total == 5003


def test_search_gives_every_note_one_hit_before_any_gets_a_second(vault: Path) -> None:
    for day in range(1, 7):
        _write(vault, f"N/2026-12-0{day}.md", "zebra first\nzebra last\n")
    matches = search(vault, "zebra", limit=4)
    assert [(m.path, m.text) for m in matches] == [
        (f"N/2026-12-0{day}.md", "zebra last") for day in (6, 5, 4, 3)
    ]


def test_search_counts_the_hits_it_leaves_out(vault: Path) -> None:
    _write(vault, "N/2026-12-01.md", "zebra\n" * 7)
    assert search_vault(vault, "zebra", limit=3).total == 7
    assert search_vault(vault, "zebra", limit=7).total == 7
    assert search_vault(vault, "no such word").total == 0


def test_search_by_field_alone_lists_the_newest_note_first(vault: Path) -> None:
    for day in ("01", "03", "02"):
        _write(vault, f"N/2026-12-{day}.md", "---\nkind: stripe\n---\n")
    result = search_vault(vault, "", field=("kind", "stripe"), limit=2)
    assert [m.path for m in result.matches] == ["N/2026-12-03.md", "N/2026-12-02.md"]
    assert result.total == 3


def test_read_whole_note(vault: Path) -> None:
    result = read_note(vault, "Household.md")
    raw = (vault / "Household.md").read_bytes()
    assert result.path == "Household.md"
    assert result.text == raw.decode("utf-8")
    assert result.hash == hashlib.sha256(raw).hexdigest()
    assert result.total_lines == 8


def test_read_range_keeps_full_hash(vault: Path) -> None:
    result = read_note(vault, "Household.md", start=7, end=8)
    raw = (vault / "Household.md").read_bytes()
    assert result.text == "- Renew passport\n- Book dentist appointment\n"
    assert result.hash == hashlib.sha256(raw).hexdigest()
    assert result.total_lines == 8


def test_read_range_open_ended_and_clamped(vault: Path) -> None:
    assert read_note(vault, "Household.md", start=7).text == (
        "- Renew passport\n- Book dentist appointment\n"
    )
    assert read_note(vault, "Household.md", end=1).text == "---\n"
    assert (
        read_note(vault, "Household.md", start=8, end=500).text == "- Book dentist appointment\n"
    )
    assert read_note(vault, "Household.md", start=50).text == ""


@pytest.mark.parametrize(("start", "end"), [(0, None), (-1, None), (None, 0), (None, -1), (1, -2)])
def test_read_bad_range_raises(vault: Path, start: int | None, end: int | None) -> None:
    with pytest.raises(ValueError):
        read_note(vault, "Household.md", start=start, end=end)


def test_read_placeholder_raises_not_downloaded(vault: Path) -> None:
    with pytest.raises(NotDownloaded):
        read_note(vault, "Notes/Offloaded.md")


def test_read_missing_file_raises_file_not_found(vault: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_note(vault, "Notes/Nothing.md")


def test_read_outside_vault_refused(vault: Path) -> None:
    with pytest.raises(PathRefused):
        read_note(vault, "../secret.md")


def test_read_protected_file_is_allowed(vault: Path) -> None:
    (vault / "CLAUDE.md").write_text("rules\n", encoding="utf-8")
    assert read_note(vault, "CLAUDE.md").text == "rules\n"


def test_list_folder_sorted_hides_dotfiles(vault: Path) -> None:
    assert list_folder(vault) == [
        "01 - Daily Notes/",
        "11 - Templates/",
        "Archive/",
        "Household.md",
        "Notes/",
    ]
    names = list_folder(vault, "Notes")
    assert names == sorted(names)
    assert "Offloaded.md.icloud" not in names
    assert ".Offloaded.md.icloud" not in names
    assert "Führerschein.md" in names


def test_list_folder_outside_vault_refused(vault: Path) -> None:
    with pytest.raises(PathRefused):
        list_folder(vault, "..")


def test_list_folder_missing_raises(vault: Path) -> None:
    with pytest.raises(FileNotFoundError):
        list_folder(vault, "No Such Folder")


def test_read_hidden_file_refused(vault: Path) -> None:
    (vault / ".claude").mkdir(exist_ok=True)
    (vault / ".claude" / "settings.local.json").write_text("{}\n", encoding="utf-8")

    with pytest.raises(PathRefused, match="hidden files and folders cannot be read"):
        read_note(vault, ".claude/settings.local.json")


def test_list_hidden_folder_refused(vault: Path) -> None:
    (vault / ".obsidian").mkdir(exist_ok=True)

    with pytest.raises(PathRefused):
        list_folder(vault, ".obsidian")


def test_read_symlink_to_hidden_file_refused(vault: Path) -> None:
    (vault / ".hidden").mkdir()
    (vault / ".hidden" / "x.md").write_text("secret\n", encoding="utf-8")
    (vault / "Notes").mkdir(exist_ok=True)
    (vault / "Notes" / "link.md").symlink_to(vault / ".hidden" / "x.md")

    with pytest.raises(PathRefused):
        read_note(vault, "Notes/link.md")


def test_read_normal_note_still_works_after_hidden_check(vault: Path) -> None:
    assert read_note(vault, DAILY).text
    assert search(vault, "x", folder=".claude") == []


def test_read_under_the_limit_is_whole(vault: Path) -> None:
    text = "one\ntwo\nthree\n"
    (vault / "Short.md").write_text(text, encoding="utf-8")
    result = read_note(vault, "Short.md", max_chars=len(text))
    assert result.text == text
    assert result.cut_after is None
    assert not result.cut_in_line


def test_read_over_the_limit_is_cut_at_a_line_end_and_keeps_the_whole_hash(vault: Path) -> None:
    lines = [f"line {number}\n" for number in range(1, 101)]
    raw = "".join(lines).encode("utf-8")
    (vault / "Long.md").write_bytes(raw)
    limit = len("".join(lines[:40])) + 3
    result = read_note(vault, "Long.md", max_chars=limit)
    assert result.text == "".join(lines[:40])
    assert result.cut_after == 40
    assert not result.cut_in_line
    assert result.total_lines == 100
    assert result.hash == hashlib.sha256(raw).hexdigest()

    rest = read_note(vault, "Long.md", start=result.cut_after + 1, max_chars=len(raw))
    assert result.text + rest.text == raw.decode("utf-8")
    assert rest.cut_after is None
    assert rest.hash == result.hash


def test_read_of_a_range_over_the_limit_counts_lines_from_the_range_start(vault: Path) -> None:
    lines = [f"line {number}\n" for number in range(1, 101)]
    (vault / "Long.md").write_text("".join(lines), encoding="utf-8")
    result = read_note(vault, "Long.md", start=51, max_chars=len("".join(lines[50:60])))
    assert result.text == "".join(lines[50:60])
    assert result.cut_after == 60


def test_read_of_one_line_over_the_limit_returns_its_beginning(vault: Path) -> None:
    (vault / "Wide.md").write_text("x" * 50 + "\nnext\n", encoding="utf-8")
    result = read_note(vault, "Wide.md", max_chars=20)
    assert result.text == "x" * 20
    assert result.cut_after == 1
    assert result.cut_in_line


def test_search_finds_the_words_in_another_order_only_when_the_phrase_is_nowhere(
    vault: Path,
) -> None:
    _write(vault, "Notes/Order.md", "zebra stripes paint\n")
    _write(vault, "Notes/Phrase.md", "paint the zebra\n")

    other_order = search_vault(vault, "Paint ZEBRA")
    as_typed = search_vault(vault, "paint the zebra")

    assert other_order.found_by == WORDS_IN_LINE
    assert {m.path for m in other_order.matches} == {"Notes/Order.md", "Notes/Phrase.md"}
    assert as_typed.found_by == AS_TYPED
    assert [m.path for m in as_typed.matches] == ["Notes/Phrase.md"]


def test_search_finds_a_note_by_words_spread_over_its_lines_and_its_name(vault: Path) -> None:
    _write(vault, "Notes/Zebra Budget.md", "# Plan\n\nfirst paint\npaint and brushes\n")
    _write(vault, "Notes/Other.md", "paint\n")

    result = search_vault(vault, "zebra brushes paint")

    assert result.found_by == WORDS_IN_NOTE
    assert result.matches == [Match("Notes/Zebra Budget.md", 4, "paint and brushes")]


def test_search_finds_a_note_by_its_file_name(vault: Path) -> None:
    _write(vault, "Notes/Zebra Budget.md", "# Plan\n")

    assert search(vault, "zebra") == [Match("Notes/Zebra Budget.md", 1, "# Plan")]


@pytest.mark.parametrize(
    ("field", "value"), [("tags", "Zebra"), ("done", "true"), ("done", "True"), ("status", "open")]
)
def test_search_field_matches_lists_truth_values_and_any_case(
    vault: Path, field: str, value: str
) -> None:
    _write(vault, "Notes/F.md", "---\ntags: [paint, zebra]\ndone: true\nstatus: Open\n---\nx\n")
    _write(vault, "Notes/G.md", "---\ntags: [paint]\ndone: false\nstatus: closed\n---\nx\n")

    assert [m.path for m in search(vault, "", folder="Notes", field=(field, value))] == ["Notes/F.md"]
