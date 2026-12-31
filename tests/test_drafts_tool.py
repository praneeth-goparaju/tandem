from __future__ import annotations

import asyncio

import yaml


def _path(result, vault):
    return vault / result["content"][0]["text"].removeprefix("Draft created: ")


def test_draft_frontmatter_quotes_untrusted_scalars(isolated_vault) -> None:
    from src.brain.mcp.tools.drafts import create_draft

    title = "Hello\nstatus: sent\n---"
    result = asyncio.run(create_draft({
        "kind": "message",
        "title": title,
        "recipient": "person\nstatus: sent",
        "body": "Review me",
    }))
    text = _path(result, isolated_vault).read_text()
    metadata = yaml.safe_load(text.removeprefix("---\n").split("\n---\n", 1)[0])
    assert metadata["title"] == title
    assert metadata["status"] == "pending"


def test_a_message_is_sent_to_its_recipient_and_without_the_notes_for_the_reviewer(
    isolated_vault, monkeypatch,
) -> None:
    from src.brain.actions.handlers._draft_io import snapshot_draft
    from src.brain.actions.handlers.send_draft import execute
    from src.brain.mcp.tools.drafts import create_draft

    sent = {}

    class Notifier:
        async def send(self, body, **kwargs):
            sent.update(body=body, area=kwargs["area"])
            return {"status": "sent", "id": "1"}

    monkeypatch.setattr("src.brain.mcp._common.notifier", Notifier)
    path = _path(asyncio.run(create_draft({
        "kind": "message", "title": "Grüße an José", "recipient": "career",
        "body": "Hello", "context": "Written because\nthe reply is late.",
    })), isolated_vault)
    assert path.name.endswith("-message-gruesse-an-jose.md")
    relative, snapshot = snapshot_draft(isolated_vault, path.relative_to(isolated_vault))
    assert (snapshot["draft_title"], snapshot["draft_recipient"]) == ("Grüße an José", "career")
    result = asyncio.run(execute({"draft_path": relative, **snapshot, "_action_id": "a-1"}))
    assert result["ok"], result
    assert sent == {"body": "Hello\n", "area": "career"}


def test_every_line_of_the_context_is_quoted(isolated_vault) -> None:
    from src.brain.mcp.tools.drafts import create_draft

    text = _path(asyncio.run(create_draft({
        "kind": "email", "title": "Offer", "recipient": "Jo", "body": "Hello", "context": "One\nTwo",
    })), isolated_vault).read_text()
    assert text.endswith("# Offer\n\n**To:** Jo\n\n> One\n> Two\n\nHello\n")


def test_same_draft_title_never_overwrites_existing_file(isolated_vault) -> None:
    from src.brain.mcp.tools.drafts import create_draft

    args = {"kind": "doc", "title": "Same", "body": "First"}
    first = _path(asyncio.run(create_draft(args)), isolated_vault)
    args["body"] = "Second"
    second = _path(asyncio.run(create_draft(args)), isolated_vault)
    assert first != second
    assert first.read_text().endswith("First\n")
    assert second.read_text().endswith("Second\n")
