from __future__ import annotations

from functools import wraps
from typing import TYPE_CHECKING, Any

from src.brain.mcp._common import _err
from src.brain.mcp.tool_registry import ToolHandler

if TYPE_CHECKING:
    from src.brain.occasions.models import Person


def tells_file_problems(handler: ToolHandler) -> ToolHandler:
    """Answer with the name of the file and what is wrong in it when it cannot be read."""

    @wraps(handler)
    async def wrapped(args: dict[str, Any]) -> Any:
        from src.brain.occasions import store

        try:
            return await handler(args)
        except store.OccasionsFileError as exc:
            return _err(str(exc))

    return wrapped


def shared_note_warning(person: Person) -> str:
    from src.brain.occasions import store

    others = store.sharing_note(person)
    if not others:
        return ""
    return (
        f"(This note is also the note of {', '.join(others)}, so what it says may be about somebody else. "
        "Set a different `dossier` for one of them in people.yaml.)\n\n"
    )
