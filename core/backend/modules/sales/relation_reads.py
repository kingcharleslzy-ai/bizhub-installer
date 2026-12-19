"""办事前现场核对：销售候选和精确预览读取已提交的 ERPNext 发货行。"""

from __future__ import annotations

from dataclasses import dataclass
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping

from backend.modules.trade_core.public import TradeRuleError

from .return_origin import native_reference, returned_quantity

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_STANDARD_ORDER_FILTERS = frozenset({
    "customer_party_id", "product_id", "target_spec", "business_date", "activity_window_days",
    "source_wechat_message_ids",
})

_CASE_CANDIDATE = (
    "sales_return_case_id", "po_number", "shipment_num", "lifecycle_status", "physical_return_mode", "claimed_weight_g",
    "actual_received_weight_g", "inventory_resolution_status", "financial_adjustment_status",
    "source_relations", "items", "sales_items",
)
_CASE_ITEM = ("item_id", "crystal_id", "item_name", "spec", "quantity", "unit", "claimed_weight_g", "actual_weight_g")


@dataclass(frozen=True)
class SalesRelationExtension:
    """企业参数转换与退货案证据的投影由现有企业登记提供。"""

    order_filter_keys: frozenset[str] = frozenset()
    order_filters: Callable[..., Awaitable[dict[str, Any] | None]] | None = None
    annotate_orders: Callable[..., Awaitable[dict[str, Any]]] | None = None
    return_origins: Callable[..., Awaitable[dict[str, Any]]] | None = None
    external_item_candidates: Callable[..., Awaitable[list[dict[str, Any]]]] | None = None
    case_columns: tuple[str, ...] = ()
    case_item_columns: tuple[str, ...] = ()
    # 按原发货认退货案：原运单号（整张发货单）或客户晶体编号（那一行发货），回绑了这些原发货的退货案号。
    cases_by_shipment: Callable[..., Awaitable[Any]] | None = None
    case_sales_items: Callable[..., Awaitable[dict[int, list[dict[str, Any]]]]] | None = None


_NONE = SalesRelationExtension()


def _ordered(keys: tuple[str, ...], values: Mapping[str, Any]) -> dict[str, Any]:
    return {key: values[key] for key in keys if key in values}


def _missing(feature: str) -> TradeRuleError:
    return TradeRuleError(f"sales_relation_extension_not_registered:{feature}")


async def _shipment_candidates(ledger, rows, filters):
    by_customer = defaultdict(list)
    for row in rows:
        by_customer[row["customer"]].append(row)
    enriched = {}
    for customer, deliveries in by_customer.items():
        ids = {row["detail_name"] for row in deliveries}
        codes = {row["item_code"] for row in deliveries}
        names = {row["name"] for row in deliveries}
        invoices = defaultdict(list)
        for line in await ledger.return_invoice_lines(customer=customer, item_codes=codes, delivery_details=ids):
            invoices[line["dn_detail"]].append(line)
        originals = await ledger.shipment_lines(
            end=None, customer=customer, item_codes=codes, names=names, origin_fields=True)
        returned = await ledger.shipment_lines(
            end=None, customer=customer, item_codes=codes, return_against=names, origin_fields=True)
        capacities = returned_quantity(originals, returned, link="dn_detail", measure="stock_qty")
        for row in deliveries:
            detail = row["detail_name"]
            linked = invoices[detail]
            rates = {Decimal(str(line["rate"])) for line in linked}
            returned_qty, remaining_qty = capacities.get(detail, (None, None))
            batch = await ledger.origin_batch_number(row)
            enriched[detail] = {
                **row, "reference": native_reference(row), "business_date": row["posting_date"],
                "ship_date": row["posting_date"], "product_name": row["item_name"],
                "customer_party_id": filters.get("customer_party_id"), "product_id": filters.get("product_id"),
                "product_spec_id": filters.get("product_spec_id"), "po_number": row.get("po_no"),
                "quantity": row["stock_qty"], "spec": filters.get("target_spec") or row["item_name"],
                "weight_g": row["stock_qty"] if row["stock_uom"] in {"克", "Gram", "g"} else None,
                "crystal_id": str(batch or "").removeprefix(f'{row["item_code"]}:').partition("@")[0] or None,
                "unit_price": next(iter(rates)) if len(rates) == 1 else row.get("rate") if not rates else None,
                "invoice_lines": [{**native_reference(line), "rate": line["rate"], "qty": line["qty"]}
                                  for line in linked],
                "returned_quantity_before": returned_qty, "remaining_quantity_before": remaining_qty,
            }
    return [enriched[row["detail_name"]] for row in rows]


