from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Entry:
    source: str
    ref: str
    who: str
    when: str
    text: str
    place: str
    project: str | None = None
    thread: str | None = None

    def __post_init__(self) -> None:
        # Half an emoji (a lone surrogate) cannot be written to a file.
        for name, value in vars(self).items():
            if isinstance(value, str):
                clean = value.encode("utf-8", "replace").decode("utf-8")
                object.__setattr__(self, name, clean)
