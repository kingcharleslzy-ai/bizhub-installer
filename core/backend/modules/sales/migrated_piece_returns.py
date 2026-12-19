"""Recognize an already posted piece return from its original delivery and migration evidence."""

import json
from datetime import datetime
from types import SimpleNamespace

from backend.kernel.runtime.public import finite_decimal


def require(condition):
    if not condition:
        from backend.modules.platform.operations.public import LedgerError

        raise LedgerError("搬迁退货的来源、原行或已过账内容无法唯一核实，请复核，账未改动。")


async def archived_row(erp, file, table):
    payload = await erp.read_private_file(file["file_url"])
    require(payload)
    archive = json.loads(payload)
    require(isinstance(archive, dict))
    key = str(archive.get("key") or "").removeprefix("opening:")
    rows = [s.get("original") for s in (archive.get("sources") or ()) if isinstance(s, dict) and s.get("key") == key]
    require(len(rows) == 1 and isinstance(rows[0], dict) and rows[0].get("id")
            and key == f'{table}:{rows[0]["id"]}' and archive["key"] == f"opening:{key}")
    return rows[0], archive


async def _require_no_prior_return(erp, targets):
    """A source pointing to return evidence cannot start a new return on an unproven line."""
    for target in targets:
        require(not str((target.get("line") or {}).get("key") or "").startswith("slice_sales_return_outcomes:"))
        dt = target["doctype"]
        if dt in {"Delivery Note", "Sales Invoice", "ToDo"}:
            doc = await erp.get(dt, target["name"], live=True)
            if dt == "ToDo":
                require(not str(doc.get("bizhub_todo_key") or "").startswith("sales-return-case:"))
            else:
                require(not doc.get("is_return"))


async def find_receipt(ledger, message_id, ref, *, candidate=False):
    if not message_id or not ref or not ref.get("line"):
        return None
    erp = ledger.erp
    targets = await erp.lookup_legacy_reference(source_kind="wechat", source_id=message_id)
    if ref.get("doctype") != "Delivery Note":
        if not candidate:
            await _require_no_prior_return(erp, targets)
        return None
    original = await erp.get("Delivery Note", ref["name"], live=True)
    original_line = next((row for row in original["items"] if row["name"] == ref["line"]), {})
    require(original["docstatus"] == 1 and not original["is_return"]
            and original["company"] == ledger.config.company and original_line)
    legacy_order = original_line.get("bizhub_line_key")
    if (not str(original.get("bizhub_source_key") or "").startswith("opening:")
            and not str(legacy_order or "").startswith("sales_orders:")):
        if not candidate:
            await _require_no_prior_return(erp, targets)
        return None
    linked = await erp.list("Delivery Note", fields=["name", "bizhub_source_key"], live=True, filters=[
        ["company", "=", ledger.config.company], ["return_against", "=", ref["name"]], ["is_return", "=", 1],
    ])
    message_receipts = {t["name"] for t in targets if t["doctype"] == "Delivery Note"}
    linked_names = {row["name"] for row in linked}
    names = message_receipts | linked_names
    expected = {row["name"] for row in linked if row["name"] in message_receipts
                and str(row.get("bizhub_source_key") or "").startswith("opening:sales_return_case_items:")}
    files = await erp.list("File", fields=["attached_to_name", "file_url", "bizhub_source_key"], live=True, filters=[
        ["attached_to_doctype", "=", "Delivery Note"], ["attached_to_name", "in", sorted(names)],
        ["is_private", "=", 1], ["bizhub_source_key", "like", "opening:slice_sales_returns:%"],
    ]) if names else []
    matches = []
    proven = set()
    historical_source = False
    for file in files:
        head, archive = await archived_row(erp, file, "slice_sales_returns")
        require(archive["key"] == file["bizhub_source_key"])
        if str(head.get("source_wechat_message_id")) != str(message_id):
            continue
        historical_source = True
        name = file["attached_to_name"]
        order_key = f"sales_orders:{head.get('sales_order_id')}"
        if name not in linked_names and legacy_order != order_key:
            continue
        require(name in message_receipts)
        doc = await erp.get("Delivery Note", name, live=True)
        require(doc["name"] == name and doc["docstatus"] == 1 and doc["company"] == ledger.config.company
                and doc["is_return"] and doc["return_against"] == ref["name"]
                and str(doc.get("bizhub_source_message") or message_id) == str(message_id))
        proven.add(name)
        require(all(row.get("dn_detail") for row in doc["items"]))
        same_line = any(row["dn_detail"] == ref["line"] for row in doc["items"])
        require(same_line == (legacy_order == order_key))
        if same_line:
            matches.append((doc, head))
    require(expected <= proven and len(matches) <= 1)
    if not matches and not candidate:
        require(not historical_source)
        await _require_no_prior_return(erp, targets)
    return matches[0] if matches else None


