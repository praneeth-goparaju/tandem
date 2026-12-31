"""The people file and the voice file: never overwritten blindly, never half updated, never with a bad date."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import re
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setenv("OCCASIONS_DIR", str(tmp_path / "occasions"))
    monkeypatch.setenv("VAULT_PATH", str(tmp_path / "vault"))
    import src.orchestrator.config as cfg

    importlib.reload(cfg)
    import src.brain.occasions.store as module

    importlib.reload(module)
    (tmp_path / "vault").mkdir()
    yield module
    monkeypatch.undo()
    importlib.reload(cfg)


def _reply(call):
    from src.brain.mcp.caller_context import ToolCaller, caller_scope

    with caller_scope(ToolCaller(agent="humans", area="humans", is_reply=True)):
        return asyncio.run(call)


def _text(result) -> str:
    return result["content"][0]["text"]


def _people_file() -> Path:
    from src.orchestrator import config

    return config.OCCASIONS_PEOPLE


def _roster(store, *names: str) -> None:
    for name in names:
        store.add_person(name, in_scope=True)


@pytest.mark.parametrize("damage", [
    "    notes: met at: the office: today\n",
    "- just a list\n",
    "\x00\x01\n",
])
def test_a_people_file_that_cannot_be_read_is_an_error_and_is_never_overwritten(store, damage):
    _roster(store, "Anna", "Bela", "Chris")
    path = _people_file()
    broken = damage if damage.startswith("-") else path.read_text() + damage
    path.write_text(broken)

    with pytest.raises(store.OccasionsFileError, match=r"people\.yaml"):
        store.load_people()
    for change in (
        lambda: store.add_person("Eva"),
        lambda: store.update_person("anna", tier="inner"),
        lambda: store.set_occasion("anna", "birthday", date="--03-03"),
        lambda: store.stamp_reminded("anna", "birthday", 2026),
        lambda: store.bump_last_interaction("anna"),
    ):
        with pytest.raises(store.OccasionsFileError):
            change()
    assert path.read_text() == broken


def test_a_people_file_with_a_wrong_field_is_an_error_and_is_never_overwritten(store):
    _people_file().parent.mkdir(parents=True)
    _people_file().write_text("people:\n- id: anna\n  name: Anna\n  tier: best\n")
    with pytest.raises(store.OccasionsFileError, match="tier"):
        store.add_person("Eva")
    assert "best" in _people_file().read_text()


def test_the_owner_is_told_which_file_to_repair(store):
    from src.brain.mcp.tools.humans import humans_add_person, humans_find

    _roster(store, "Anna")
    _people_file().write_text("{ this: is: not: valid: yaml")
    for result in (_reply(humans_find({"query": "anna"})), _reply(humans_add_person({"name": "Eva"}))):
        assert result.get("is_error") is True
        assert "people.yaml" in _text(result) and "nothing was changed" in _text(result).lower()


def test_an_unreadable_voice_file_keeps_what_was_learned(store):
    from src.brain.occasions import learning
    from src.orchestrator import config

    importlib.reload(learning)
    config.OCCASIONS_VOICE.parent.mkdir(parents=True, exist_ok=True)
    config.OCCASIONS_VOICE.write_text("profile: {tone: warm: and: short")
    with pytest.raises(store.OccasionsFileError, match=r"voice\.yaml"):
        learning.record_edit("one two three four five", "one two")
    assert "warm" in config.OCCASIONS_VOICE.read_text()


def test_the_version_before_the_last_change_is_kept(store):
    _roster(store, "Anna")
    before = _people_file().read_text()
    store.add_person("Bela")
    kept = _people_file().with_name("people.previous.yaml")
    assert kept.read_text() == before
    assert os.stat(kept).st_mode & 0o077 == 0


_ADD_ONE = """
import sys, time
from pathlib import Path
from src.brain.occasions import store
name, folder = sys.argv[1], Path(sys.argv[2])
(folder / f"ready-{name}").touch()
while not (folder / "go").exists():
    time.sleep(0.002)
