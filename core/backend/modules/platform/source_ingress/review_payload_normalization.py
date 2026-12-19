from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

from .message_store import SourceMessage
from .workbench_policy import workbench_policy


BUSINESS_DATE_FINAL_TYPES = {
    "procurement_batch",
    "sales_batch",
    "sales_payment",
    "sales_invoice",
    "procurement_invoice",
    "no_sales",
    "material_inventory_event",
    "sales_return_inbound",
}

DATE_CANDIDATE_KEYS = ("business_date", "event_date", "wechat_date", "date", "date_hint")
ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
SALES_ENTRY_PRESERVE_KEYS = (
    "tracking_no",
    "waybill_no",
    "sf_waybill_no",
    "mail_no",
    "po_number",
    "purchase_order_no",
    "shipment_num",
    "shipment_number",
    "shipping_num",
    "carrier",
    "notes",
)
PROCUREMENT_ENTRY_PRESERVE_KEYS = (
    "supplier_party_id",
    "supplier_canonical_name",
    "material_item_id",
    "material_canonical_name",
    "quantity_unit_id",
    "quantity_unit_code",
    "master_data_status",
    "material_source",
    "inventory_effect",
)
MATERIAL_INVENTORY_EVENT_PRESERVE_KEYS = (
    "material_item_id",
    "material_canonical_name",
    "quantity_unit_id",
    "quantity_unit_code",
    "master_data_status",
    "procurement_allocations",
    "_master_data_resolution_gate",
)


def _json_object(raw_json: str | None) -> dict[str, Any] | None:
    if not raw_json:
        return None
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _date_only(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    match = ISO_DATE_RE.match(text)
    if not match:
        return None
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"


def _payload_business_date(payload: dict[str, Any] | None) -> str | None:
    if not payload:
        return None
    for key in DATE_CANDIDATE_KEYS:
        resolved = _date_only(payload.get(key))
        if resolved:
            return resolved
    return None


def _message_business_date(message: SourceMessage | None) -> str | None:
    if message is None:
        return None
    return _date_only(message.wechat_timestamp) or _date_only(message.collected_at)


def _non_empty(value: Any) -> bool:
    return value is not None and value != ""


def _copy_missing_keys(target: dict[str, Any], source: dict[str, Any], keys: tuple[str, ...]) -> bool:
    changed = False
    for key in keys:
        if _non_empty(target.get(key)) or not _non_empty(source.get(key)):
            continue
        target[key] = source[key]
        changed = True
    return changed


def _sales_entry_match_key(entry: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(entry.get("customer_name") or "").strip(),
        str(entry.get("product_name") or "").strip(),
        str(entry.get("spec") or "").strip(),
        str(entry.get("quantity") or "").strip(),
        str(entry.get("ship_date") or "").strip(),
    )


def _preserve_sales_batch_entry_metadata(
    final_payload: dict[str, Any],
    suggested_payload: dict[str, Any] | None,
) -> bool:
    """Keep agent-extracted logistics fields when the review editor rebuilds rows.

    The structured sales editor intentionally exposes only business-editable
    fields. It must not silently discard hidden-but-important fields like
    tracking_no after a reviewer approves the payload.
    """
    if not suggested_payload:
        return False
    final_entries = final_payload.get("entries")
    suggested_entries = suggested_payload.get("entries")
    if not isinstance(final_entries, list) or not isinstance(suggested_entries, list):
        return False

    changed = False
    if len(final_entries) == len(suggested_entries):
        for final_entry, suggested_entry in zip(final_entries, suggested_entries):
            if isinstance(final_entry, dict) and isinstance(suggested_entry, dict):
                changed = _copy_missing_keys(final_entry, suggested_entry, SALES_ENTRY_PRESERVE_KEYS) or changed
        return changed

    suggested_by_key: dict[tuple[str, str, str, str, str], dict[str, Any] | None] = {}
    for suggested_entry in suggested_entries:
        if not isinstance(suggested_entry, dict):
            continue
        key = _sales_entry_match_key(suggested_entry)
        if key in suggested_by_key:
            suggested_by_key[key] = None
        else:
            suggested_by_key[key] = suggested_entry

    for final_entry in final_entries:
        if not isinstance(final_entry, dict):
            continue
        suggested_entry = suggested_by_key.get(_sales_entry_match_key(final_entry))
        if suggested_entry:
            changed = _copy_missing_keys(final_entry, suggested_entry, SALES_ENTRY_PRESERVE_KEYS) or changed
    return changed


def _preserve_procurement_entry_metadata(
    final_payload: dict[str, Any],
    suggested_payload: dict[str, Any] | None,
) -> bool:
    if not suggested_payload:
        return False
    final_entries = final_payload.get("entries")
    suggested_entries = suggested_payload.get("entries")
    if not isinstance(final_entries, list) or not isinstance(suggested_entries, list):
        return False
    if len(final_entries) != len(suggested_entries):
        return False
    changed = False
    for final_entry, suggested_entry in zip(final_entries, suggested_entries):
        if isinstance(final_entry, dict) and isinstance(suggested_entry, dict):
            changed = _copy_missing_keys(
                final_entry,
                suggested_entry,
                PROCUREMENT_ENTRY_PRESERVE_KEYS,
            ) or changed
    return changed


def normalize_final_payload_business_date(
    *,
    final_type: str | None,
    final_data_json: str | None,
    suggested_data_json: str | None,
    message: SourceMessage | None,
) -> str | None:
    """Ensure review final payloads that require a business date carry one.

    The workbench can re-edit older approved reviews whose final JSON was saved
    without top-level business_date. Business tables often still used the
    message timestamp, but the editable JSON then became impossible to confirm.
    """
    normalized_type = str(final_type or "").strip()
    if not final_data_json or (
        normalized_type not in BUSINESS_DATE_FINAL_TYPES
        and normalized_type not in workbench_policy().business_date_final_types
    ):
        return final_data_json

    final_payload = _json_object(final_data_json)
    if final_payload is None:
        return final_data_json

    suggested_payload = _json_object(suggested_data_json)
    changed = False
    if normalized_type == "sales_batch":
        changed = _preserve_sales_batch_entry_metadata(final_payload, suggested_payload) or changed
    if normalized_type == "procurement_batch":
        changed = _preserve_procurement_entry_metadata(final_payload, suggested_payload) or changed
    if normalized_type == "material_inventory_event" and suggested_payload:
        changed = _copy_missing_keys(
            final_payload,
            suggested_payload,
            MATERIAL_INVENTORY_EVENT_PRESERVE_KEYS,
        ) or changed

    business_date = (
        _payload_business_date(final_payload)
        or _payload_business_date(suggested_payload)
        or _message_business_date(message)
    )
    if not business_date:
        return json.dumps(final_payload, ensure_ascii=False, indent=2) if changed else final_data_json

    if final_payload.get("business_date") == business_date:
        if changed:
            return json.dumps(final_payload, ensure_ascii=False, indent=2)
        return final_data_json

    final_payload["business_date"] = business_date
    return json.dumps(final_payload, ensure_ascii=False, indent=2)
