"""Structured notification policy for BizHub attention occurrences.

Business owners remain responsible for deciding whether an anomaly exists.
This module only maps their stable rule/type metadata to a delivery class. It
must never inspect Chinese prose, OCR text, filenames, or free-form reasons.

Which rules are urgent is owner notification scope, not a platform rule.  Each
enabled module declares the default ``notification_class`` of its own rules in
the rule catalog (``AttentionRule`` in its ``attention.policy.<module_id>``
contribution); this shell only reads those declarations.  The
``attention.notification_policy.<module_id>`` capability remains the marker of
the module that receives Resident AI alert routes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .attention_policy import assemble_attention_rules, attention_rules, attention_runtime_registry


NOTIFICATION_DASHBOARD_ONLY = "dashboard_only"
NOTIFICATION_REVIEW_REQUIRED = "review_required"
NOTIFICATION_URGENT_ATTENTION = "urgent_attention"
NOTIFICATION_SYSTEM_CRITICAL = "system_critical"

ALLOWED_NOTIFICATION_CLASSES = {
    NOTIFICATION_DASHBOARD_ONLY,
    NOTIFICATION_REVIEW_REQUIRED,
    NOTIFICATION_URGENT_ATTENTION,
    NOTIFICATION_SYSTEM_CRITICAL,
}

@dataclass(frozen=True)
class NotificationPolicyContribution:
    """Marks the module that owns on-duty notification routing."""

    module_id: str


def assemble_urgent_business_anomaly_types(registry: Any) -> frozenset[str]:
    """The anomaly types whose catalog rule declares ``urgent_attention``.

    These remain stable owner-produced anomaly types. Declaring the class
    changes only notification routing; it does not create, suppress, or
    recalculate a business anomaly.
    """

    return frozenset(
        rule_id.split(".")[2]
        for rule_id, rule in assemble_attention_rules(registry).items()
        if rule.notification_class == NOTIFICATION_URGENT_ATTENTION and rule_id.count(".") >= 3
    )


_URGENT_BUSINESS_ANOMALY_TYPES: frozenset[str] | None = None
_URGENT_POLICY_REGISTRY: Any = None


def urgent_business_anomaly_types() -> frozenset[str]:
    global _URGENT_BUSINESS_ANOMALY_TYPES, _URGENT_POLICY_REGISTRY
    registry = attention_runtime_registry()
    if _URGENT_BUSINESS_ANOMALY_TYPES is None or _URGENT_POLICY_REGISTRY is not registry:
        codes = assemble_urgent_business_anomaly_types(registry)
        _URGENT_BUSINESS_ANOMALY_TYPES = codes
        _URGENT_POLICY_REGISTRY = registry
    return _URGENT_BUSINESS_ANOMALY_TYPES


def normalize_notification_class(value: Any) -> str | None:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in ALLOWED_NOTIFICATION_CLASSES else None


def classify_attention_notification(
    *,
    item_type: str,
    layer: str,
    severity: str,
    explicit: Any = None,
    rule_id: str = "",
) -> str:
    """Return the delivery class using structured fields only."""

    explicit_class = normalize_notification_class(explicit)
    if explicit_class:
        return explicit_class
    if layer == "write_guard":
        return NOTIFICATION_REVIEW_REQUIRED
    if layer == "runtime_health" and str(severity or "").strip().lower() == "critical":
        return NOTIFICATION_SYSTEM_CRITICAL
    if layer == "business_anomaly":
        rule = attention_rules().get(str(rule_id or ""))
        declared = normalize_notification_class(rule.notification_class) if rule is not None else None
        if declared:
            return declared
        if str(item_type or "").strip() in urgent_business_anomaly_types():
            return NOTIFICATION_URGENT_ATTENTION
    return NOTIFICATION_DASHBOARD_ONLY
