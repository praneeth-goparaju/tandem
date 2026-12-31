from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ValidationError

from src.brain.atomic_io import atomic_write_text, exclusive_lock, read_regular_text
from src.brain.occasions.models import (
    FestivalsFile,
    PeopleFile,
    Person,
    Tier,
    VoiceFile,
)
from src.orchestrator import config

DOSSIER_DIR = "12 - People"


class OccasionsFileError(ValueError):
    """A file that exists but cannot be read. Never treat it as empty: the next save would erase it."""


def _load[File: BaseModel](path: Path, model: type[File]) -> File:
    try:
        return model.model_validate(yaml.safe_load(read_regular_text(path)) or {})
    except FileNotFoundError:
        return model()
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as exc:
        reason = " ".join(str(exc).split())[:300]
        raise OccasionsFileError(
            f"{path.name} cannot be read, so nothing was changed. Repair the file first: {reason}"
        ) from exc


def _save(path: Path, model: BaseModel) -> None:
    """Write the file, and keep the version before it as ``<name>.previous.yaml``."""
    try:
        before = read_regular_text(path)
    except FileNotFoundError:
        before = None
    if before is not None:
        atomic_write_text(
            path.with_name(f"{path.stem}.previous{path.suffix}"), before,
            mode=0o600, preserve_existing_mode=False,
        )
    atomic_write_text(path, yaml.safe_dump(model.model_dump(mode="json"), sort_keys=False, allow_unicode=True))


def load_people() -> PeopleFile:
    return _load(config.OCCASIONS_PEOPLE, PeopleFile)


def save_people(people: PeopleFile) -> None:
    _save(config.OCCASIONS_PEOPLE, people)


@contextmanager
def _people_to_change() -> Iterator[PeopleFile]:
    """The people file, held until the caller has changed and saved it.

    Tool calls and scheduled runs are separate processes; without the lock the
    one that saves last erases what the other one saved.
    """
    with exclusive_lock(config.OCCASIONS_PEOPLE):
        yield load_people()


def load_festivals() -> FestivalsFile:
    return _load(config.OCCASIONS_FESTIVALS, FestivalsFile)


def load_voice() -> VoiceFile:
    return _load(config.OCCASIONS_VOICE, VoiceFile)


def save_voice(voice: VoiceFile) -> None:
    _save(config.OCCASIONS_VOICE, voice)


@contextmanager
def voice_to_change() -> Iterator[VoiceFile]:
    with exclusive_lock(config.OCCASIONS_VOICE):
        yield load_voice()


def people_by_id() -> dict[str, Person]:
    return {p.id: p for p in load_people().people}


def local_date(instant: datetime | None = None) -> date:
    value = instant or datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(ZoneInfo(config.TIMEZONE)).date()


def reminder_identity_status(
    person_id: str,
    occasion: str,
    year: int,
    *,
    created_on: date,
    executing_on: date,
) -> Literal["due", "already_reminded", "invalid", "stale"]:
    from src.brain.occasions.occasion_guard import window_hits

    person = people_by_id().get(person_id)
    if person is None:
        return "invalid"
    festivals = load_festivals().festivals
    hit = next((
        item
        for item in window_hits([person], festivals, created_on, days=1)
        if item["person_id"] == person_id
        and item["occasion"] == occasion
        and int(item["date"][:4]) == year
    ), None)
    if hit is None:
        return "invalid"
    if occasion_key(occasion, year) in person.last_reminded:
        return "already_reminded"
    return "stale" if date.fromisoformat(hit["date"]) < executing_on else "due"


def dossier_path(person: Person) -> str:
    if person.dossier:
        return person.dossier
    safe = (person.name or person.id or "person").replace("/", "-").replace("\\", "-").strip()
    return f"{DOSSIER_DIR}/{safe}.md"


def sharing_note(person: Person) -> list[str]:
    """Ids of the other people whose diary note is the same file as this person's."""
    note = dossier_path(person).casefold()
    return [p.id for p in load_people().people if p.id != person.id and dossier_path(p).casefold() == note]


def occasion_key(occasion: str, year: int) -> str:
    return f"{occasion}:{year}"


def already_reminded(person_id: str, occasion: str, year: int) -> bool:
    p = people_by_id().get(person_id)
    return bool(p and occasion_key(occasion, year) in p.last_reminded)


def stamp_reminded(person_id: str, occasion: str, year: int, ts: str | None = None) -> bool:
    """Record a Slack reminder so the scheduled pass does not repeat it.

    Returns ``False`` when the person no longer exists, allowing the tool layer
    to surface stale ids instead of claiming a reminder was recorded.
    """
    with _people_to_change() as pf:
        for p in pf.people:
            if p.id == person_id:
                p.last_reminded[occasion_key(occasion, year)] = ts or datetime.now(UTC).isoformat()
                save_people(pf)
                return True
    return False


