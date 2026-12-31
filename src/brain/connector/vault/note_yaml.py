"""Read YAML out of a note, and write its values into an answer.

A chat can write a note, so its YAML is not trusted. An alias lets a few hundred
characters stand for millions once they are written out, so a block with one is
refused, and a value is cut to ``MAX_VALUE`` characters where it is shown.
"""

from __future__ import annotations

from typing import Any

import yaml

MAX_VALUE = 200


class _NoAliasLoader(yaml.SafeLoader):
    def compose_node(self, parent: yaml.Node | None, index: Any) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML with an alias is not read")
        return super().compose_node(parent, index)


def load(text: str) -> Any:
    """The parsed block. Every block that cannot be used raises ``yaml.YAMLError``."""
    try:
        return yaml.load(text, Loader=_NoAliasLoader)  # noqa: S506
    except yaml.YAMLError:
        raise
    except RecursionError:
        raise yaml.YAMLError("the YAML is nested too deeply") from None
    except Exception as error:  # a date like 2026-13-45, or a key that cannot be one
        raise yaml.YAMLError(str(error)) from error


def shown(value: object) -> str:
    """``value`` as text for an answer, on one line and not longer than ``MAX_VALUE``."""
    text = " ".join(str(value).split())
    return text if len(text) <= MAX_VALUE else text[: MAX_VALUE - 1] + "…"
