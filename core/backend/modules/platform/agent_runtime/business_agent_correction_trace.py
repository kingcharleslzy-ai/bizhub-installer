"""Small, server-owned audit contract for Business Agent corrections."""

from __future__ import annotations

from copy import deepcopy
import json
from typing import Any


CORRECTION_TRACE_VERSION = "business_agent_correction_trace.v1"
_MISSING = object()


def _path_text(path: tuple[str | int, ...]) -> str:
    output = ""
    for part in path:
        if isinstance(part, int):
            output += f"[{part}]"
        else:
            output += ("." if output else "") + part
    return output or "$"


def correction_fact_changes(
    original: Any,
    corrected: Any,
    *,
    path: tuple[str | int, ...] = (),
) -> list[dict[str, Any]]:
    """Return stable leaf changes without interpreting business meaning."""

    if isinstance(original, dict) and isinstance(corrected, dict):
        changes: list[dict[str, Any]] = []
        for key in sorted(set(original) | set(corrected)):
            changes.extend(
                correction_fact_changes(
                    original.get(key, _MISSING),
                    corrected.get(key, _MISSING),
                    path=(*path, key),
                )
            )
        return changes
    if isinstance(original, list) and isinstance(corrected, list):
        changes = []
        for index in range(max(len(original), len(corrected))):
            changes.extend(
                correction_fact_changes(
                    original[index] if index < len(original) else _MISSING,
                    corrected[index] if index < len(corrected) else _MISSING,
                    path=(*path, index),
                )
            )
        return changes
    if original is not _MISSING and corrected is not _MISSING and original == corrected:
        return []
    return [
        {
            "field": _path_text(path),
            "original_value": (
                None if original is _MISSING else deepcopy(original)
            ),
            "corrected_value": (
                None if corrected is _MISSING else deepcopy(corrected)
            ),
        }
    ]


def append_correction_trace(
    evidence: dict[str, Any],
    *,
    kind: str,
    actor: str,
    source_refs: list[str] | tuple[str, ...],
    changes: list[dict[str, Any]],
    basis: dict[str, Any],
) -> None:
    """Append one idempotent trace entry to an Owner evidence envelope."""

    envelope = evidence.setdefault(
        "correction_trace",
        {
            "schema_version": CORRECTION_TRACE_VERSION,
            "entries": [],
        },
    )
    if not isinstance(envelope, dict):
        return
    entries = envelope.setdefault("entries", [])
    if not isinstance(entries, list):
        return
    entry = {
        "kind": str(kind),
        "actor": str(actor),
        "source_refs": list(dict.fromkeys(str(item) for item in source_refs)),
        "changes": deepcopy(changes),
        "basis": deepcopy(basis),
    }
    stable = json.dumps(entry, ensure_ascii=False, sort_keys=True, default=str)
    if any(
        json.dumps(item, ensure_ascii=False, sort_keys=True, default=str) == stable
        for item in entries
        if isinstance(item, dict)
    ):
        return
    entries.append(entry)
