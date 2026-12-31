"""The text of an HTML-only mail."""

from __future__ import annotations

from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import pytest

from src.brain.mcp.tools import icloud_read
from src.brain.mcp.tools._html_text import html_to_text
from src.brain.mcp.tools._mail_quote import extract_text_body

SCHOOL = (
    "<!DOCTYPE html><html><head><title>Newsletter</title><style>"
    + ".a{color:#123456;margin:0 auto}\n" * 200
    + "</style></head><body><!-- hidden > note --><!--[if mso]><p>Outlook only</p><![endif]-->"
    "<h1>Einladung</h1><p>Termin f&uuml;r A &amp; B:<br>Dienstag, 15.12.&nbsp;um 8&nbsp;Uhr</p>"
    "<script>track('x < y')</script>"
    "<table><tr><td>Raum</td><td>12</td></tr><tr><td>Preis</td><td>5 &euro;</td></tr></table>"
    "</body></html>"
)


def _mail(html: str, *, alone: bool) -> MIMEText | MIMEMultipart:
    part = MIMEText(html, "html", "utf-8")
    if alone:
        return part
    message = MIMEMultipart("alternative")
    message.attach(part)
    return message


@pytest.mark.parametrize("alone", [True, False], ids=["single part", "multipart"])
@pytest.mark.parametrize("read", [icloud_read._extract_body, extract_text_body])
def test_an_html_mail_reads_as_its_visible_text(read, alone: bool) -> None:
    assert read(_mail(SCHOOL, alone=alone)) == (
        "Einladung\n\nTermin für A & B:\nDienstag, 15.12. um 8 Uhr\n\nRaum 12\nPreis 5 €"
    )


def test_a_date_in_an_html_mail_is_inside_the_part_that_is_shown() -> None:
    shown = icloud_read._format_message(_mail(SCHOOL, alone=True), 4000)

    assert "15.12." in shown and "color:" not in shown and "truncated" not in shown


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("<p>a <b>b</b>c</p>", "a bc"),
        ("<head><style>x{}</style><body>no closing head</body>", "no closing head"),
        ("one<br><br>two<br>three", "one\n\ntwo\nthree"),
        ("<table>\n <tr>\n <td>a</td>\n <td>b</td>\n </tr>\n <tr><td>c</td></tr></table>", "a b\nc"),
        ("<p>In a <i>word</i> <b>gap</b></p>", "In a word gap"),
        ("3 < 5 and 7 > 2", "3 < 5 and 7 > 2"),
        ("<ul><li>one</li><li>two</li></ul>", "one\ntwo"),
        ("<p>Hi</p>" + "&zwnj;&nbsp;&#847; " * 300 + "<p>Text</p>", "Hi\n\nText"),
        ("<![CDATA[x]]><p>after an odd marker</p><![foo bar><p>end</p>", None),
        ("", ""),
    ],
)
def test_odd_html_keeps_its_text(html: str, text: str | None) -> None:
    out = html_to_text(html)

    if text is None:
        assert "after an odd marker" in out and "end" in out
    else:
        assert out == text


def test_joiners_inside_words_stay() -> None:
    assert html_to_text("<p>\u0c15\u0c4d\u200c\u0c37</p>") == "\u0c15\u0c4d\u200c\u0c37"