TIER_CADENCE = {"inner": "monthly", "close": "quarterly", "extended": None}
CADENCE_DAYS = {
    "weekly": 7, "fortnightly": 14, "monthly": 30,
    "quarterly": 91, "biannual": 182, "yearly": 365,
}


def effective_cadence(person: Person) -> str | None:
    if person.cadence is not None:
        return person.cadence or None
    return TIER_CADENCE.get(person.tier)


def _slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-") or "person"


def add_person(name: str, *, e164: str | None = None, tier: Tier = "close",
               in_scope: bool = False) -> Person:
    with _people_to_change() as pf:
        ids = {p.id for p in pf.people}
        base = _slugify(name)
        pid, n = base, 2
        while pid in ids:
            pid = f"{base}-{n}"
            n += 1
        person = Person(id=pid, name=name, e164=e164, tier=tier, in_scope=in_scope)
        taken = {dossier_path(p).casefold() for p in pf.people}
        default = dossier_path(person)
        note, n = default, 2
        while note.casefold() in taken:
            note = f"{default.removesuffix('.md')} ({n}).md"
            n += 1
        if note != default:
            person.dossier = note
        pf.people.append(person)
        save_people(pf)
        return person


def update_person(person_id: str, **fields) -> Person | None:
    with _people_to_change() as pf:
        for p in pf.people:
            if p.id == person_id:
                for k, v in fields.items():
                    if v is not None and hasattr(p, k):
                        setattr(p, k, v)
                save_people(pf)
                return p
    return None


def _check_occasion(occasion: str, day: str | None, enabled: bool | None) -> None:
    from src.brain.occasions.occasion_guard import is_real_day

    if occasion in ("birthday", "anniversary"):
        if day and not is_real_day(day):
            raise ValueError(
                f"{day!r} is not a real day. Use YYYY-MM-DD, or --MM-DD when the year is unknown. Nothing was changed."
            )
    elif enabled is not False:
        known = sorted(load_festivals().festivals)
        if occasion not in known:
            raise ValueError(
                f"{occasion!r} is not a festival in {config.OCCASIONS_FESTIVALS.name}, so no reminder would ever come. "
                f"Known festivals: {', '.join(known) or 'none'}. Nothing was changed."
            )


def set_occasion(person_id: str, occasion: str, *, date: str | None = None,
                 enabled: bool | None = None) -> Person | None:
    """Set an occasion for a person. 'birthday'/'anniversary' set date + enabled
    (a date implies enabled); any other value is treated as a festival id to add
    (enabled=False removes it). Returns the person, or None if not found.

    Raises ValueError for a date that is not a real day and for a festival that
    is not in festivals.yaml, because neither would ever lead to a reminder."""
    _check_occasion(occasion, date, enabled)
    with _people_to_change() as pf:
        for p in pf.people:
            if p.id != person_id:
                continue
            if occasion in ("birthday", "anniversary"):
                flag = getattr(p.occasions, occasion)
                if date is not None:
                    flag.date = date or None
                if enabled is not None:
                    flag.enabled = enabled
                elif date:
                    flag.enabled = True
            else:
                fests = set(p.occasions.festivals)
                fests.discard(occasion) if enabled is False else fests.add(occasion)
                p.occasions.festivals = sorted(fests)
            save_people(pf)
            return p
    return None


def bump_last_interaction(person_id: str, when: str | None = None) -> None:
    with _people_to_change() as pf:
        for p in pf.people:
            if p.id == person_id:
                p.last_interaction = when or local_date().isoformat()
                save_people(pf)
                return


def stay_in_touch_due(today: date) -> list[dict]:
    """People overdue for contact: cadence set, a last_interaction baseline
    exists, and more than the cadence window has passed. People with no logged
    interaction yet are NOT nudged (no baseline → not 'going cold'), which keeps
    a freshly-imported roster from flooding you on day one. Soonest-overdue last."""
    out: list[dict] = []
    for p in load_people().people:
        cad = effective_cadence(p)
        if not cad or cad not in CADENCE_DAYS or not p.last_interaction:
            continue
        try:
            last = date.fromisoformat(p.last_interaction)
        except ValueError:
            continue
        days = (today - last).days
        if days > CADENCE_DAYS[cad]:
            out.append({
                "person_id": p.id, "name": p.name, "tier": p.tier,
                "cadence": cad, "last_interaction": p.last_interaction, "days_since": days,
            })
    return sorted(out, key=lambda x: -x["days_since"])