async def stock_replay(ledger, doc, *, unit, source_label):
    line, = doc.lines
    ref = line["return_origin"]
    match = await find_receipt(ledger, doc.header["source_message_id"], ref)
    require(match and not await ledger.source_documents(source_label))
    receipt, head = match
    require(receipt["name"] == doc.header["migrated_return_receipt"] and len(receipt["items"]) == 1)
    item, = receipt["items"]
    require(item.get("bizhub_line_key") and receipt["bizhub_source_key"] == f"opening:{item['bizhub_line_key']}")
    day = str(doc.business_date)
    require(receipt["customer"] == line["customer_name"] and str(receipt["posting_date"]) == day == head["return_date"]
            and item["item_code"] == line["return_item_code"] and item["stock_uom"] == unit
            and item["dn_detail"] == ref["line"] and item.get("warehouse")
            and (not line.get("return_batch") or item.get("batch_no") == line["return_batch"])
            and finite_decimal(item.get("stock_qty")) == -line["returned_quantity"]
            and line["returned_quantity"] == head.get("returned_quantity"))
    require(head["receivable_adjustment_status"] == doc.header["receivable_adjustment_status"])
    if head["receivable_adjustment_status"] == "confirmed":
        require(finite_decimal(head.get("receivable_adjustment")) == finite_decimal(doc.header["receivable_adjustment"]))

    targets = await ledger.erp.lookup_legacy_reference(table="slice_sales_returns", legacy_id=head["id"])
    deliveries = [t["name"] for t in targets if t["doctype"] == "Delivery Note"]
    require(deliveries == [receipt["name"]] and all(t["docstatus"] == 1 for t in targets))
    documents = [("Delivery Note", receipt)]
    outcomes = {}
    for target in targets:
        if target["doctype"] == "Delivery Note":
            continue
        require(target["doctype"] == "Stock Entry")
        proof = target.get("line") or {}
        key = proof.get("key", "")
        table, _, identity = key.partition(":")
        require(table == "slice_sales_return_outcomes" and identity.isdecimal() and proof.get("parentfield") == "items")
        name = target["name"]
        stock = await ledger.erp.get("Stock Entry", name, live=True)
        require(stock["name"] == name and stock["docstatus"] == 1 and stock["company"] == receipt["company"]
                and str(stock["posting_date"]) == day
                and stock["bizhub_source_key"] == f"opening:{key}" and len(stock["items"]) == 1)
        posted, = stock["items"]
        require(posted["name"] == proof["name"] and posted["bizhub_line_key"] == key
                and posted["item_code"] == item["item_code"] and posted["stock_uom"] == item["stock_uom"]
                and posted["s_warehouse"] == item["warehouse"])
        files = await ledger.erp.list("File", live=True, fields=["file_url"], filters=[
            ["attached_to_doctype", "=", "Stock Entry"], ["attached_to_name", "=", name],
            ["is_private", "=", 1], ["file_name", "=", f"legacy-{table}-{identity}.json"],
        ])
        require(len(files) == 1)
        outcome, archive = await archived_row(ledger.erp, files[0], table)
        require(archive["key"] == stock["bizhub_source_key"] and outcome["slice_sales_return_id"] == head["id"])
        require(len(archive.get("entry", {}).get("items", ())) == 1)
        expected, = archive["entry"]["items"]
        kind = outcome["outcome_kind"]
        require(kind not in outcomes and stock["purpose"] == archive["entry"]["purpose"]
                and all(posted.get(k) == expected.get(k) for k in ("item_code", "s_warehouse", "t_warehouse", "bizhub_line_key"))
                and finite_decimal(posted.get("transfer_qty")) == outcome["quantity"]
                and finite_decimal(posted.get("qty")) == finite_decimal(expected.get("qty")) == outcome["quantity"])
        require((outcome.get("inventory_event_ref") or "") ==
                (doc.header["outcome_details"].get(kind, {}).get("inventory_event_ref") or ""))
        outcomes[kind] = outcome["quantity"]
        documents.append(("Stock Entry", stock))
    if not outcomes and head.get("status") == "pending_inspection":
        outcomes["pending_inspection"] = head["returned_quantity"]
    require(outcomes == dict(line["outcomes"]))
    return documents


