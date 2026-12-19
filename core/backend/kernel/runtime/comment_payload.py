"""Decode structured JSON stored in ERPNext timeline and ToDo attributes."""

import json
import re
from html import unescape
from typing import Any

_LEGACY_MARKDOWN_ESCAPE = re.compile(r"\\([\\`*_])")


def decode_comment_payload(encoded: str) -> Any:
    raw = unescape(encoded)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # The old timeline writer escaped Markdown inside attributes too.
        return json.loads(_LEGACY_MARKDOWN_ESCAPE.sub(r"\1", raw))
