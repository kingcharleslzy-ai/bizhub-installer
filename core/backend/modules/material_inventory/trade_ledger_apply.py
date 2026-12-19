"""读单发货和物料事件的库存写口。企业的发货校验与报数规则由销售结算策略提供。"""

from __future__ import annotations

import re
from copy import deepcopy
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import SourceKey, utc_time
from backend.modules.platform.agent_runtime.public import require_trade_record_module_enabled, sales_batch_mixed_document_guardrail_hits
from backend.modules.platform.source_ingress.public import SourceMessage, message_store
from backend.modules.sales_settlement.public import settlement_policy
from .material_inventory_event_service import MaterialInventoryEventError, submit_material_move
from .policy import material_policy


async def _apply_native_shipment(db, *, payload, message, business_date, source_kind, dry_run,
                                 confirmed_correction, semantic_observations):
    from backend.kernel.runtime.public import DocumentCommand, DocumentKernelError, SourceKey, document_intake, is_preview_only
    from backend.modules.inventory.public.erpnext import follow_deliveries, posting_instant
    from backend.modules.material_inventory.public import InventoryLedger
    from backend.modules.material_inventory.public import apply_inventory_stock_command, stock_posting_clock
    from backend.modules.platform.operations.public import LedgerError, LedgerUnavailable
    from backend.modules.sales_settlement.public import sales_money, shipment_prices

    policy = settlement_policy()
    dry_run = dry_run or is_preview_only()
    missing = policy.shipment_identity_error(payload.get("entries") or [])
    if missing:
        missing.pop("mixed", None)
        return missing
    source = SourceKey("msg", str(message.id))
    submitted_at = utc_time(getattr(message, "wechat_timestamp", None))
    payload = deepcopy(payload)
    try:
        ledger = InventoryLedger(settings=material_policy().shadow_settings())
        try:
            prior = await ledger.source_documents(f"sales_batch:{source.text()}")
        finally:
            await ledger.close()
    except (LedgerError, LedgerUnavailable) as exc:
        return {"type": "sales_batch", "created": 0, "error": str(exc)}
    policy.restore_shipment_batches(payload, prior)
    # 同源更正沿用原单时刻，首发用当地消息时刻，逐件预览和过账读同一个值。
    when = min((posting_instant(doc).time().isoformat() for _, doc in prior if doc.get("posting_time")),
               default=stock_posting_clock(submitted_at))

    async def validate_shipment(wanted):
        conflicts = await policy.shipment_outbound_conflicts(db, wanted, business_date, message)
        if conflicts:
            raise DocumentKernelError(";".join(conflicts), risk_code="owner_lifecycle_conflict")

    command = DocumentCommand(
        doc_type="sales_batch", source=source, idempotency_key=f"sales-batch:{source.text()}",
        owner_context={"stock_posting_time": when},
        payload={**payload, "business_date": str(business_date), "source_scope": str(message.group_name or ""),
                 "source_kind": source_kind, "semantic_observations": semantic_observations,
                 "source_message_id": message.source_message_id, "source_group_name": message.group_name,
                 "sender": message.sender},
        actor=source_kind, confirmed_correction=policy.confirmed_correction_of(source_kind, confirmed_correction),
    )
    try:
        preview = await document_intake(db, command, native_ledger=True)
        if error := policy.document_violation_error("sales_batch", preview.violations):
            return error
        basis = str(payload.get("notes") or "")
        if preview.decision not in {"same_source", "supplement"} and not preview.planned_moves:
            raise DocumentKernelError("sales_shipment_rows_unresolved", "没有闭合到库存出货的明细",
                                      risk_code="reference_ambiguous")
        estimated = _shipment_has_estimated_price(payload)
        follow = policy.shipment_reported_attention(sales_money.delivery_follow(basis=basis, estimated=estimated, db=db), preview)
        with follow_deliveries(follow):
            # 读单挑中的下单群计划（linked_formal_record=sales_plan:<计划消息号>）带到每行，发货单行挂那张计划的订单行。
            plan = re.fullmatch(r"sales_plan:(\d+)", str(payload.get("linked_formal_record") or "").strip())
            lines = [{**line, "plan_source": f"msg:{plan.group(1)}"} for line in preview.document.lines] if plan \
                else preview.document.lines
            async with shipment_prices(db, f"sales_batch:{source.text()}", lines):
                result = await apply_inventory_stock_command(db, preview, dry_run=dry_run, basis=basis,
                                                             posting_time=when, validate_plan=validate_shipment)
    except (DocumentKernelError, LedgerError, LedgerUnavailable, ValueError) as exc:
        return {"type": "sales_batch", "created": 0, "error": str(exc), "risk_code": getattr(exc, "risk_code", None)}
    return {"type": "sales_batch", "applied": True, "created": len(preview.document.lines) if result["created"] else 0,
            "duplicate": bool(result.get("unchanged") and not result.get("requests")),
            "delivery_notes": result.get("documents", []), "inventory_stock": result, "dry_run": dry_run}