async def settled_case(ledger, doc, receipt_name):
    """Read the original case identity and its posted financial result without creating a task."""
    from .piece_returns import PENDING, as_dict

    line, = doc.lines
    if PENDING in dict(line["outcomes"]):
        return None
    erp = ledger.erp
    receipt = await erp.get("Delivery Note", receipt_name, live=True)
    require(receipt["docstatus"] == 1 and len(receipt["items"]) == 1)
    item, = receipt["items"]
    origin = line["return_origin"]
    require(receipt["is_return"] and receipt["company"] == ledger.config.company
            and receipt["customer"] == line["customer_name"] and receipt["return_against"] == origin["name"]
            and item["dn_detail"] == origin["line"] and item["item_code"] == line["return_item_code"])
    credits = await erp.list("Sales Invoice", fields=["name"], live=True, filters=[
        ["company", "=", receipt["company"]], ["customer", "=", receipt["customer"]],
        ["is_return", "=", 1], ["docstatus", "=", 1], ["Sales Invoice Item", "dn_detail", "=", item["name"]],
    ])
    names = {credit["name"] for credit in credits}
    require(len(names) == 1)
    credit = await erp.get("Sales Invoice", next(iter(names)), live=True)
    require(credit["docstatus"] == 1 and credit["is_return"] and credit["return_against"]
            and credit["company"] == receipt["company"] and credit["customer"] == receipt["customer"]
            and len(credit["items"]) == 1 and not credit.get("update_stock"))
    red, = credit["items"]
    require(red["dn_detail"] == item["name"] and red["delivery_note"] == receipt_name
            and red["item_code"] == item["item_code"] and red["stock_uom"] == item["stock_uom"]
            and red["bizhub_line_key"] == item["bizhub_line_key"]
            and 0 < -finite_decimal(red["stock_qty"]) <= line["returned_quantity"])
    original = await erp.get("Sales Invoice", credit["return_against"], live=True)
    require(original["docstatus"] == 1 and not original["is_return"] and original["company"] == receipt["company"]
            and original["customer"] == receipt["customer"] and any(
                row["name"] == red["sales_invoice_item"] and row["dn_detail"] == origin["line"]
                and row["delivery_note"] == origin["name"] and row["item_code"] == item["item_code"]
                for row in original["items"]))
    amount = -finite_decimal(credit["grand_total"])
    require(amount > 0)
    header = doc.header
    if header["receivable_adjustment_status"] == "confirmed":
        require(amount == finite_decimal(header["receivable_adjustment"]))

    key = item["bizhub_line_key"]
    table, _, identity = key.partition(":")
    require(table == "sales_return_case_items" and identity.isdecimal())
    # The archived item only supplies the old case number. ERPNext vouchers supply all settlement facts.
    files = await erp.list("File", fields=["file_url"], live=True, filters=[
        ["attached_to_doctype", "=", "Delivery Note"], ["attached_to_name", "=", receipt_name],
        ["is_private", "=", 1], ["bizhub_source_key", "=", f"opening:{key}"],
    ])
    require(len(files) == 1)
    archived, archive = await archived_row(erp, files[0], table)
    require(archive["key"] == f"opening:{key}" and archived.get("sales_return_case_id"))
    stamp = archived.get("created_at")
    details = header["outcome_details"]
    row = SimpleNamespace(
        id=archived["sales_return_case_id"], sales_order_id=line["sales_order_id"], return_origin=origin,
        return_date=doc.business_date, returned_quantity=line["returned_quantity"], status="resolved",
        receivable_adjustment=amount, receivable_adjustment_status="confirmed", source_kind=header["source_kind"],
        source_ref=header["source_ref"], source_document_id=header.get("source_document_id"),
        notes=header["notes"], confirmed_by=header["confirmed_by"],
        confirmed_at=datetime.fromisoformat(stamp) if stamp else None,
        outcomes=[SimpleNamespace(outcome_kind=kind, quantity=quantity, notes=details[kind]["notes"],
                                  inventory_event_ref=details[kind]["inventory_event_ref"])
                  for kind, quantity in sorted(line["outcomes"])],
    )
    return {**as_dict(row, source_fields={"source_wechat_message_id": header["source_message_id"]}),
            "settled_credit_note": credit["name"]}
