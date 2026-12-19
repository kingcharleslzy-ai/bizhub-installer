"""Shared formal-anomaly and user-retained tracking projection.

Formal anomaly rows remain the source of business truth.  Resident AI
priority rows extend tracking visibility without becoming current anomalies.
This module still owns subject correlation so detail pages can annotate a
formal anomaly that is also being tracked without duplicating the crystal.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from backend.kernel.runtime.public import find_crystal_ids




def _structured_subject_ref(value: Any) -> str:
    text = str(value or "").strip()
    parts = text.split("|")
    if not text or len(text) > 240:
        return ""
    if not all(
        ":" in part
        and bool(part.partition(":")[2].strip())
        and bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", part.partition(":")[0]))
        for part in parts
    ):
        return ""
    normalized_parts: list[str] = []
    for part in parts:
        key, _, raw_value = part.partition(":")
        value_text = raw_value.strip()
        normalized_key = key.strip().upper()
        if normalized_key in {"CRYSTAL_ID", "WAYBILL_NO", "PO_NUMBER"}:
            value_text = value_text.upper()
        normalized_parts.append(f"{normalized_key}:{value_text}")
    return "|".join(normalized_parts)


def _legacy_crystal_refs(item: Mapping[str, Any]) -> list[str]:
    values: list[Any] = []
    raw_refs = item.get("subject_refs")
    if isinstance(raw_refs, Sequence) and not isinstance(raw_refs, (str, bytes)):
        values.extend(raw_refs)
    # An explicit scope is authoritative. Display prose may mention denied,
    # historical or unrelated subjects and must not enlarge that scope.
    if not values:
        values.extend(
            item.get(key)
            for key in (
                "subject_ref",
                "crystal_id",
                "subject",
                "label",
                "title",
                "fact_text",
                "detail_text",
                "display_summary",
                "reason",
                "message",
            )
        )
    refs: list[str] = []
    for value in values:
        for ref in (token.upper() for token in find_crystal_ids(value)):
            if ref not in refs:
                refs.append(ref)
    return refs


def current_anomaly_subject_refs(item: Mapping[str, Any]) -> list[str]:
    """Return exact formal identities carried by one anomaly row.

    New attention rows use the complete structured subject identity emitted by
    the owning anomaly projection. Legacy rows that only saved a crystal id
    retain that narrower identity for compatibility, but never manufacture an
    order, shipment, cycle, or occurrence identity from display text.
    """

    occurrence_key = str(item.get("occurrence_key") or "").strip()
    if occurrence_key:
        return [_structured_subject_ref(f"OCCURRENCE_KEY:{occurrence_key}")]

    subject_items = item.get("subject_items")
    if isinstance(subject_items, Sequence) and not isinstance(subject_items, (str, bytes)):
        refs = [
            _structured_subject_ref(subject.get("subject_ref"))
            for subject in subject_items
            if isinstance(subject, Mapping)
        ]
        exact = list(dict.fromkeys(ref for ref in refs if ref))
        if exact:
            return exact

    raw_refs = item.get("subject_refs")
    if isinstance(raw_refs, Sequence) and not isinstance(raw_refs, (str, bytes)):
        exact = list(
            dict.fromkeys(
                ref
                for ref in (_structured_subject_ref(value) for value in raw_refs)
                if ref
            )
        )
        if exact:
            return exact
    exact_ref = _structured_subject_ref(item.get("subject_ref"))
    if exact_ref:
        return [exact_ref]
    return _legacy_crystal_refs(item)


def _item_count(item: Mapping[str, Any]) -> int:
    try:
        count = int(item.get("count") or 1)
    except (TypeError, ValueError):
        count = 1
    return max(1, count)


def _occurrence_rule_identities(item: Mapping[str, Any]) -> set[tuple[str, str]]:
    identities: set[tuple[str, str]] = set()
    occurrence_key = str(item.get("occurrence_key") or "").strip()
    rule_id = str(item.get("rule_id") or "").strip()
    if occurrence_key and rule_id:
        identities.add((occurrence_key, rule_id))
    subject_items = item.get("subject_items")
    if isinstance(subject_items, Sequence) and not isinstance(
        subject_items, (str, bytes)
    ):
        for subject in subject_items:
            if not isinstance(subject, Mapping):
                continue
            occurrence_key = str(subject.get("occurrence_key") or "").strip()
            rule_id = str(subject.get("rule_id") or "").strip()
            if occurrence_key and rule_id:
                identities.add((occurrence_key, rule_id))
    return identities


def _subject_projection(items: Sequence[Mapping[str, Any]]) -> tuple[list[str], int]:
    refs: list[str] = []
    unbound_count = 0
    unbound_keys: set[str] = set()
    for index, item in enumerate(items):
        item_refs = current_anomaly_subject_refs(item)
        if item_refs:
            refs.extend(ref for ref in item_refs if ref not in refs)
            continue
        stable_key = str(
            item.get("observation_key")
            or item.get("occurrence_key")
            or item.get("row_key")
            or item.get("id")
            or f"row:{index}"
        )
        if stable_key in unbound_keys:
            continue
        unbound_keys.add(stable_key)
        unbound_count += _item_count(item)
    return refs, unbound_count


def current_anomaly_identity_count(items: Sequence[Mapping[str, Any]]) -> int:
    """Count canonical current subjects, not source rows or raw occurrences."""

    refs, unbound_count = _subject_projection(items)
    return len(refs) + unbound_count
