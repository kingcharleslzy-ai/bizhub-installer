"""Stable ownership rules for sales-document evidence.

The source cluster is not the ownership unit.  One ordinary ``sales_batch``
must represent one physical packing/shipping document, while every image used
for that document is recorded in ``source_message_ids``.  Older mixed batches
may still exist; callers must use only entry-level evidence for those rows and
must never fan the whole cluster out to every order.
"""

from __future__ import annotations

import re
from typing import Any

from backend.kernel.runtime.public import waybill_from_digits


# A waybill written with or without its carrier prefix; the digits decide.
_TRACKING_DIGITS_RE = re.compile(r"[0-9][0-9\s-]{11,20}[0-9]")
ORDER_SPECIFIC_EVIDENCE_SCOPE = "order_specific"
SHARED_OPERATIONAL_SUMMARY_SCOPE = "shared_operational_summary"
SUPPORTED_EVIDENCE_SCOPES = {
    ORDER_SPECIFIC_EVIDENCE_SCOPE,
    SHARED_OPERATIONAL_SUMMARY_SCOPE,
}
SUPPORTED_DOCUMENT_OWNERSHIP_KINDS = {
    "exclusive",
    "shared_same_customer",
    "shared_same_document",
    "shared_confirmed",
}
SALES_CUSTOMER_IDENTITY_TARGET_KIND = "extract_customer_identity"
# 非必填但页面明确印有列标题的字段：列可见而全部明细为空时同样先回原图定向
# 重读；读不到只保持为空，不制造 Review。
VISIBLE_COLUMN_EXTRACTION_PATHS = {
    "sales_batch": {"entries[].unit_price": ("单价", "价格")},
}
SALES_CUSTOMER_IDENTITY_BLIND_REGION = (
    "server_targeted_customer_identity_blind_read"
)
FORMAL_SALES_WAYBILL_LINK_CONFIDENCES = frozenset(
    {
        "formal_exact_waybill",
        "formal_single_customer_batch_exact_waybill",
    }
)
RETURN_REFERENCE_TRACKING_LABEL_RE = re.compile(
    r"(?:"
    r"waybill\s*(?:/|\s)*airbill\s*(?:num(?:ber)?|no\.?)?"
    r"|original\s+(?:waybill|tracking)(?:\s*(?:num(?:ber)?|no\.?))?"
    r"|原(?:发货|始)?(?:运单|物流|顺丰)(?:号|单号)?"
    r")",
    re.IGNORECASE,
)


def ordered_positive_message_ids(*values: Any) -> list[int]:
    result: list[int] = []
    for value in values:
        candidates = value if isinstance(value, (list, tuple, set)) else [value]
        for candidate in candidates:
            try:
                message_id = int(candidate)
            except (TypeError, ValueError):
                continue
            if message_id > 0 and message_id not in result:
                result.append(message_id)
    return result


def sales_tracking_nos(*values: Any) -> list[str]:
    """Extract every exact SF identity from structured fields or evidence text."""

    result: list[str] = []
    for value in values:
        for match in _TRACKING_DIGITS_RE.finditer(str(value or "")):
            tracking_no = waybill_from_digits(match.group(0))
            if tracking_no and tracking_no not in result:
                result.append(tracking_no)
    return result


def return_reference_tracking_nos(*values: Any) -> list[str]:
    """Extract explicitly labelled prior-shipment identities from evidence.

    A return table may carry the original outbound waybill for formal order
    resolution while the actual return shipment is still only requested.  The
    labelled reference must never be promoted to the return ``tracking_no``.
    """

    result: list[str] = []
    for value in values:
        text = str(value or "")
        for label in RETURN_REFERENCE_TRACKING_LABEL_RE.finditer(text):
            for tracking_no in sales_tracking_nos(
                text[label.start() : label.end() + 96]
            ):
                if tracking_no not in result:
                    result.append(tracking_no)
    return result


