"""Shared plain-text rendering for source email bodies."""

from __future__ import annotations

import re
from html import unescape
from typing import Any


_HTML_HINT_RE = re.compile(
    r"(?is)<(?:html|head|body|div|p|style|script|span|table|tr|td|br)\b"
)


def body_text_from_html(value: str | None) -> str:
    """Convert source HTML into readable evidence text without executing markup."""

    text = re.sub(r"(?is)<(style|script).*?>.*?</\1>", " ", value or "")
    text = re.sub(r"(?is)<br\s*/?>", "\n", text)
    text = re.sub(r"(?is)</td>", "\t", text)
    text = re.sub(r"(?is)</(p|div|tr|li|h[1-6])>", "\n", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return unescape(text).strip()


def normalize_mail_display_text(value: str | None) -> str:
    """Normalize either plain text or HTML-looking text for business display."""

    text = unescape(str(value or ""))
    if _HTML_HINT_RE.search(text):
        text = body_text_from_html(text)
    text = re.sub(
        r"(?im)^\s*(from|sent|to|cc|subject):\s+",
        lambda match: f"\n{match.group(0).strip()} ",
        text,
    )
    text = re.sub(r"[\r\t\xa0]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"[ ]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def mail_display_body_text(message: Any) -> str:
    """Return one canonical readable body for APIs and presentation projections."""

    if "<table" in str(message.body_html or "").lower():
        html_text = normalize_mail_display_text(message.body_html)
        if html_text:
            return html_text
    body_text = normalize_mail_display_text(message.body_text)
    if body_text:
        return body_text
    return normalize_mail_display_text(message.body_html)
