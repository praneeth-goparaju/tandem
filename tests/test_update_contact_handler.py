from __future__ import annotations

import vobject

from src.brain.actions.handlers.update_contact import _patch_vcard

_BASE_VCARD = """BEGIN:VCARD
VERSION:3.0
UID:UID-X
FN:Jane Doe
N:Doe;Jane;;;
EMAIL:jane@example.com
TEL:+10000000000
NOTE:initial
END:VCARD
"""


def _load() -> vobject.base.Component:
    return vobject.readOne(_BASE_VCARD)


def test_set_emails_replaces_existing() -> None:
    v = _load()
    _patch_vcard(v, {"set_emails": ["new1@example.org", "new2@example.org"]})
    emails = [e.value for e in v.email_list]
    assert emails == ["new1@example.org", "new2@example.org"]


def test_add_emails_appends_only() -> None:
    v = _load()
    _patch_vcard(v, {"add_emails": ["extra@example.org"]})
    emails = [e.value for e in v.email_list]
    assert emails == ["jane@example.com", "extra@example.org"]


def test_set_tels_replaces_existing() -> None:
    v = _load()
    _patch_vcard(v, {"set_tels": ["+12222222222"]})
    tels = [t.value for t in v.tel_list]
    assert tels == ["+12222222222"]


def test_note_append_joins_with_newline() -> None:
    v = _load()
    _patch_vcard(v, {"note_append": "second"})
    assert v.note.value == "initial\nsecond"


def test_note_replace_overwrites_existing() -> None:
    v = _load()
    _patch_vcard(v, {"note": "rewritten"})
    assert v.note.value == "rewritten"


def test_full_name_replace() -> None:
    v = _load()
    _patch_vcard(v, {"full_name": "Jane Smith"})
    assert v.fn.value == "Jane Smith"


def test_org_added_when_missing() -> None:
    v = _load()
    _patch_vcard(v, {"org": "Acme"})
    org_val = v.org.value
    org_str = org_val[0] if isinstance(org_val, list) else org_val
    assert org_str == "Acme"


def test_punctuation_and_line_breaks_are_escaped_once() -> None:
    v = _load()
    _patch_vcard(v, {"org": "X, Y; Z", "title": "Boss, big", "note": "one\ntwo"})

    again = vobject.readOne(v.serialize())

    assert again.org.value == ["X, Y; Z"]
    assert again.title.value == "Boss, big"
    assert again.note.value == "one\ntwo"


_FULL_VCARD = _BASE_VCARD.replace("N:Doe;Jane;;;", "N:Doe;Jane;Maria;Dr.;Jr.")


def test_a_new_first_name_keeps_the_other_parts_of_the_name() -> None:
    v = vobject.readOne(_FULL_VCARD)
    _patch_vcard(v, {"given_name": "Janet"})
    name = vobject.readOne(v.serialize()).n.value
    assert (name.family, name.given, name.additional, name.prefix, name.suffix) == (
        "Doe", "Janet", "Maria", "Dr.", "Jr.",
    )


def test_a_second_try_after_a_lost_answer_adds_nothing_twice() -> None:
    v = _load()
    change = {
        "add_emails": ["extra@example.org"],
        "add_tels": ["+49 170 1234567"],
        "note_append": "Met at the fair, wants a call\nnext week",
    }
    _patch_vcard(v, change)
    again = vobject.readOne(v.serialize())
    _patch_vcard(again, change)

    assert [e.value for e in again.email_list] == ["jane@example.com", "extra@example.org"]
    assert [t.value for t in again.tel_list] == ["+10000000000", "+49 170 1234567"]
    assert again.note.value == "initial\nMet at the fair, wants a call\nnext week"


def test_an_address_or_number_written_differently_is_the_same() -> None:
    v = _load()
    _patch_vcard(v, {"add_emails": ["Jane@Example.com"], "add_tels": ["+1 (000) 000-0000"]})
    assert len(v.email_list) == len(v.tel_list) == 1
