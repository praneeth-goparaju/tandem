"""A server that drops the connection is one warning, not a crashed check."""

from __future__ import annotations

import http.client
import imaplib
from pathlib import Path

import pytest

from src.brain.doctor import checks


@pytest.fixture(autouse=True)
def _accounts(monkeypatch):
    monkeypatch.setattr(checks, "_icloud_creds", lambda: ("me@example.test", "app-password"))
    monkeypatch.setenv("GMAIL_ADDRESS", "me@example.test")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "app-password")


@pytest.mark.parametrize("name", ["check_icloud_imap_reachable", "check_gmail_imap_reachable"])
def test_a_mail_server_that_says_goodbye(monkeypatch, name) -> None:
    def goodbye(*_args, **_kwargs):
        raise imaplib.IMAP4.abort("BYE try later")

    monkeypatch.setattr(checks, "open_imap", goodbye)
    [issue] = getattr(checks, name)(None, Path("."))
    assert "unreachable" in issue.message


@pytest.mark.parametrize("name", ["check_icloud_carddav_reachable", "check_icloud_caldav_reachable"])
def test_a_contacts_or_calendar_server_that_hangs_up(monkeypatch, name) -> None:
    def hang_up(*_args, **_kwargs):
        raise http.client.BadStatusLine("no answer")

    monkeypatch.setattr(http.client.HTTPSConnection, "request", hang_up)
    [issue] = getattr(checks, name)(None, Path("."))
    assert "unreachable" in issue.message
