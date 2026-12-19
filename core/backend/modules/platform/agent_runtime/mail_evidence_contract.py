"""Shared completeness contract for formal Mail evidence writes."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any


def resolve_mail_return_disposition(
    stated: Any,
    physical_return_flags: set[bool],
) -> Any:
    """Let explicit line-level physical-return facts decide the disposition."""

    if physical_return_flags == {False, True}:
        return "mixed"
    if physical_return_flags == {True}:
        return "physical_return"
    if physical_return_flags == {False}:
        return "financial_only"
    return stated


def mail_evidence_missing_fields(
    record_type: str,
    payload: dict[str, Any],
) -> list[str]:
    """Return facts that must be reviewed before the Mail Owner can write."""

    missing: list[str] = []
    if record_type in {"po_order", "quality_reject", "return_dispatch"}:
        selected_return = record_type in {"quality_reject", "return_dispatch"} and (any(
            isinstance(item, dict) and item.get("return_origin") for item in payload.get("items") or ()
        ) or (record_type == "return_dispatch" and re.fullmatch(
            r"(sales_return_case:\d+|ToDo:[A-Za-z0-9_.-]+)", str(payload.get("linked_formal_record") or "").strip()) is not None))
        # 退货补运单挂已有退货案时，采购单号由退货案负责方从那张案上取。
        if not selected_return and not str(payload.get("po_number") or "").strip():
            missing.append("po_number")
    if record_type == "po_order":
        items = [
            item
            for item in payload.get("items") or []
            if isinstance(item, dict)
        ]
        if not items:
            missing.append("items")
        for index, item in enumerate(items):
            if not any(
                str(item.get(key) or "").strip()
                for key in ("item_name", "spec", "part_number")
            ):
                missing.append(f"items[{index}].item_name")
            if all(
                item.get(key) in (None, "")
                for key in ("quantity", "weight_g")
            ):
                missing.append(f"items[{index}].quantity")
            if not str(
                item.get("requested_delivery_date")
                or payload.get("requested_delivery_date")
                or ""
            ).strip():
                missing.append(
                    f"items[{index}].requested_delivery_date"
                )
    if record_type == "quality_reject":
        if not str(payload.get("reason") or "").strip():
            missing.append("reason")
        items = [
            item
            for item in payload.get("items") or []
            if isinstance(item, dict)
        ]
        if not any(
            payload.get(key) not in (None, "")
            for key in (
                "rejected_quantity",
                "rejected_weight_g",
                "deduction_percentage",
            )
        ) and not any(
            any(
                item.get(key) not in (None, "")
                for key in (
                    "quantity",
                    "weight_g",
                    "deduction_percentage",
                )
            )
            for item in items
        ):
            missing.append("rejected_measure")
        elif payload.get("rejected_weight_g") in (None, ""):
            missing.append("rejected_weight_g")
    if (
        record_type == "return_dispatch"
        and payload.get("dispatch_status") == "confirmed"
        and not str(payload.get("tracking_no") or "").strip()
    ):
        missing.append("tracking_no")
    return list(dict.fromkeys(missing))


async def preview_mail_evidence_command(
    *,
    message,
    record_type: str,
    command: dict[str, Any],
    business_types, resolve_thread_facts, native_preview,
) -> dict[str, Any]:
    business_type = business_types.get(record_type)
    if business_type is None:
        return {
            "status": "blocked",
            "risk_code": "owner_lifecycle_conflict",
            "detail": f"unsupported_mail_evidence_type:{record_type}",
        }
    payload = (
        command.get("payload")
        if isinstance(command.get("payload"), dict)
        else {}
    )
    owner_facts = dict(payload)
    formal_relation = None
    if record_type == "return_dispatch":
        owner_facts, formal_relation = (
            await resolve_thread_facts(
                message=message,
                payload=payload,
            )
        )
    missing_fields = mail_evidence_missing_fields(record_type, owner_facts)
    if missing_fields:
        return {
            "status": "blocked",
            "risk_code": "source_required_field_missing",
            "risk_fields": missing_fields,
            "detail": (
                "mail_owner_required_facts_missing:"
                + ",".join(missing_fields)
            ),
            "owner_facts": owner_facts,
            "formal_relation": formal_relation,
        }
    business_key = (
        "business_agent_semantic_v1:"
        + record_type
        + ":"
        + hashlib.sha256(
            json.dumps(
                {
                    "external_message_id": message.external_message_id,
                    "record_type": record_type,
                    "observation_key": command.get("observation_key"),
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()[:32]
    )
    return await native_preview(owner_facts, business_key, formal_relation)
