"""Deterministic policy for non-formal mail context candidates."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import re
from typing import Any

from backend.modules.platform.agent_runtime.public import MaterializedSemanticCandidate
from backend.modules.platform.agent_runtime.public import SERVER_CONTEXT_BINDING_ORIGIN
from .mail_evidence_contract import resolve_mail_return_disposition


MAIL_CONTEXT_RECORD_TYPES = {
    "business_note",
    "customer_statement",
    "unknown",
}

_SCHEDULE_REVIEW_NUMBER_RE = re.compile(r"评审单号")
_SCHEDULE_REVIEW_REQUEST_RE = re.compile(
    r"(?:评审.{0,24}交期|交期.{0,24}评审)",
    re.DOTALL,
)
_EXPLICIT_PO_LITERAL_RE = re.compile(
    r"(?:\bPURCHASE\s+ORDER\b|\bPO\s*(?:NUMBER|NO\.?|#)\b|"
    r"(?:采购)?订单(?:编号|号码|号)|PO\s*号)",
    re.IGNORECASE,
)
_BATCH_LABEL_RE = re.compile(r"(?:^|\n)\s*批次\s*[:：]\s*([^\s\n]+)", re.IGNORECASE)


def _candidate_fact(
    field: str,
    *,
    value_kind: str,
    value: Any,
    semantic_note: str,
) -> dict[str, Any]:
    output = {
        "field": field,
        "value_kind": value_kind,
        "text_value": None,
        "number_value": None,
        "integer_value": None,
        "boolean_value": None,
        "text_values": [],
        "number_values": [],
        "integer_values": [],
        "unit": None,
        "semantic_note": semantic_note,
    }
    output[f"{value_kind}_value"] = value
    return output


def _append_candidate_note(candidate: dict[str, Any], note: str) -> None:
    facts = [
        fact
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict)
    ]
    existing = next(
        (fact for fact in facts if fact.get("field") == "notes"),
        None,
    )
    if existing is None:
        facts.append(
            _candidate_fact(
                "notes",
                value_kind="text",
                value=note,
                semantic_note="server-owned mail document-role policy",
            )
        )
    else:
        values = [
            str(existing.get("text_value") or "").strip(),
            note,
        ]
        existing.update(
            {
                "value_kind": "text",
                "text_value": "；".join(
                    item for item in dict.fromkeys(values) if item
                ),
                "number_value": None,
                "integer_value": None,
                "boolean_value": None,
                "text_values": [],
                "number_values": [],
                "integer_values": [],
                "unit": None,
            }
        )
    candidate["facts"] = facts


def _candidate_text_fact(candidate: dict[str, Any], field: str) -> str:
    for fact in candidate.get("facts") or []:
        if isinstance(fact, dict) and fact.get("field") == field:
            return str(fact.get("text_value") or "").strip()
    return ""


def _set_candidate_text_fact(
    candidate: dict[str, Any],
    *,
    field: str,
    value: str,
    semantic_note: str,
) -> None:
    facts = [
        fact
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict) and fact.get("field") != field
    ]
    facts.append(
        _candidate_fact(
            field,
            value_kind="text",
            value=value,
            semantic_note=semantic_note,
        )
    )
    candidate["facts"] = facts


def normalize_mail_schedule_review_context(
    candidate: dict[str, Any],
    *,
    source_catalog: dict[str, dict[str, Any]],
) -> None:
    """Keep a delivery-review request out of the formal PO evidence chain.

    Some customer systems send demand rows before a purchase order exists and
    label their identity explicitly as ``评审单号``. The source-literal label
    and the request to review delivery dates are authoritative document-role
    evidence. They are not a PO alias. A current-source PO label or purchase
    order attachment remains formal and prevents this context normalization.
    """

    if str(candidate.get("record_type") or "") != "po_order":
        return
    source_refs = [
        str(value).strip()
        for value in candidate.get("source_refs") or []
        if str(value).strip()
    ]
    if not source_refs:
        return
    current_texts = [
        str((source_catalog.get(source_ref) or {}).get("current_content") or "")
        or str((source_catalog.get(source_ref) or {}).get("content") or "")
        for source_ref in source_refs
    ]
    if not current_texts or any(not text.strip() for text in current_texts):
        return
    current_text = "\n".join(current_texts)
    if (
        _SCHEDULE_REVIEW_NUMBER_RE.search(current_text) is None
        or _SCHEDULE_REVIEW_REQUEST_RE.search(current_text) is None
        or _EXPLICIT_PO_LITERAL_RE.search(current_text) is not None
    ):
        return

    retained_fields = {
        "message_date",
        "subject",
        "sender",
        "attachment_refs",
        "notes",
    }
    facts = [
        deepcopy(fact)
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict) and fact.get("field") in retained_fields
    ]
    facts.extend(
        (
            _candidate_fact(
                "summary",
                value_kind="text",
                value="客户提交交期评审需求；来源标识为评审单号，不是正式 PO。",
                semantic_note="server-owned mail document-role policy",
            ),
            _candidate_fact(
                "requires_reply",
                value_kind="boolean",
                value=True,
                semantic_note="source explicitly requests delivery review",
            ),
        )
    )
    candidate.update(
        {
            "record_type": "business_note",
            "business_purpose": "客户交期评审上下文",
            "facts": facts,
            "items": [],
            "evidence": [
                deepcopy(evidence)
                for evidence in candidate.get("evidence") or []
                if isinstance(evidence, dict)
                and not str(evidence.get("item_ref") or "").strip()
                and evidence.get("field") in retained_fields | {"business_purpose"}
            ],
            "context_trace_refs": [],
            "uncertainties": [],
        }
    )
    _append_candidate_note(
        candidate,
        "来源表头明确写明“评审单号”，当前来件仅请求评审交期；未出现正式 PO 标识，"
        "因此只保留为沟通上下文。",
    )


def normalize_materialized_mail_context_uncertainties(
    candidate: MaterializedSemanticCandidate,
) -> MaterializedSemanticCandidate:
    """Keep materialization-only context gaps out of business Review.

    Raw Mail uncertainties are normalized before typed fact materialization.
    Context candidates can also carry source rows whose collections have no
    formal Owner field. Materialization preserves those rows in the immutable
    semantic result and reports the unmapped collection as a projection
    uncertainty. That technical projection detail is not a missing source
    business fact.

    Retain a concise limitation in ``notes`` and clear only uncertainties on
    the three registered context-only Mail record types. Writeable record
    types and their strict row contracts are untouched.
    """

    if candidate.record_type == "quality_reject":
        facts = deepcopy(candidate.facts)
        physical_flags = {
            item.get("physical_return_required")
            for item in facts.get("items") or []
            if isinstance(item, dict)
            and isinstance(item.get("physical_return_required"), bool)
        }
        facts["return_disposition"] = resolve_mail_return_disposition(
            facts.get("return_disposition"),
            physical_flags,
        )
        uncertainties = tuple(
            uncertainty
            for uncertainty in candidate.uncertainties
            if not (
                physical_flags == {False}
                and str(facts.get("po_number") or "").strip()
                and isinstance(uncertainty, dict)
                and uncertainty.get("kind") == "relation_ambiguous"
                and uncertainty.get("field") == "po_number"
            )
        )
        return replace(candidate, facts=facts, uncertainties=uncertainties)
    if candidate.record_type not in MAIL_CONTEXT_RECORD_TYPES or not candidate.uncertainties:
        return candidate
    additions: list[str] = []
    for uncertainty in candidate.uncertainties:
        if not isinstance(uncertainty, dict):
            continue
        field = str(uncertainty.get("field") or "").strip()
        detail = str(uncertainty.get("detail") or "").strip()
        if field or detail:
            additions.append(
                "上下文未闭合"
                + (f"（{field}）" if field else "")
                + (f"：{detail}" if detail else "。")
            )
    facts = deepcopy(candidate.facts)
    notes = [
        str(facts.get("notes") or "").strip(),
        *dict.fromkeys(additions),
    ]
    facts["notes"] = "；".join(item for item in notes if item) or None
    return replace(candidate, facts=facts, uncertainties=())


def normalize_mail_candidate_uncertainties_after_context(
    semantic_payload: dict[str, Any],
    *,
    tool_bundle: dict[str, Any] | None,
    source_catalog: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Clear a PO uncertainty only after deterministic Mail context closes it.

    The model observation remains immutable.  This returns the server-owned
    compile projection used by the Mail runtime.  A PO is closed only when all
    bound formal rows for the exact candidate and source set contain one
    non-empty PO value; unrelated uncertainties and non-unique results remain
    untouched.
    """

    output = deepcopy(semantic_payload)
    context_results = [
        item
        for item in (tool_bundle or {}).get("results") or []
        if isinstance(item, dict)
        and item.get("binding_origin") == SERVER_CONTEXT_BINDING_ORIGIN
    ]
    normalized_refs: list[str] = []
    for candidate in output.get("candidates") or []:
        if (
            not isinstance(candidate, dict)
            or str(candidate.get("record_type") or "") != "quality_reject"
        ):
            continue
        candidate_ref = str(candidate.get("candidate_ref") or "").strip()
        source_refs = {
            str(item).strip()
            for item in candidate.get("source_refs") or []
            if str(item).strip()
        }
        matching_rows = [
            row
            for result in context_results
            if candidate_ref
            and candidate_ref
            in {
                str(item).strip()
                for item in result.get("candidate_refs") or []
            }
            and str(result.get("record_type") or "") == "quality_reject"
            and str(result.get("source_ref") or "").strip() in source_refs
            for row in result.get("rows") or []
            if isinstance(row, dict)
        ]
        po_values = {
            str(row.get("po_number") or "").strip()
            for row in matching_rows
            if str(row.get("po_number") or "").strip()
        }
        if len(po_values) != 1:
            continue
        retained = [
            uncertainty
            for uncertainty in candidate.get("uncertainties") or []
            if not (
                isinstance(uncertainty, dict)
                and str(uncertainty.get("field") or "") == "po_number"
                and str(uncertainty.get("kind") or "")
                in {"missing_source", "relation_ambiguous"}
            )
        ]
        if len(retained) == len(candidate.get("uncertainties") or []):
            continue
        candidate["uncertainties"] = retained
        normalized_refs.append(candidate_ref)

        shipment_values = {
            str(row.get("shipment_num") or "").strip()
            for row in matching_rows
            if str(row.get("shipment_num") or "").strip()
        }
        observed_shipment = _candidate_text_fact(candidate, "shipment_num")
        current_text = "\n".join(
            str(((source_catalog or {}).get(source_ref) or {}).get("current_content") or "")
            for source_ref in source_refs
        )
        batch_values = {
            match.group(1).strip()
            for match in _BATCH_LABEL_RE.finditer(current_text)
            if match.group(1).strip()
        }
        if (
            len(matching_rows) == 1
            and len(shipment_values) == 1
            and observed_shipment
            and batch_values == {observed_shipment}
            and observed_shipment not in shipment_values
        ):
            _set_candidate_text_fact(
                candidate,
                field="shipment_num",
                value=next(iter(shipment_values)),
                semantic_note="server resolved from unique PO and rejected-weight relation",
            )
            _append_candidate_note(candidate, f"来源批次：{observed_shipment}")
    if normalized_refs:
        notes = [
            str(item)
            for item in output.get("technical_notes") or []
            if str(item)
        ]
        notes.append(
            "server_resolved_mail_po_uncertainty:"
            + ",".join(dict.fromkeys(normalized_refs))
        )
        output["technical_notes"] = notes
    return output