def sales_entry_document_identities(
    entry: dict[str, Any], payload: dict[str, Any],
) -> list[tuple[str, ...]]:
    identities: list[tuple[str, ...]] = []
    tracking_nos = sales_tracking_nos(
        entry.get("tracking_no"),
        entry.get("waybill_no"),
        entry.get("sf_waybill_no"),
        entry.get("mail_no"),
        entry.get("notes"),
        payload.get("tracking_no"),
        payload.get("waybill_no"),
        payload.get("sf_waybill_no"),
        payload.get("mail_no"),
        payload.get("notes"),
        payload.get("summary"),
    )
    identities.extend(("tracking_no", tracking_no) for tracking_no in tracking_nos)
    po_number = str(
        entry.get("po_number")
        or entry.get("po_no")
        or entry.get("purchase_order")
        or entry.get("purchase_order_number")
        or ""
    ).strip()
    shipment_num = str(
        entry.get("shipment_num")
        or entry.get("shipment_number")
        or entry.get("shipment_no")
        or ""
    ).strip()
    if po_number and shipment_num:
        identities.append(("po_shipment", po_number, shipment_num))
    return identities


def _entry_commercial_identity(entry: dict[str, Any], index: int) -> tuple[str, str]:
    party_id = entry.get("customer_party_id")
    if str(party_id or "").strip().isdigit():
        return ("party", str(int(party_id)))
    customer_text = re.sub(
        r"\s+",
        "",
        str(
            entry.get("commercial_customer_name")
            or entry.get("customer_name")
            or ""
        ).strip().casefold(),
    )
    return ("raw", customer_text or f"unresolved-entry:{index}")


def sales_evidence_scope(payload: dict[str, Any]) -> str:
    raw = str(payload.get("evidence_scope") or "").strip()
    return raw or ORDER_SPECIFIC_EVIDENCE_SCOPE


def sales_explicit_document_graph_errors(payload: dict[str, Any]) -> list[str]:
    """Return stable validation errors for one sales record's document graph."""

    entries = [
        entry for entry in (payload.get("entries") or []) if isinstance(entry, dict)
    ]
    documents = payload.get("evidence_documents")
    scope = sales_evidence_scope(payload)
    errors: list[str] = []
    if scope not in SUPPORTED_EVIDENCE_SCOPES:
        errors.append("unsupported_evidence_scope")
    if not entries:
        errors.append("missing_sales_entries")
    if not isinstance(documents, list) or not documents:
        errors.append("missing_evidence_documents")
        return errors
    if scope == SHARED_OPERATIONAL_SUMMARY_SCOPE and len(documents) != 1:
        errors.append("shared_summary_requires_one_document")
    expected_indexes = set(range(1, len(entries) + 1))
    assigned_indexes: set[int] = set()
    assigned_messages: set[int] = set()
    for ordinal, document in enumerate(documents, start=1):
        if not isinstance(document, dict):
            errors.append(f"document_{ordinal}_invalid")
            continue
        entry_indexes = set(
            ordered_positive_message_ids(document.get("entry_indexes"))
        )
        message_ids = set(
            ordered_positive_message_ids(
                document.get("source_message_ids"),
                document.get("wechat_message_ids"),
            )
        )
        if not entry_indexes:
            errors.append(f"document_{ordinal}_missing_entry_indexes")
        elif not entry_indexes.issubset(expected_indexes):
            errors.append(f"document_{ordinal}_unknown_entry_indexes")
        if not message_ids:
            errors.append(f"document_{ordinal}_missing_source_messages")
        if assigned_messages.intersection(message_ids):
            errors.append(f"document_{ordinal}_source_page_reused")
        ownership_kind = str(
            document.get("ownership_kind")
            or ("shared_same_customer" if len(entry_indexes) > 1 else "exclusive")
        ).strip()
        if ownership_kind == "exclusive" and len(entry_indexes) != 1:
            errors.append(f"document_{ordinal}_exclusive_multiple_entries")
        identities = {
            _entry_commercial_identity(entries[index - 1], index)
            for index in entry_indexes
            if 0 < index <= len(entries)
        }
        if ownership_kind == "shared_same_customer" and len(identities) != 1:
            errors.append(f"document_{ordinal}_shared_customer_mismatch")
        if ownership_kind == "shared_same_document":
            document_identities = {
                frozenset(
                    sales_entry_document_identities(
                        entries[index - 1],
                        payload,
                    )
                )
                for index in entry_indexes
                if 0 < index <= len(entries)
            }
            resolved_customer_identities = {
                identity
                for index in entry_indexes
                if 0 < index <= len(entries)
                for identity in [
                    _entry_commercial_identity(entries[index - 1], index)
                ]
                if not identity[1].startswith("unresolved-entry:")
            }
            if (
                len(entry_indexes) < 2
                or len(document_identities) != 1
                or not next(iter(document_identities), frozenset())
            ):
                errors.append(f"document_{ordinal}_shared_document_mismatch")
            if len(resolved_customer_identities) > 1:
                errors.append(
                    f"document_{ordinal}_shared_document_customer_conflict"
                )
        if ownership_kind == "shared_confirmed":
            server_closed_shared_summary = (
                scope == SHARED_OPERATIONAL_SUMMARY_SCOPE
                and str(document.get("document_kind") or "").strip()
                == "shipping_detail"
                and entry_indexes == expected_indexes
            )
            if not server_closed_shared_summary and not bool(
                document.get("management_confirmed")
            ):
                errors.append(f"document_{ordinal}_shared_not_confirmed")
        if ownership_kind not in SUPPORTED_DOCUMENT_OWNERSHIP_KINDS:
            errors.append(f"document_{ordinal}_unsupported_ownership")
        if (
            scope == SHARED_OPERATIONAL_SUMMARY_SCOPE
            and ownership_kind != "shared_confirmed"
        ):
            errors.append(f"document_{ordinal}_summary_not_shared_confirmed")
        assigned_indexes.update(entry_indexes)
        assigned_messages.update(message_ids)
    if assigned_indexes != expected_indexes:
        errors.append("evidence_documents_do_not_cover_all_entries")
    return list(dict.fromkeys(errors))