def _shipment_has_estimated_price(payload):
    return any(str(entry.get("price_source") or "") == "price_candidate"
               or (all(entry.get(field) in (None, "") for field in ("unit_price", "line_amount", "price_expression"))
                   and not entry.get("commercial_purpose"))
               for entry in payload.get("entries") or () if isinstance(entry, dict))


async def apply_sales_batch_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    dry_run: bool = False,
    confirmed_correction: bool | None = None,
    semantic_observations: bool = False,
) -> dict:
    """校验销售发货读单，按来源交给原生发货单和库存过账。"""

    policy = settlement_policy()
    policy.prepare_shipment(payload)

    require_trade_record_module_enabled("sales_batch")
    business_date = await material_policy().message_write_date(db, payload, message, 'sales_batch', field='business_date', aliases=())
    if business_date is None:
        return {"type": "sales_batch", "created": 0, "error": "no_message_business_date"}
    error = await policy.close_shipment_master_data(
        db, payload=payload, source_scope=str(message.group_name or ""), semantic_observations=semantic_observations,
    )
    if error:
        return error
    conflict = await policy.shipment_invoice_conflict(db, payload)
    if conflict:
        return conflict
    mixed_document_hits = sales_batch_mixed_document_guardrail_hits(payload)
    if mixed_document_hits:
        raise ValueError(mixed_document_hits[0]["detail"])
    return await _apply_native_shipment(
        db, payload=payload, message=message, business_date=business_date, source_kind=source_kind,
        dry_run=dry_run, confirmed_correction=confirmed_correction, semantic_observations=semantic_observations,
    )


async def preview_sales_batch_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    confirmed_correction: bool | None = None,
    semantic_observations: bool = False,
) -> dict[str, Any]:
    """Query-only Owner preflight for an already structured sales batch.

    Semantic Owner normalization has already closed customer, product, unit,
    and price master data before this function runs.  The preview keeps the
    read-only writer guards (mixed document, ledger conflicts, evidence
    existence) and delegates the write rehearsal to
    ``apply_sales_batch_payload(dry_run=True)``; formal apply remains the
    only writer.
    """

    policy = settlement_policy()

    conflict = await policy.shipment_invoice_conflict(db, payload)
    if conflict:
        return conflict
    business_date = await material_policy().message_write_date(db, payload, message, 'sales_batch', field='business_date', aliases=())
    if business_date is None:
        return {
            "type": "sales_batch",
            "created": 0,
            "error": "no_message_business_date",
        }
    mixed_document_hits = sales_batch_mixed_document_guardrail_hits(payload)
    if mixed_document_hits:
        return {
            "type": "sales_batch",
            "created": 0,
            "error": str(mixed_document_hits[0]["detail"]),
        }

    effective_entries = [
        entry
        for entry in payload.get("entries") or []
        if isinstance(entry, dict)
        and (
            str(entry.get("product_name") or "").strip()
            or str(entry.get("customer_name") or "").strip()
        )
    ]
    if not effective_entries:
        return {
            "type": "sales_batch",
            "created": 0,
            "error": "sales_batch_has_no_effective_entries",
            "error_code": "sales_batch_has_no_effective_entries",
        }

    evidence_message_ids: set[int] = set()
    for raw_message_id in payload.get("source_message_ids") or []:
        try:
            evidence_message_ids.add(int(raw_message_id))
        except (TypeError, ValueError):
            continue
    for entry in effective_entries:
        for raw_message_id in entry.get("evidence_message_ids") or []:
            try:
                evidence_message_ids.add(int(raw_message_id))
            except (TypeError, ValueError):
                continue
    if evidence_message_ids:
        existing_message_ids = set(await message_store.get_messages(sorted(evidence_message_ids)))
        missing_message_ids = evidence_message_ids - existing_message_ids
        if missing_message_ids:
            return {
                "type": "sales_batch",
                "created": 0,
                "error": "销售证据引用了不存在的正式消息: "
                + "、".join(
                    str(value) for value in sorted(missing_message_ids)
                ),
            }

    return await apply_sales_batch_payload(
        payload=payload,
        message=message,
        db=db,
        dry_run=True,
        confirmed_correction=confirmed_correction,
        semantic_observations=semantic_observations,
    )


