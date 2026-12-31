from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from src.brain.actions.outcomes import (
    failure_from_exception,
    is_retryable_http_status,
    retryable_failure,
)
from src.brain.mcp.tools._icloud import assert_icloud_host


def _text(value: Any) -> str:
    """Plain text for a card field; ``vobject`` escapes it when the card is written."""
    return str(value).replace("\r\n", "\n").replace("\r", "\n")


def _digits(number: str) -> str:
    return "".join(char for char in number if char.isdigit() or char == "+")


def _add_missing(vcard, field: str, values: list[Any], same: Callable[[str], str]) -> None:
    """Add the values the card does not hold yet; ``same`` makes two spellings equal."""
    held = {same(str(each.value).strip()) for each in vcard.contents.get(field, [])}
    for value in map(_text, values):
        if same(value.strip()) not in held:
            vcard.add(field).value = value
            held.add(same(value.strip()))


def _patch_vcard(vcard, payload: dict[str, Any]):
    import vobject

    if "full_name" in payload:
        fn_value = _text(payload["full_name"])
        if hasattr(vcard, "fn"):
            vcard.fn.value = fn_value
        else:
            vcard.add("fn").value = fn_value

    if "family_name" in payload or "given_name" in payload:
        if not hasattr(vcard, "n") or vcard.n.value is None:
            if not hasattr(vcard, "n"):
                vcard.add("n")
            vcard.n.value = vobject.vcard.Name()
        # Changed in place, so the middle name, prefix and suffix stay.
        for key, part in (("family_name", "family"), ("given_name", "given")):
            if payload.get(key) is not None:
                setattr(vcard.n.value, part, _text(payload[key]))

    if "set_emails" in payload:
        for e in list(getattr(vcard, "email_list", [])):
            vcard.remove(e)
        for value in payload["set_emails"]:
            vcard.add("email").value = _text(value)
    elif "add_emails" in payload:
        _add_missing(vcard, "email", payload["add_emails"], str.casefold)

    if "set_tels" in payload:
        for t in list(getattr(vcard, "tel_list", [])):
            vcard.remove(t)
        for value in payload["set_tels"]:
            vcard.add("tel").value = _text(value)
    elif "add_tels" in payload:
        _add_missing(vcard, "tel", payload["add_tels"], _digits)

    for field in ("org", "title"):
        if field in payload:
            # A company is a list of parts (company, department), a title is one text.
            value = [_text(payload[field])] if field == "org" else _text(payload[field])
            if hasattr(vcard, field):
                getattr(vcard, field).value = value
            else:
                vcard.add(field).value = value

    if "note" in payload:
        note_value = _text(payload["note"])
        if hasattr(vcard, "note"):
            vcard.note.value = note_value
        else:
            vcard.add("note").value = note_value
    elif "note_append" in payload:
        existing = vcard.note.value if hasattr(vcard, "note") else ""
        appended = _text(payload["note_append"])
        # A second try after a lost answer finds the text already there.
        there = f"\n{existing}".endswith(f"\n{appended.strip()}")
        new = existing if there else (existing + ("\n" if existing else "") + appended).strip()
        if hasattr(vcard, "note"):
            vcard.note.value = new
        else:
            vcard.add("note").value = new


def _execute_sync(payload: dict[str, Any]) -> dict[str, Any]:
    import vobject

    from src.brain.mcp.tools._icloud import (
        ICLOUD_CARDDAV_URL,
        ICloudNotConfigured,
        _join,
        carddav_http_client,
    )

    href = (payload.get("href") or "").strip()
    if not href:
        return {"ok": False, "result": "missing href"}

    try:
        with carddav_http_client() as client:
            url = assert_icloud_host(_join(ICLOUD_CARDDAV_URL, href))
            for attempt in (1, 2):
                resp = client.get(url, headers={"Accept": "text/vcard"})
                if resp.status_code != 200:
                    reason = f"CardDAV GET {url} returned {resp.status_code}"
                    if is_retryable_http_status(resp.status_code):
                        return retryable_failure(reason)
                    return {"ok": False, "result": reason}
                etag = resp.headers.get("ETag", "")
                try:
                    vcard = vobject.readOne(resp.text)
                except Exception as e:  # noqa: BLE001
                    return {"ok": False, "result": f"vCard parse failed: {e}"}
                _patch_vcard(vcard, payload)
                put = client.put(
                    url,
                    content=vcard.serialize(),
                    headers={
                        "Content-Type": "text/vcard; charset=utf-8",
                        **({"If-Match": etag} if etag else {}),
                    },
                )
                if put.status_code == 412 and attempt == 1:
                    continue
                if put.status_code in (200, 201, 204):
                    return {"ok": True, "result": f"updated contact href={href}"}
                reason = f"CardDAV PUT returned {put.status_code}: {put.text[:200]}"
                if is_retryable_http_status(put.status_code):
                    return retryable_failure(reason)
                return {"ok": False, "result": reason}
    except ICloudNotConfigured as e:
        return {"ok": False, "result": str(e)}
    except Exception as e:  # noqa: BLE001
        return failure_from_exception("CardDAV update failed", e)

    raise AssertionError("for-loop should always return")


async def execute(payload: dict[str, Any]) -> dict[str, Any]:
    return await asyncio.to_thread(_execute_sync, payload)
