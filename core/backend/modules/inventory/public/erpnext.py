"""部署底座的原生库存公共边界；最小通用内核不装载此模块。"""
from collections import defaultdict
from datetime import date, timedelta

from ..erpnext_ledger import (
    InventoryLedger, NAMESPACE, LINE_FIELD, native_document_notes, atomic_stock_entry_plan, follow_deliveries, delivery_ref, batch_label, batch_number,
    build_plan, counted, document_group, entry_type, entry_type_location, inventory_source_links, inventory_wait_keys, map_row,
    masters, movement_reference, pending_plans, opening_quantities, posting_instant, quantity, reconciliation_parts,
    source_content, source_identity, stock_identity, stock_slots, unreadable, warehouse, DELIVERY_PRICES, item_registration,
    registration_code_problem, delivery_source, delivery_hint, source_prefix, waybill_numbers, waybill_fields,
    DELIVERY_LOGISTICS_PREFIX, delivery_instructions, zero_weight_closure_source,
)
from ..review_todos import (
    close_inventory_todo_action, defer_inventory_review, inventory_review_action,
    linked_inventory_todo_action, stocktake_review_proof, sync_inventory_review_todos,
)

__all__ = [
    'InventoryLedger', 'NAMESPACE', 'LINE_FIELD', 'native_document_notes', 'atomic_stock_entry_plan', 'follow_deliveries', 'delivery_ref', 'batch_label', 'batch_number',
    'build_plan', 'counted', 'document_group', 'entry_type', 'entry_type_location', 'inventory_source_links', 'inventory_wait_keys', 'map_row',
    'masters', 'movement_reference', 'pending_plans', 'opening_quantities', 'posting_instant', 'quantity', 'reconciliation_parts',
    'source_content', 'source_identity', 'stock_identity', 'stock_slots', 'unreadable', 'warehouse', 'DELIVERY_PRICES', 'item_registration',
    'registration_code_problem', 'delivery_source', 'delivery_hint', 'source_prefix', 'waybill_numbers', 'waybill_fields',
    'DELIVERY_LOGISTICS_PREFIX', 'delivery_instructions', 'zero_weight_closure_source',
    'linked_inventory_todo_action', 'close_inventory_todo_action',
    'defer_inventory_review', 'inventory_review_action', 'stocktake_review_proof', 'sync_inventory_review_todos',
]


async def read_native_inventory(db, item_kind, item_keys=(), *, as_of=None):
    from backend.kernel.runtime.public import document_catalog
    adapter = document_catalog().adapter(item_kind)
    return await adapter.read_native_inventory(db, item_keys, as_of=as_of)

__all__ += ['read_native_inventory']


async def delivery_waybills(waybills=None, **scope):
    """出到客户、带运单号的发货单（T2，物流认销售的共用读口用）。库存账本没配置（没有原生库存的部署）回空表；读失败照常抛出。"""
    from backend.modules.platform.operations.public import LedgerUnavailable
    from ..erpnext_ledger import ledger_config
    try:
        config = ledger_config()
    except LedgerUnavailable:
        return []
    ledger = InventoryLedger(config=config)
    try:
        return await ledger.delivery_waybills(waybills, **scope)
    finally:
        await ledger.close()

__all__ += ['delivery_waybills']


async def stock_by_selected_specs(*, settings, kind, location, warehouse_type, specs, items, normalize, as_of):
    """按配置的仓库和规格统计日结存。多个货品可以归到一个展示规格。"""
    ledger = InventoryLedger(settings=settings)
    try:
        name = warehouse(await ledger.read_warehouse_settings(), kind, location)
        doc = await ledger.erp.get("Warehouse", name)
        totals = dict.fromkeys(specs, 0)
        if doc.get("warehouse_type") != warehouse_type:
            return totals
        labels = {normalize(spec): spec for spec in specs}
        selected = {}
        for code, item in (await items(ledger)).items():
            identity = item["identity"].split(":", 1)[-1]
            label = labels.get(normalize(identity))
            if label is not None:
                selected[code] = label
        if selected:
            for row in await ledger.balances(codes=list(selected), as_of=as_of):
                if row["warehouse"] == name:
                    totals[selected[row["item_code"]]] += row["quantity"]
        return totals
    finally:
        await ledger.close()


__all__ += ["stock_by_selected_specs"]


