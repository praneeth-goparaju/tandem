"""The visible text of an HTML mail."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

_UNSEEN = frozenset({"style", "script", "title", "template"})
_LINE = frozenset({
    "address", "article", "aside", "center", "dd", "div", "dl", "dt", "figure", "footer",
    "form", "header", "hr", "li", "main", "nav", "section", "tr",
})
_PARAGRAPH = frozenset({
    "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "ol", "p", "pre", "table", "ul",
})
_CELL = frozenset({"td", "th"})
_TAG = re.compile(r"<[^>]+>")
_SPACES = re.compile(r"[^\S\n]+")
#: Senders pad the preview line with hundreds of these. One inside a word belongs to the word.
_PADDING = re.compile(r"(?:[\u00ad\u034f\u200b-\u200f\u2060\ufeff][^\S\n]*){2,}")
_BLANK_LINES = re.compile(r"\n{3,}")


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._unseen = ""

    def _break(self, tag: str) -> None:
        if tag in _CELL:
            self.parts.append(" ")
        elif tag == "br":
            self.parts.append("\n")
        elif tag in _LINE:
            self._newlines(1)
        elif tag in _PARAGRAPH:
            self._newlines(2)

    def _newlines(self, wanted: int) -> None:
        """End the line, or leave one empty line, without adding to what is already there."""
        while self.parts and self.parts[-1] == " ":
            self.parts.pop()
        while wanted and self.parts[-wanted:] != ["\n"] * wanted:
            self.parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body":
            self._unseen = ""
        elif not self._unseen and tag in _UNSEEN:
            self._unseen = tag
        self._break(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._break(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == self._unseen:
            self._unseen = ""
        self._break(tag)

    def handle_data(self, data: str) -> None:
        if not self._unseen:
            self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(source: str) -> str:
    """The text a person sees in ``source``, with its line breaks.

    Styles, scripts and comments are left out and entities such as ``&uuml;``
    become their characters.
    """
    reader = _Reader()
    try:
        reader.feed(source)
        reader.close()
        text = "".join(reader.parts)
    except (AssertionError, ValueError):  # markup that Python's parser refuses
        text = html.unescape(_TAG.sub(" ", source))
    text = _PADDING.sub(" ", text)
    lines = [_SPACES.sub(" ", line).strip() for line in text.split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
