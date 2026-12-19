"""Shared metadata for dashboard anomalies, workflow guards, and runtime alerts.

This module does not decide whether a business fact is correct.  It gives the
existing module-owned projections a stable, presentation-neutral envelope so
the dashboard can deduplicate one occurrence without merging the underlying
business ledgers.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

from .attention_policy import attention_policy
from .notification_policy_service import (
    NOTIFICATION_DASHBOARD_ONLY,
    NOTIFICATION_REVIEW_REQUIRED,
    NOTIFICATION_SYSTEM_CRITICAL,
    NOTIFICATION_URGENT_ATTENTION,
    classify_attention_notification,
)

__all__ = [
    "NOTIFICATION_DASHBOARD_ONLY",
    "NOTIFICATION_REVIEW_REQUIRED",
    "NOTIFICATION_SYSTEM_CRITICAL",
    "NOTIFICATION_URGENT_ATTENTION",
    "ATTENTION_IDENTITY_KEYS",
    "attention_layer",
    "attention_type",
    "deduplicate_attention_occurrences",
    "is_aggregate_subject_ref",
    "normalize_attention_occurrence",
    "readable_subject_label",
]


LAYER_BUSINESS_ANOMALY = "business_anomaly"
LAYER_WRITE_GUARD = "write_guard"
LAYER_WORKFLOW_WAIT = "workflow_wait"
LAYER_ACTION_REQUIRED = "action_required"
LAYER_RUNTIME_HEALTH = "runtime_health"

WRITE_GUARD_TYPES = {
    "pending_review",
    "message_platform_needs_review",
}
WORKFLOW_WAIT_TYPES = {
    "agent_pending",
    "message_platform_processing",
}
ACTION_REQUIRED_TYPES = {
    "message_platform_reply_required",
}
RUNTIME_HEALTH_TYPES = {
    "runtime_health",
    "system_critical",
}

_SEVERITY_RANK = {"ok": 0, "info": 1, "warning": 2, "critical": 3}
_IDENTITY_KEYS = (
    "review_id",
    "source_message_id",
    "wechat_message_id",
    "event_id",
    "shipment_id",
    "sales_order_id",
    "tax_invoice_id",
    "procurement_id",
    "batch_id",
    "row_key",
    "waybill_no",
    "sf_waybill_no",
    "crystal_id",
    "run_id",
    "furnace_no",
    "po_number",
    "shipment_num",
    "plan_key",
    "scope",
)
# Public name for the formal identity vocabulary of ``subject_ref`` parts.
ATTENTION_IDENTITY_KEYS = _IDENTITY_KEYS


def attention_type(item: dict[str, Any]) -> str:
    codes = item.get("anomaly_codes")
    if isinstance(codes, list) and codes:
        return str(codes[0] or "unknown").strip() or "unknown"
    return str(
        item.get("type")
        or item.get("anomaly_type")
        or item.get("anomaly_type_label")
        or "unknown"
    ).strip()


def attention_layer(item: dict[str, Any]) -> str:
    explicit = str(item.get("layer") or "").strip()
    if explicit:
        return explicit
    item_type = attention_type(item)
    if item_type in WRITE_GUARD_TYPES or item_type in attention_policy().write_guard_types:
        return LAYER_WRITE_GUARD
    if item_type in WORKFLOW_WAIT_TYPES:
        return LAYER_WORKFLOW_WAIT
    if item_type in ACTION_REQUIRED_TYPES:
        return LAYER_ACTION_REQUIRED
    if item_type in RUNTIME_HEALTH_TYPES:
        return LAYER_RUNTIME_HEALTH
    return LAYER_BUSINESS_ANOMALY


def _date_text(item: dict[str, Any]) -> str:
    value = (
        item.get("anomaly_date")
        or item.get("event_date")
        or item.get("business_date")
        or item.get("date")
        or item.get("ship_date")
    )
    return value.isoformat() if hasattr(value, "isoformat") else str(value or "").strip()


def _identity_parts(item: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    for key in _IDENTITY_KEYS:
        # Sales fulfilment membership grows as shipments are recorded.  Its
        # plan_key is the formal cycle anchor; a transient max order/event id
        # must not create a new attention occurrence for the same PO/NUM plan.
        if key in {"event_id", "sales_order_id"} and evidence.get("plan_key"):
            continue
        value = item.get(key)
        if value in (None, ""):
            value = evidence.get(key)
        if value in (None, "", [], {}):
            continue
        if isinstance(value, (list, tuple, set)):
            normalized = ",".join(sorted(str(part) for part in value if part not in (None, "")))
        else:
            normalized = str(value).strip()
        if normalized:
            parts.append(f"{key}:{normalized}")
    if parts:
        return parts

    subject = str(
        item.get("subject")
        or item.get("label")
        or item.get("anomaly_type_label")
        or "aggregate"
    ).strip()
    date_text = _date_text(item)
    return [f"subject:{subject or 'aggregate'}", f"date:{date_text or 'current'}"]


def is_aggregate_subject_ref(subject_ref: str) -> bool:
    """True when an occurrence has no formal identity (a queue/summary row).

    Such rows are keyed only by their display subject and date fallback in
    :func:`_identity_parts`; any resolution in their queue may change them.
    """

    parts = [part for part in str(subject_ref or "").split("|") if part]
    return bool(parts) and all(
        part.startswith("subject:") or part.startswith("date:") for part in parts
    )


# Business parts of a formal subject_ref a person recognises, most specific first.
_READABLE_SUBJECT_KEYS = ("crystal_id", "furnace_no", "waybill_no", "sf_waybill_no", "po_number", "shipment_num")
_INTERNAL_KEY_PATTERN = re.compile(
    r"OCCURRENCE_KEY|\bocc:|\b(?:subject|date):|\b(?=[0-9a-f]*[a-f])[0-9a-f]{16,}\b", re.IGNORECASE
)


def readable_subject_label(*candidates: Any) -> str:
    """First candidate a person can read; formal refs yield their business part.

    Occurrence keys, hashes and aggregate ``subject:…|date:…`` refs are
    identities for actions, never names, so they yield an empty label.
    """

    for candidate in candidates:
        text = str(candidate or "").strip()
        if "|" in text or any(text.startswith(f"{key}:") for key in _IDENTITY_KEYS + ("subject",)):
            parts = dict(part.partition(":")[::2] for part in text.split("|"))
            text = next((parts[key].strip() for key in _READABLE_SUBJECT_KEYS if parts.get(key, "").strip()), "")
            if not text and parts.get("subject", "").strip() not in ("", "aggregate"):
                text = parts["subject"].strip()
        if text and not _INTERNAL_KEY_PATTERN.search(text):
            return text
    return ""


def _blocking_effect(layer: str) -> str:
    if layer == LAYER_WRITE_GUARD:
        return "formal_write_blocked"
    return "none"


def attention_occurrence_key(rule_id: str, subject_ref: str) -> str:
    """The stable occurrence identity of one rule firing on one formal subject."""

    raw = json.dumps(
        {"rule_id": rule_id, "subject_ref": subject_ref},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"occ:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]}"


def normalize_attention_occurrence(
    item: dict[str, Any],
    *,
    owner_module: str,
    presentation_modules: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Add a stable envelope without changing the module-owned fact payload."""

    item_type = attention_type(item)
    layer = attention_layer(item)
    normalized_owner = str(owner_module or "system").strip() or "system"
    rule_id = str(item.get("rule_id") or f"bizhub.{normalized_owner}.{item_type}.v1").strip()
    subject_ref = "|".join(_identity_parts(item))
    occurrence_key = str(item.get("occurrence_key") or "").strip()
    if not occurrence_key:
        occurrence_key = attention_occurrence_key(rule_id, subject_ref)

    modules = {normalized_owner}
    modules.update(str(value).strip() for value in presentation_modules or [] if str(value).strip())
    route = str(item.get("route") or item.get("related_path") or "").strip()
    original_reason = str(
        item.get("reason")
        or item.get("detail")
        or item.get("message")
        or ""
    ).strip()
    subject_label = readable_subject_label(
        item.get("subject"),
        item.get("label"),
        item.get("crystal_id"),
        item.get("waybill_no"),
        item.get("po_number"),
        subject_ref,
        item.get("type_label"),
        item.get("anomaly_type_label"),
    )
    attention_subject = {
        "subject_ref": f"OCCURRENCE_KEY:{occurrence_key}",
        "formal_subject_ref": subject_ref,
        "subject_label": subject_label,
        "route": route,
        "original_reason": original_reason or "正式异常未提供原因。",
        "original_reason_status": "recorded" if original_reason else "missing",
        "rule_id": rule_id,
        "occurrence_key": occurrence_key,
        "incident_seq": item.get("incident_seq"),
        "identity_status": "exact",
    }
    return {
        **item,
        "occurrence_key": occurrence_key,
        "rule_id": rule_id,
        "layer": layer,
        "owner_module": normalized_owner,
        "presentation_modules": sorted(modules),
        "subject_ref": subject_ref,
        "attention_subject": attention_subject,
        "blocking_effect": str(item.get("blocking_effect") or _blocking_effect(layer)),
        "notification_class": classify_attention_notification(
            item_type=item_type,
            layer=layer,
            severity=str(item.get("severity") or "warning"),
            explicit=item.get("notification_class"),
            rule_id=rule_id,
        ),
        "lifecycle_status": str(item.get("lifecycle_status") or "open"),
    }


