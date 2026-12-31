"""mail_search lists the newest mail, not the mail that was filed last, and says when it cuts."""

import asyncio
import contextlib
import re

from src.brain.mcp.tools import icloud_read


class Archive:
    """UIDs in the order of archiving; the oldest mail was archived last."""

    def __init__(self, days: dict[int, str]):
        self.days = days
        self.fetched: list[str] = []

    def select(self, _mailbox, readonly=False):
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(b"%d" % uid for uid in self.days)]
        uids, what = args
        if what == "(INTERNALDATE)":
            self.fetched.append(uids)
            return "OK", [
                f'{n} (UID {uid} INTERNALDATE "{self.days[int(uid)]} 10:00:00 +0000")'.encode()
                for n, uid in enumerate(uids.split(","), 1)
            ]
        headers = f"From: a@example.com\r\nSubject: mail {uids}\r\nDate: {self.days[int(uids)]}\r\n\r\n"
        return "OK", [(b"1 (BODY[HEADER.FIELDS (FROM SUBJECT DATE)] {1}", headers.encode()), b")"]


def _search(monkeypatch, mailbox, **args):
    @contextlib.contextmanager
    def session(_provider):
        yield mailbox

    monkeypatch.setattr(icloud_read, "_session_for", session)
    answer = asyncio.run(icloud_read.mail_search({"mailbox": "Archive", **args}))
    return answer["content"][0]["text"].splitlines()


def test_the_newest_mail_is_listed_even_when_older_mail_was_archived_later(monkeypatch):
    archive = Archive({1: "30-Dec-2026", 2: "02-Jan-2026", 3: "03-Jan-2026", 4: "29-Dec-2026"})

    lines = _search(monkeypatch, archive, limit=2)

    assert lines[0] == (
        "NOTE: showing the newest 2 of 4 matching messages in Archive; "
        "narrow the search to see others."
    )
    assert [re.match(r"uid=(\d+)", line).group(1) for line in lines[1:]] == ["1", "4"]


def test_a_full_list_is_sorted_by_date_and_has_no_note(monkeypatch):
    archive = Archive({1: "30-Dec-2026", 2: "02-Jan-2026", 3: "31-Dec-2026"})

    lines = _search(monkeypatch, archive)

    assert [line.split(" | ")[0] for line in lines] == ["uid=3", "uid=1", "uid=2"]


def test_dates_of_many_hits_are_read_in_bounded_steps(monkeypatch):
    archive = Archive({uid: "30-Dec-2026" for uid in range(1, 2602)})

    lines = _search(monkeypatch, archive, limit=1)

    assert "newest 1 of 2601" in lines[0]
    assert lines[1].startswith("uid=2601 ")
    assert [len(step.split(",")) for step in archive.fetched] == [500] * 4
