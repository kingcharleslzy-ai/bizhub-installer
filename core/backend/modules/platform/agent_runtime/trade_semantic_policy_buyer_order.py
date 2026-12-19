"""Deterministic Trade policy for customer-order context evidence."""

from __future__ import annotations

import re
from typing import Any
import unicodedata

from .business_agent_registry import evidence_field_path


_DOCUMENT_EVIDENCE_RE = re.compile(
    r"(?:\bPURCHASE\s+ORDER\b|客户订单|销售合同)",
    re.IGNORECASE,
)
_PENDING_EVIDENCE_RE = re.compile(
    r"(?:\bCONFIRMED\s+AND\s+ACCEPTED\b|已回传|已确认|已接受|待履约|未发货|未履约)",
    re.IGNORECASE,
)


def _evidence_text(evidence: dict[str, Any]) -> str:
    return " ".join(
        str(evidence.get(key) or "")
        for key in ("raw_value", "raw_text", "visible_text", "region")
    )


def apply_customer_order_context_evidence(
    payload: dict[str, Any],
    field_evidence: list[dict[str, Any]],
) -> None:
    """Project only labelled, readable purchase-order evidence."""

    if any(
        isinstance(evidence, dict)
        and evidence.get("readability") == "readable"
        and evidence_field_path(evidence) == "document_role"
        and _DOCUMENT_EVIDENCE_RE.search(_evidence_text(evidence))
        for evidence in field_evidence
    ):
        payload["document_role"] = "customer_order"


def customer_order_context_closed_fields(
    payload: dict[str, Any],
    field_evidence: list[dict[str, Any]],
) -> set[str]:
    """Return context enums proved by labelled order-source evidence."""

    patterns = {
        "document_role": _DOCUMENT_EVIDENCE_RE,
        "fulfillment_status": _PENDING_EVIDENCE_RE,
    }
    closed: set[str] = set()
    for evidence in field_evidence:
        if not isinstance(evidence, dict) or evidence.get("readability") != "readable":
            continue
        field = evidence_field_path(evidence)
        pattern = patterns.get(field)
        if pattern is not None and pattern.search(_evidence_text(evidence)):
            closed.add(field)
    if payload.get("document_role") != "customer_order":
        closed.discard("document_role")
    if payload.get("fulfillment_status") != "pending_fulfillment":
        closed.discard("fulfillment_status")
    return closed


def _normalized_party(value: Any) -> str:
    return re.sub(
        r"[\s\-—_·•,，.。()（）]+",
        "",
        unicodedata.normalize("NFKC", str(value or "")).casefold(),
    )


def is_same_unique_formal_customer_representation_conflict(
    *,
    formal_context: list[dict[str, Any]],
    formal_name: str,
    formal_party_id: int | None,
    risk: dict[str, Any],
) -> bool:
    """Recognize canonical/full legal labels for one exact formal party."""

    if (
        str(risk.get("code") or "") != "visual_value_conflict"
        or str(risk.get("field") or "") != "customer_name"
    ):
        return False
    representations = {
        _normalized_party(value)
        for result in formal_context
        if isinstance(result, dict)
        for master in [result.get("master_context")]
        if isinstance(master, dict)
        for customer in [master.get("customer")]
        if isinstance(customer, dict)
        for identity in customer.get("candidates") or []
        if isinstance(identity, dict)
        and identity.get("status") == "active"
        and str(identity.get("canonicalLabel") or "").strip() == formal_name
        and (
            formal_party_id is None
            or (
                str(identity.get("entityId") or "").isdigit()
                and int(identity["entityId"]) == int(formal_party_id)
            )
        )
        for value in (
            customer.get("rawText"),
            customer.get("normalizedText"),
            identity.get("canonicalLabel"),
        )
        if _normalized_party(value)
    }
    observed = risk.get("observed_value")
    if not isinstance(observed, dict):
        return False
    observed_representations = {
        _normalized_party(observed.get(key))
        for key in ("primary", "blind")
        if _normalized_party(observed.get(key))
    }
    return (
        len(observed_representations) == 2
        and observed_representations.issubset(representations)
    )