async def rank_stock_by_recent_shipments(ledger, rows, *, item_groups, as_of, days):
    """按发货凭证数、最近发货日、发货量、可卖量、总库存和规格排列结存。"""
    recent_orders = defaultdict(set)
    recent_sold_qty = defaultdict(int)
    last_sold_date = defaultdict(str)
    if item_groups:
        start = as_of - timedelta(days=max(days - 1, 0))
        for doctype in ("Delivery Note", "Sales Invoice"):
            child = f"{doctype} Item"
            fields = ["name", "posting_date", f"`tab{child}`.item_code as item_code",
                      f"`tab{child}`.stock_qty as stock_qty"]
            filters = [
                ["company", "=", ledger.config.company], ["docstatus", "=", 1],
                ["is_return", "=", 0], ["is_internal_customer", "=", 0],
                ["posting_date", "between", [start.isoformat(), as_of.isoformat()]],
                [child, "item_code", "in", list(item_groups)], [child, "stock_qty", ">", 0],
            ]
            if doctype == "Sales Invoice":
                filters.append(["update_stock", "=", 1])
                fields.extend(f"`tab{child}`.{field} as {field}" for field in ("delivery_note", "dn_detail"))
            for line in await ledger.erp.list(doctype, fields=fields, filters=filters):
                if line.get("delivery_note") or line.get("dn_detail"):
                    continue
                group = item_groups[line["item_code"]]
                recent_orders[group].add((doctype, line["name"]))
                recent_sold_qty[group] += float(line["stock_qty"])
                last_sold_date[group] = max(last_sold_date[group], line["posting_date"])

    def sales_rank(row):
        group = row["spec"]
        last_day = date.fromisoformat(last_sold_date[group]).toordinal() if last_sold_date[group] else 0
        return (
            -len(recent_orders[group]),
            -last_day,
            -recent_sold_qty[group],
            -row["saleable_quantity"],
            -row["quantity"],
            group,
        )

    return sorted(rows, key=sales_rank)


__all__ += ["rank_stock_by_recent_shipments"]


def native_virtual_location(settings, kind, posting_type, side):
    configured = entry_type_location(settings, kind, posting_type, side) if posting_type else None
    return configured or settings.get("native_virtual_locations", {}).get(kind, {}).get(side, "erpnext_external")


async def submitted_receipt_batches(*, settings, kind, from_location, to_locations, items, day):
    """按配置的入库类型与在手仓库，读取某日已提交入库凭证的（批次展示标号, 原生批号）列表。"""
    from backend.modules.platform.operations.public import LedgerUnavailable

    ledger = InventoryLedger(settings=settings)
    try:
        resolved = await ledger.read_warehouse_settings()
        stock_items = await items(ledger)
        warehouses = sorted({warehouse(resolved, kind, loc) for loc in to_locations} - {None})
        if not stock_items or not warehouses:
            return []
        child = "`tabStock Entry Detail`"
        rows = await ledger.erp.list("Stock Entry", fields=[
            "name", "stock_entry_type", f"{child}.name as detail_name",
            f"{child}.s_warehouse as s_warehouse", f"{child}.serial_and_batch_bundle as serial_and_batch_bundle",
            f"{child}.item_code as item_code", f"{child}.batch_no as batch_no",
        ], filters=[
            ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["posting_date", "=", day.isoformat()],
            ["purpose", "=", "Material Receipt"],
            ["items.t_warehouse", "in", warehouses], ["items.item_code", "in", sorted(stock_items)],
        ])
        batches = []
        for row in rows:
            if row.get("s_warehouse") or row["item_code"] not in stock_items:
                continue
            if native_virtual_location(resolved, kind, row["stock_entry_type"], "from") != from_location:
                continue
            if row.get("batch_no"):
                row_batches = [str(row["batch_no"])]
            elif bundle := row.get("serial_and_batch_bundle"):
                doc = await ledger.erp.get("Serial and Batch Bundle", bundle)
                entries = doc.get("entries")
                if not entries:
                    raise LedgerUnavailable("入库批次包没有明细")
                row_batches = dict.fromkeys(str(entry["batch_no"]) for entry in entries if entry.get("batch_no"))
            else:
                continue
            for batch in row_batches:
                batches.append((batch_label(batch, row["item_code"]).partition("@")[0], batch))
        return batches
    finally:
        await ledger.close()


__all__ += ["native_virtual_location", "submitted_receipt_batches"]