async def read_order_relation_candidates(
    db: AsyncSession, *, filters: Mapping[str, Any], extension: SalesRelationExtension | None = None,
    limit: int,
) -> dict[str, Any]:
    """Resolve an exact scope, limit the matching shipment lines, then load their linked invoices."""
    from backend.modules.inventory.public.erpnext import InventoryLedger, waybill_numbers

    extension = extension or _NONE
    unknown = sorted(set(filters) - _STANDARD_ORDER_FILTERS - extension.order_filter_keys)
    if unknown:
        raise _missing(unknown[0])
    result = {"relation_type": "sales_order", "candidates": []}
    if not filters or limit <= 0:
        return result
    if extension.order_filters is None:
        raise _missing("order_filters")

    ledger = InventoryLedger()
    try:
        scope = await extension.order_filters(db, ledger, filters)
        if scope is None:
            return result
        related_targets = scope.pop("related_source_targets", ())
        selected_sources = scope.pop("source_targets", None)
        batch_no = filters.get("batch_no")
        weight = filters.get("weight_g")
        end = filters.get("business_date")
        start = end - timedelta(days=int(filters.get("activity_window_days") or 0)) if end else None
        rows = []
        if selected_sources is not None:
            rows = await ledger.shipment_reference_lines(selected_sources, start=start, end=end, **scope)
        elif scope or end or batch_no:
            rows = await ledger.shipment_lines(start=start, end=end, origin_fields=True, **scope)
        rows = [row for row in rows
                if (weight is None or row["stock_uom"] in {"克", "Gram", "g"}
                    and Decimal(str(row["stock_qty"])) == Decimal(str(weight)))
                and (not batch_no or await ledger.origin_batch(row, batch_no))]
        same_source = await ledger.shipment_reference_lines(related_targets)
        def latest(lines):
            return sorted(lines, key=lambda row: (
                str(row["posting_date"]), str(row.get("posting_time") or ""), row["name"], row["detail_name"]),
                reverse=True)[:limit]
        selected = list({row["detail_name"]: row for row in [*latest(rows), *latest(same_source)]}.values())
        candidates = await _shipment_candidates(ledger, selected, filters)
        for row in candidates:
            row["own_waybill_nos"] = waybill_numbers(row.get("lr_no"))
            if filters.get("tracking_no") in row["own_waybill_nos"]:
                row["tracking_no"] = filters["tracking_no"]
        extra = await extension.annotate_orders(db, filters) if extension.annotate_orders else {}
        return {**result, **extra, "candidates": candidates}
    finally:
        await ledger.close()


async def read_latest_capacity_sale(
    db: AsyncSession, *, customer_party_id: int, spec: str, on_or_before: date, returned_quantity_now: int,
    filters: Mapping[str, Any], extension: SalesRelationExtension | None = None,
) -> dict[str, Any]:
    """原单筛选条件由企业扩展转换为原生客户、货品和来源身份。"""
    extension = extension or _NONE
    if extension.return_origins is None:
        raise _missing("return_origins")
    return await extension.return_origins(
        db, customer_party_id=customer_party_id, spec=spec, on_or_before=on_or_before,
        returned_quantity_now=returned_quantity_now, filters=filters,
    )


async def read_order_by_external_item(
    db: AsyncSession, *, filters: Mapping[str, Any], extension: SalesRelationExtension | None = None, limit: int,
) -> dict[str, Any]:
    """按企业自己的外部物品编号（如客户发货编号）找销售；没登记这项扩展明确拒绝。"""

    extension = extension or _NONE
    if extension.external_item_candidates is None:
        raise _missing("external_crystal_id")
    return {
        "relation_type": "sales_order",
        "relation_subtype": "customer_external_crystal_id",
        "candidates": await extension.external_item_candidates(db, filters=filters, limit=limit),
    }


async def read_order_preview(
    db: AsyncSession, *, reference: Mapping[str, str] | None = None, order_id: int | None = None,
) -> dict[str, Any] | None:
    """Read one submitted native shipment line for an exact Owner preview."""
    from backend.modules.inventory.public.erpnext import InventoryLedger

    if reference is not None and (reference.get("doctype") != "Delivery Note"
                                  or not reference.get("name") or not reference.get("line")):
        return None
    if reference is None and order_id is None:
        return None
    ledger = InventoryLedger()
    try:
        targets = [reference] if reference is not None else await ledger.erp.lookup_legacy_reference(
            table="sales_orders", legacy_id=order_id,
        )
        rows = await ledger.shipment_reference_lines(targets)
        if not rows:
            return None
        matches = await _shipment_candidates(ledger, rows, {})
        if order_id is None:
            return matches[0]
        if len(matches) == 1:
            return {**matches[0], "id": order_id, "sales_order_id": order_id}
        return {"sales_order_id": order_id, "candidates": matches}
    finally:
        await ledger.close()