def _resolved_material_gate_ref(payload: dict[str, Any], domain: str) -> tuple[int, int]:
    rows = [
        row
        for row in (payload.get("_master_data_resolution_gate") or [])
        if isinstance(row, dict)
        and row.get("domain") == domain
        and isinstance(row.get("gate"), dict)
        and row["gate"].get("allowed") is True
        and str(row.get("selectedCanonicalRef") or "").startswith(f"{domain}:")
    ]
    refs = {
        (
            int(str(row["selectedCanonicalRef"]).split(":", 1)[1]),
            int(row["resolutionEventId"]),
        )
        for row in rows
        if str(row.get("selectedCanonicalRef") or "").split(":", 1)[1].isdigit()
        and str(row.get("resolutionEventId") or "").isdigit()
    }
    if len(refs) != 1:
        raise MaterialInventoryEventError(f"{domain}_master_data_resolution_not_unique", risk_code="master_data_ambiguous")
    return next(iter(refs))


async def apply_material_inventory_event_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    confirmed_correction: bool = False,
) -> dict[str, Any]:
    """物料收/领/退/转/废经单据内核判定并直写 ERPNext 库存凭证（同消息重放零写入）。"""
    try:
        item_id, material_resolution_event_id = _resolved_material_gate_ref(payload, "material")
        quantity_unit_id, _unit_resolution_event_id = _resolved_material_gate_ref(payload, "unit")
        event_type = str(payload.get("event_type") or "").strip()
        from_key = str(payload.get("from_location_key") or "").strip()
        to_key = str(payload.get("to_location_key") or "").strip()
        location_keys = {value for value in (from_key, to_key) if value}
        from .stock_move_ledger import MaterialLedgerAdapter
        location_ids = {
            str(row["key"]): int(row["id"])
            for _, row in (await MaterialLedgerAdapter.active_material_locations() if location_keys else ())
            if str(row["key"]) in location_keys
        }
        if len(location_ids) != len(location_keys):
            raise MaterialInventoryEventError("material_location_not_formal", risk_code="master_data_ambiguous")
        decision = payload.get("_business_agent_decision") if isinstance(payload.get("_business_agent_decision"), dict) else {}
        decision_source_key = str(decision.get("source_key") or "").strip()
        if not decision_source_key:
            raise MaterialInventoryEventError("business_agent_decision_source_missing")
        business_date = await material_policy().message_write_date(db, payload, message, 'material_inventory_event', field='event_date', aliases=('business_date',))
        if business_date is None:
            raise MaterialInventoryEventError("wechat_business_date_missing")
        result = await submit_material_move(
            db,
            source=SourceKey("msg", str(int(message.id))),
            event_date=business_date,
            event_type=event_type,
            item_id=int(item_id),
            quantity=payload.get("quantity"),
            quantity_unit_id=int(quantity_unit_id),
            from_location_id=location_ids.get(from_key),
            to_location_id=location_ids.get(to_key),
            actor="trade-ledger-agent",
            source_kind=str(source_kind or "trade_ledger_agent"),
            notes=str(payload.get("notes") or ""),
            master_data_resolution_event_id=int(material_resolution_event_id),
            confirmed_correction=bool(confirmed_correction),
        )
    except (MaterialInventoryEventError, TypeError, ValueError) as exc:
        return {"type": "material_inventory_event", "created": 0, "error": str(exc),
                "risk_code": getattr(exc, "risk_code", None)}
    return {"type": "material_inventory_event", **result}
