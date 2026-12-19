"""Build, submit and read the existing ERPNext subcontracting documents."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from backend.kernel.runtime.public import SourceKey, is_preview_only
from backend.modules.inventory.public.erpnext import waybill_numbers
from backend.modules.platform.operations.public import LedgerError, base_key, call_ledger_method

from .erpnext_stock_adapter import _business_clock

ORDER = "Subcontracting Order"
RECEIPT = "Subcontracting Receipt"
METHOD = "bizhub_erp.subcontracting.apply"


@dataclass(frozen=True)
class DispatchLine:
    supplier: str
    day: str
    item_code: str
    warehouse: str
    quantity: int
    spec: str
    waybills: tuple[str, ...]
    masters: list[dict]


def source_key(source, *, receipt=False):
    return f"subcontracting:{'receive' if receipt else 'send'}:{source.text()}"


async def dispatch_request(command, lines, *, source_warehouse, supplier_warehouse, default_rate, fee_item, price_rows):
    groups = defaultdict(lambda: {"rows": defaultdict(int), "waybills": [], "masters": {}, "specs": {}})
    for line in lines:
        group = groups[line.supplier, line.day]
        group["rows"][line.item_code, line.warehouse] += line.quantity
        group["specs"][line.item_code] = line.spec
        group["waybills"].extend(line.waybills)
        for action in line.masters:
            group["masters"][action["doctype"], action["name"]] = action

    prefix = source_key(command.source)
    results = []
    for index, ((vendor, day), group) in enumerate(sorted(groups.items()), start=1):
        rows = await price_rows(vendor, day, [{"item_code": code, "warehouse": target, "qty": qty}
                                               for (code, target), qty in sorted(group["rows"].items())],
                                group["specs"])
        results.append({
            "source_key": f"{prefix}:{index}", "bizhub_source": f"{command.doc_type}:{command.source.text()}",
            "supplier": vendor, "transaction_date": day, "rate": default_rate,
            "fee_item": await fee_item(vendor), "items": rows,
            "source_warehouse": source_warehouse, "supplier_warehouse": supplier_warehouse,
            "waybill_no": ", ".join(dict.fromkeys(group["waybills"])) or None,
            "masters": list(group["masters"].values()),
        })
    return {"operation": "dispatch", "source_prefix": prefix, "groups": results}


async def write_subcontracting(db, open_ledger, prepare, *, dry_run, submitted_at, remarks):
    dry_run = dry_run or is_preview_only()
    posting_time = _business_clock(submitted_at)
    ledger = open_ledger()
    try:
        await ledger.read_warehouse_settings()
        action, message_id = await prepare(ledger)
        groups = action["groups"] if action["operation"] == "dispatch" else (action,)
        for group in groups:
            group["posting_time"] = posting_time
        request = {**action, "company": ledger.config.company, "remarks": remarks,
                   "evidence_message_ids": [message_id] if message_id else []}
    finally:
        await ledger.close()
    result = await call_ledger_method(open_ledger, METHOD, request, preview=dry_run, db=db)
    if result.get("status") == "needs_review":
        return result
    docs = result["docs"]
    groups = [docs] if action["operation"] == "receive" else list(docs.values())
    unchanged = result["status"] == "already_done"
    output = {
        "created": result["created"], "cancelled": 0, "unchanged": len(groups) if unchanged else 0,
        "requests": 0 if unchanged else 1, "documents": [name for group in groups for name in group.values()],
        "subcontracting_order": docs.get("subcontracting_order"), "native_documents": docs,
    }
    if "receipt_plan" in result:
        output["receipt_plan"] = result["receipt_plan"]
    return output


async def read_sources(open_ledger, *, sources, receipt, receipt_suffix, include_receipt_order, conflict_code):
    ledger = open_ledger()
    try:
        refs = []
        for source in sources:
            if receipt:
                if ":" not in source.ref and not receipt_suffix:
                    continue
                receipt_source = source if ":" in source.ref else SourceKey(source.kind, f"{source.ref}:{receipt_suffix}")
                key = source_key(receipt_source, receipt=True)
            else:
                key = source_key(source)
            doctype, day = (RECEIPT, "posting_date") if receipt else (ORDER, "transaction_date")
            rows = await ledger.erp.list(doctype, fields=["name", "docstatus", "bizhub_source_key", day], filters=[
                ["company", "=", ledger.config.company], ["bizhub_source_key", "like", key + ("%" if receipt else ":%")],
            ])
            for row in rows:
                recorded_key = base_key(row["bizhub_source_key"])
                same_source = recorded_key == key if receipt else recorded_key.startswith(key + ":")
                if not same_source or row["docstatus"] not in {1, 2}:
                    continue
                if receipt and include_receipt_order and row["docstatus"] == 1:
                    document = await ledger.erp.get(doctype, row["name"])
                    if document["docstatus"] != 1:
                        continue
                    orders = {line["subcontracting_order"] for line in document.get("items") or []}
                    if len(orders) != 1:
                        raise LedgerError(f"{conflict_code}：同来源委外收货缺少唯一关联订单")
                    row["subcontracting_order"], = orders
                refs.append({**row, "doctype": doctype, "posting_date": row[day]})
        return refs
    finally:
        await ledger.close()


async def read_order_lines(ledger, *, supplier_warehouse, outcomes_by_warehouse, outstanding_method,
                           vendor=None, order=None, waybills=None, business_date=None):
    """One native projection for candidates, cards, fees, logistics and the dashboard."""
    company = ledger.config.company
    filters = [["company", "=", company], ["docstatus", "=", 1], ["supplier_warehouse", "=", supplier_warehouse]]
    if vendor:
        filters.append(["supplier", "=", vendor])
    if order:
        filters.append(["name", "=", order])
    if business_date:
        filters.append(["transaction_date", "<=", str(business_date)])
    stocks = await ledger.erp.list("Stock Entry", fields=[
        "name", "subcontracting_order", "bizhub_stock_waybill", "remarks",
    ], filters=[["company", "=", company], ["docstatus", "=", 1], ["purpose", "=", "Send to Subcontractor"],
                ["subcontracting_order", "is", "set"], *([["subcontracting_order", "=", order]] if order else [])])
    sent = defaultdict(list)
    for stock in stocks:
        sent[stock["subcontracting_order"]].append(stock)
    if waybills is not None:
        wanted = {str(value).strip().upper() for value in waybills}
        names = sorted(name for name, rows in sent.items()
                       if any(wanted.intersection(waybill_numbers(row.get("bizhub_stock_waybill"))) for row in rows))
        if not names:
            return []
        filters.append(["name", "in", names])
    child = "`tabSubcontracting Order Item`"
    details = ("item_code", "qty", "received_qty", "warehouse", "purchase_order_item")
    rows = await ledger.erp.list(ORDER, fields=[
        "name", "supplier", "transaction_date", "status", "purchase_order", "bizhub_source_key", "bizhub_source",
        f"{child}.name as order_item", *(f"{child}.{field} as {field}" for field in details),
    ], filters=filters, order_by="transaction_date desc, name desc")
    if not rows:
        return []
    transit = await ledger.erp.call(outstanding_method, warehouse=supplier_warehouse,
                                    as_of=str(business_date) if business_date else None)
    child = "`tabSubcontracting Receipt Item`"
    receipts = await ledger.erp.list(RECEIPT, fields=[
        "name", "posting_date", f"{child}.name as receipt_item",
        *(f"{child}.{field} as {field}" for field in (
            "subcontracting_order_item", "warehouse", "qty", "rejected_qty", "rejected_warehouse", "process_loss_qty")),
    ], filters=[["company", "=", company], ["docstatus", "=", 1],
                ["Subcontracting Receipt Item", "subcontracting_order", "in", sorted({row["name"] for row in rows})],
                *([["posting_date", "<=", str(business_date)]] if business_date else [])])
    by_line = defaultdict(list)
    for row in receipts:
        by_line[row["subcontracting_order_item"]].append(row)
    result = []
    for row in rows:
        outstanding = transit.get(row["order_item"])
        if outstanding is None:
            continue
        order_stocks = sent[row["name"]]
        waybill_stock_entries = defaultdict(list)
        for stock in order_stocks:
            for number in waybill_numbers(stock.get("bizhub_stock_waybill")):
                waybill_stock_entries[number].append(stock["name"])
        notes = "；".join(dict.fromkeys(stock["remarks"] for stock in order_stocks if stock.get("remarks")))
        outcomes = defaultdict(Decimal)
        related = by_line[row["order_item"]]
        for received in related:
            for quantity, target in (("qty", "warehouse"), ("rejected_qty", "rejected_warehouse")):
                if outcome := outcomes_by_warehouse.get(received.get(target)):
                    outcomes[outcome] += Decimal(str(received.get(quantity) or 0))
            outcomes["loss"] += Decimal(str(received.get("process_loss_qty") or 0))
        result.append({
            **row, "subcontracting_order": row["name"], "sent_quantity": Decimal(str(row["qty"] or 0)),
            "remaining_quantity": Decimal(str(outstanding["remaining_quantity"])),
            "reported_quantity_limit": Decimal(str(outstanding["reported_quantity_limit"])),
            "direct_ship_offset": Decimal(str(outstanding["direct_ship_offset"])), "outcomes": outcomes,
            "received_date": max((receipt["posting_date"] for receipt in related), default=None),
            "receipt_ids": sorted({receipt["name"] for receipt in related}),
            "waybills": list(waybill_stock_entries), "waybill_stock_entries": dict(waybill_stock_entries),
            "notes": notes or None, "source": row.get("bizhub_source"),
            "stock_entry": order_stocks[0]["name"] if len(order_stocks) == 1 else None,
            "output_treatment_state": outcomes_by_warehouse.get(row["warehouse"]),
        })
    return result