def sales_explicit_document_graph_is_complete(payload: dict[str, Any]) -> bool:
    """Validate that explicit physical documents partition one sales record."""

    return not sales_explicit_document_graph_errors(payload)


def sales_batch_mixed_document_guardrail_hits(payload: dict[str, Any]) -> list[dict[str, Any]]:
    documents = payload.get("evidence_documents")
    if isinstance(documents, list):
        graph_errors = sales_explicit_document_graph_errors(payload)
        if graph_errors:
            return [
                {
                    "reason": "invalid_sales_document_graph",
                    "detail": "销售证据文档图不闭合："
                    + "、".join(graph_errors)
                    + "。同一图片页不能重复伪装成多张独占单据，共享销售日表必须显式标为 shared_operational_summary。",
                    "graph_errors": graph_errors,
                }
            ]

    identities_by_type: dict[str, dict[tuple[str, ...], list[int]]] = {}
    raw_entries = payload.get("entries") or []
    if not isinstance(raw_entries, list):
        return []
    for index, entry in enumerate(raw_entries, start=1):
        if not isinstance(entry, dict):
            continue
        for identity in sales_entry_document_identities(entry, payload):
            identities_by_type.setdefault(identity[0], {}).setdefault(identity, []).append(index)
        party_id = entry.get("customer_party_id")
        if str(party_id or "").strip().isdigit():
            identity = ("commercial_customer_party", str(int(party_id)))
            identities_by_type.setdefault(identity[0], {}).setdefault(identity, []).append(index)
        else:
            customer_text = re.sub(
                r"\s+",
                "",
                str(
                    entry.get("commercial_customer_name")
                    or entry.get("customer_name")
                    or ""
                ).strip().casefold(),
            )
            if customer_text:
                identity = ("commercial_customer_text", customer_text)
                identities_by_type.setdefault(identity[0], {}).setdefault(identity, []).append(index)
    mixed_identity_groups = {
        identity_type: identities
        for identity_type, identities in identities_by_type.items()
        if len(identities) > 1
        and len(
            {
                index
                for indexes in identities.values()
                for index in indexes
            }
        ) > 1
        and len({tuple(indexes) for indexes in identities.values()}) > 1
    }
    if not mixed_identity_groups:
        return []
    if sales_explicit_document_graph_is_complete(payload):
        return []
    identity_labels = [
        f"{'/'.join(identity)}:第{','.join(str(index) for index in indexes)}行"
        for identities in mixed_identity_groups.values()
        for identity, indexes in sorted(identities.items())
    ]
    return [
        {
            "reason": "mixed_sales_document_identity",
            "detail": "同一 sales_batch 里出现多个独立单据或商业客户身份，应由 agent 按物理单据、运单号、PO+shipment_num 和客户角色拆成多条销售记录；时间接近不能证明同一单。",
            "entry_indexes_by_identity": identity_labels,
        }
    ]
