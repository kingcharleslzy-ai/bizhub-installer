"""Stable document source keys and native field payloads."""

import hashlib
import json
from datetime import datetime
from urllib.parse import quote


def json_text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def document_values(fields):
    """Omit absent fields from a document and its rows, preserving zero and False."""
    return {
        field: ([document_values(row) if isinstance(row, dict) else row for row in value]
                if isinstance(value, list) else value)
        for field, value in fields.items() if value is not None and value != ""
    }


def digest(value):
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def line_key(table, identity):
    return f"{table}:{identity}"


def source_key(table, identity):
    return f"opening:{line_key(table, identity)}"


def identity_text(values):
    if len(values) == 1 and isinstance(values[0], (str, int)):
        return quote(str(values[0]), safe="")
    return quote(json_text(list(values)), safe="")


def stored_source_key(key):
    # Preserve the full legacy key in the plan and provenance. The native Data
    # field only needs to recognize the same source on every write and readback.
    return key if len(key) <= 140 else f"opening:sha256:{digest(key)}"


def business_instant(value, registered=None):
    if not value:
        return ""
    raw = str(value)
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if len(raw) == 10 and registered:
        try:
            recorded = datetime.fromisoformat(str(registered).replace("Z", "+00:00"))
            if recorded.date() == moment.date():
                moment = recorded
        except ValueError:
            pass
    # Frozen business dates and times are local wall-clock values.
    return moment.replace(tzinfo=None).isoformat(sep=" ")