def deduplicate_attention_occurrences(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge presentation duplicates while preserving the strongest current row."""

    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in items:
        key = str(item.get("occurrence_key") or "").strip()
        if not key:
            raise ValueError("attention occurrence is missing occurrence_key")
        current = merged.get(key)
        if current is None:
            merged[key] = dict(item)
            order.append(key)
            continue

        current_modules = set(current.get("presentation_modules") or [])
        current_modules.update(item.get("presentation_modules") or [])
        current["presentation_modules"] = sorted(str(value) for value in current_modules if str(value))
        try:
            current_count = max(1, int(current.get("count") or 1))
        except (TypeError, ValueError):
            current_count = 1
        try:
            incoming_count = max(1, int(item.get("count") or 1))
        except (TypeError, ValueError):
            incoming_count = 1
        current["count"] = max(current_count, incoming_count)
        current_severity = str(current.get("severity") or "warning").lower()
        incoming_severity = str(item.get("severity") or "warning").lower()
        if _SEVERITY_RANK.get(incoming_severity, 0) > _SEVERITY_RANK.get(current_severity, 0):
            preserved_modules = current["presentation_modules"]
            preserved_count = current["count"]
            current.clear()
            current.update(item)
            current["presentation_modules"] = preserved_modules
            current["count"] = preserved_count
    return [merged[key] for key in order]