for turn in range(5):
    store.add_person(f"{name} {turn}")
"""


def test_changes_made_by_several_processes_at_once_are_all_kept(store, tmp_path):
    from src.orchestrator import config

    env = {**os.environ, "OCCASIONS_DIR": str(config.OCCASIONS_DIR), "PYTHONPATH": str(REPO)}
    names = [f"Person{index}" for index in range(5)]
    running = [
        subprocess.Popen([sys.executable, "-c", _ADD_ONE, name, str(tmp_path)], cwd=REPO, env=env)
        for name in names
    ]
    try:
        for _ in range(3000):
            if len(list(tmp_path.glob("ready-*"))) == len(names):
                break
            asyncio.run(asyncio.sleep(0.01))
        (tmp_path / "go").touch()
        assert [process.wait(timeout=60) for process in running] == [0] * len(names)
    finally:
        for process in running:
            process.kill()
    assert len(store.load_people().people) == 25


@pytest.mark.parametrize("bad", ["March 3", "03-15", "1990-3-5", "--13-03", "--02-30", "1990-02-29", "2026-04-31"])
def test_a_date_that_is_not_a_real_day_is_refused_and_nothing_is_saved(store, bad):
    from src.brain.mcp.tools.humans import humans_set_occasion

    _roster(store, "Anna")
    result = _reply(humans_set_occasion({"person_id": "anna", "occasion": "birthday", "date": bad}))
    assert result.get("is_error") is True
    assert "YYYY-MM-DD" in _text(result) and "--MM-DD" in _text(result)
    assert store.people_by_id()["anna"].occasions.birthday.date is None


@pytest.mark.parametrize("good", ["--02-29", "1992-02-29", "--12-31", "1990-03-05"])
def test_a_real_day_is_saved_including_29_february(store, good):
    from src.brain.mcp.tools.humans import humans_set_occasion

    _roster(store, "Anna")
    assert "is_error" not in _reply(humans_set_occasion({"person_id": "anna", "occasion": "birthday", "date": good}))
    assert store.people_by_id()["anna"].occasions.birthday.date == good


def test_a_festival_that_is_not_in_the_list_is_refused_with_the_known_ones(store):
    from src.brain.mcp.tools.humans import humans_set_occasion
    from src.orchestrator import config

    _roster(store, "Anna")
    config.OCCASIONS_FESTIVALS.write_text("festivals:\n  diwali: {label: Diwali, dates: {'2026': '2026-11-08'}}\n")
    result = _reply(humans_set_occasion({"person_id": "anna", "occasion": "divali"}))
    assert result.get("is_error") is True and "diwali" in _text(result)
    assert store.people_by_id()["anna"].occasions.festivals == []
    assert "is_error" not in _reply(humans_set_occasion({"person_id": "anna", "occasion": "diwali"}))
    assert store.people_by_id()["anna"].occasions.festivals == ["diwali"]


def test_a_festival_that_left_the_list_can_still_be_removed_from_a_person(store):
    _roster(store, "Anna")
    path = _people_file()
    path.write_text(path.read_text().replace("festivals: []", "festivals: [holi]"))
    assert store.set_occasion("anna", "holi", enabled=False).occasions.festivals == []


def test_one_bad_date_in_the_file_does_not_hide_everyone_elses_birthday(store, monkeypatch):
    from src.brain.mcp.tools.occasions import occasions_scan

    _roster(store, "Anna", "Bela", "Chris")
    monkeypatch.setattr(store, "local_date", lambda *_: date(2026, 3, 1))
    store.set_occasion("bela", "birthday", date="--03-03")
    store.set_occasion("anna", "birthday", date="--03-04")
    store.set_occasion("chris", "anniversary", date="--03-04")
    path = _people_file()
    text = path.read_text().replace("--03-04", "--13-03", 1)
    path.write_text(text[::-1].replace("--03-04"[::-1], "March 4"[::-1], 1)[::-1])

    data = json.loads(_text(_reply(occasions_scan({"days": 7}))))
    assert [hit["person_id"] for hit in data["occasions"]] == ["bela"]
    problems = " | ".join(data["problems"])
    assert "Anna" in problems and "--13-03" in problems
    assert "Chris" in problems and "March 4" in problems


def test_two_people_with_the_same_name_get_a_note_each(store, tmp_path):
    from src.brain.occasions import diary

    importlib.reload(diary)
    first, second = store.add_person("Ravi Kumar"), store.add_person("ravi kumar")
    diary.append_entry(first.id, "lost his job", section="Open threads")
    diary.append_entry(second.id, "has a new dog", section="Open threads")

    assert store.dossier_path(second) == "12 - People/ravi kumar (2).md"
    assert "new dog" not in (tmp_path / "vault" / store.dossier_path(first)).read_text()
    assert {(t["person_id"], t["thread"].split(" — ")[1]) for t in diary.list_open_threads()} == {
        (first.id, "lost his job"), (second.id, "has a new dog"),
    }


def test_people_who_already_share_a_note_are_named_and_nothing_more_is_written_to_it(store, tmp_path):
    from src.brain.mcp.tools.humans import humans_log, humans_read
    from src.brain.mcp.tools.occasions import occasions_get_dossier
    from src.brain.occasions import diary
    from src.brain.occasions.models import PeopleFile, Person

    importlib.reload(diary)
    store.save_people(PeopleFile(people=[Person(id="ravi", name="Ravi"), Person(id="ravi-2", name="Ravi")]))
    note = tmp_path / "vault" / "12 - People" / "Ravi.md"
    note.parent.mkdir()
    note.write_text("# Ravi\n")

    refused = _reply(humans_log({"person_id": "ravi", "note": "private"}))
    assert refused.get("is_error") is True and "ravi-2" in _text(refused) and "dossier" in _text(refused)
    assert note.read_text() == "# Ravi\n"
    for read in (humans_read, occasions_get_dossier):
        assert "ravi-2" in _text(_reply(read({"person_id": "ravi"})))


def test_an_evening_meeting_west_of_utc_belongs_to_the_local_day(store, monkeypatch):
    from src.brain.mcp.tools import _icloud
    from src.brain.occasions import calendar_people

    importlib.reload(calendar_people)
    from src.orchestrator import config

    monkeypatch.setattr(config, "TIMEZONE", "America/Los_Angeles")
    morning = datetime(2026, 6, 18, 15, 0, tzinfo=UTC)
    local_date = store.local_date
    monkeypatch.setattr(calendar_people.store, "local_date", lambda *_: local_date(morning))
    windows: list[tuple[datetime, datetime]] = []
    calendar = SimpleNamespace(search=lambda start, end, **_kw: windows.append((start, end)) or [])
    client = SimpleNamespace(principal=lambda: SimpleNamespace(calendars=lambda: [calendar]))
    monkeypatch.setattr(_icloud, "caldav_client", lambda: client)

    for scope in ("today", "tomorrow", "yesterday"):
        calendar_people.meetings(scope)
    dinner = datetime(2026, 6, 19, 1, 0, tzinfo=UTC)
    today, tomorrow, yesterday = windows
    assert today == (datetime(2026, 6, 18, 7, tzinfo=UTC), datetime(2026, 6, 19, 7, tzinfo=UTC))
    assert today[0] <= dinner < today[1]
    assert tomorrow[0] == today[1] and yesterday[1] == today[0]


def test_the_diary_never_takes_the_utc_date_or_the_computers_date_for_today():
    sources = [
        *(REPO / "src/brain/occasions").glob("*.py"),
        REPO / "src/brain/mcp/tools/humans.py",
        REPO / "src/brain/mcp/tools/occasions.py",
    ]
    wrong = re.compile(r"now\(UTC\)\.date\(\)|date\.today\(\)|now\(\)\.date\(\)")
    assert [path.name for path in sources if wrong.search(path.read_text())] == []