def plan_settled(due_date: date | None, settled_before: date | None) -> bool:
    """计划交期早于计划结清日的算已结清：不再出少发、逾期提醒。结清日是企业配置，没配就都不结清。"""

    return due_date is not None and settled_before is not None and due_date < settled_before


async def read_return_case_candidates(
    db: AsyncSession, *, source_channel: str, source_id: str, thread_source_ids: list[str],
    tracking_no: str | None, po_number: str | None, external_id: str | None,
    extension: SalesRelationExtension | None = None, limit: int,
) -> dict[str, Any]:
    """一条来源能挂的退货单候选（见模块说明），按更新时间倒序最多 ``limit`` 张。"""

    from .return_todos import native_cases

    extension = extension or _NONE
    native = await native_cases()
    if native is None:
        return {"relation_type": "sales_return_case", "relation_subtype": "mail_thread_source", "candidates": []}
    exact_ids = {row.id for row in native if any(
        source.source_channel == source_channel and source.source_id == source_id for source in row.sources
    )}
    subtype = "exact_registered_source" if exact_ids else "mail_thread_source"
    if exact_ids:
        eligible = exact_ids
    elif tracking_no is not None:
        if extension.cases_by_shipment is None:
            raise _missing("tracking_no")
        eligible = set(await extension.cases_by_shipment(db, tracking_no=tracking_no))
        subtype = "original_waybill_sales_batch"
    else:
        eligible = {row.id for row in native if any(
            source.source_channel == source_channel and source.source_id in thread_source_ids for source in row.sources
        )}
    # 同一块晶体（客户晶体编号对上的那一行原发货）已经绑在哪个退货案上，那个案就是候选，开着关着都算；
    # 认晶体不看采购单号，采购单号不同只由模型写备注。
    by_line = (set(await extension.cases_by_shipment(db, external_id=external_id))
               if not exact_ids and external_id is not None and extension.cases_by_shipment is not None else set())
    if by_line - eligible:
        subtype = "original_shipment_line"
    cases = sorted((row for row in native if row.id in by_line or (
        row.id in eligible and (exact_ids or not po_number or row.po_number == po_number))),
                   key=lambda row: (row.updated_at, row.id), reverse=True)[:limit]
    case_ids = [row.id for row in cases]
    items_by_case = {row.id: row.items for row in cases}
    sources_by_case = {row.id: row.sources for row in cases}
    sales_items = (await extension.case_sales_items(db, case_ids=case_ids, external_id=external_id, limit=limit)
                   if case_ids and extension.case_sales_items is not None else {})
    same_po_cases = [
        {"sales_return_case_id": row.id, "po_number": row.po_number, "shipment_num": row.shipment_num,
         "lifecycle_status": row.lifecycle_status, "physical_return_mode": row.physical_return_mode,
         "claimed_weight_g": row.claimed_weight_g, "actual_received_weight_g": row.actual_received_weight_g,
         "source_ids": [source.source_id for source in row.sources]}
        for row in sorted(native, key=lambda case: case.id, reverse=True)
        if po_number and not exact_ids and row.po_number == po_number and row.id not in case_ids
    ][:limit]
    return {
        "relation_type": "sales_return_case",
        "relation_subtype": subtype,
        **({"same_po_cases": same_po_cases} if same_po_cases else {}),
        "candidates": [
            _ordered(_CASE_CANDIDATE, {
                **{name: getattr(row, name) for name in extension.case_columns},
                "sales_return_case_id": row.id, "po_number": row.po_number, "shipment_num": row.shipment_num,
                "lifecycle_status": row.lifecycle_status,
                "physical_return_mode": row.physical_return_mode,
                "inventory_resolution_status": row.inventory_resolution_status,
                "financial_adjustment_status": row.financial_adjustment_status,
                "source_relations": [
                    {
                        "source_channel": source.source_channel, "source_id": source.source_id,
                        "source_role": source.source_role,
                        "matches_current_source": (
                            source.source_channel == source_channel and source.source_id == source_id
                        ),
                    }
                    for source in sources_by_case[int(row.id)][:limit]
                ],
                "items": [
                    _ordered(_CASE_ITEM, {
                        **{name: getattr(item, name) for name in extension.case_item_columns},
                        "item_id": item.id, "item_name": item.item_name, "spec": item.spec,
                        "quantity": item.claimed_quantity, "unit": item.claimed_unit,
                    })
                    for item in items_by_case[int(row.id)][:limit]
                ],
                "sales_items": sales_items.get(int(row.id), []),
            })
            for row in cases
        ],
    }


__all__ = [
    "SalesRelationExtension",
    "read_latest_capacity_sale",
    "read_order_by_external_item",
    "read_order_preview",
    "read_order_relation_candidates",
    "read_return_case_candidates",
    "plan_settled",
]
