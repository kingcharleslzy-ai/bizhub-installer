"""ERPNext lifecycle for the inventory Owner's registered duty-desk tasks."""

import json
import logging
import re
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from html import escape

from backend.kernel.runtime.public import decode_comment_payload
from backend.modules.platform.operations.public import ErpClient, LedgerError, LedgerUnavailable, fingerprint

from .erpnext_ledger import LINE_FIELD, InventoryLedger, ledger_config


def _rules(registry):
    return {kind: rule["native_todo"] for kind, rule in registry.duty_desk_event_kinds().items()
            if "native_todo" in rule}


def _action(rule, key, items):
    return {"op": "sync_todos", "scope": rule["scope"], "roles": rule["roles"],
            "keys": [key], "items": items, "reopen_closed": False}


def linked_inventory_todo_action(scope, key, *, description, reference, business_date):
    """One native ToDo per source. The duty role receives the same numbered task."""
    from backend.config import settings

    item = {"key": key, "description": description, "date": business_date.isoformat(),
            "status": "Open", "reference_doctype": reference[0], "reference_name": reference[1]}
    return {**_action({"scope": scope, "roles": [settings.erpnext_duty_desk_role]}, key, [item]), "reopen_after": {}}


def close_inventory_todo_action(todo, note):
    return {"op": "resolve_todo", "key": todo["bizhub_todo_key"], "outcome": "close",
            "note": note, "expected": {todo["name"]: todo["modified"]}, "require_open": True}


async def inventory_review_action(db, document_id, *, kind, identity, message, points,
                                  proof, reference=None, preview=False):
    """Report the inventory review event to ERPNext."""
    from backend.architecture.profile_registry import get_runtime_registry

    _ = (db, document_id, points, preview)
    rule = _rules(get_runtime_registry())[kind]
    # Keep the already published price/return key. Other identities can exceed
    # the native ToDo Data field's limit, especially a stocktake with a content digest.
    subject = identity if kind == "sales_price_return_review" else fingerprint(identity)
    key = f"{rule['scope']}:{kind}:{subject}"
    if kind == "sales_price_return_review" or (kind == "return_receivable_review" and "source" not in proof):
        message += f" 请在正式调整单的备注中写入待办编号 {key}。"
    # Keep the check inputs on the native ToDo. Frappe preserves data attributes
    # when sanitizing Text Editor fields.
    evidence = escape(json.dumps(proof, ensure_ascii=False, separators=(",", ":")))
    item = {"key": key, "status": rule["status"],
            "description": f'<p data-bizhub-review="{evidence}">{escape(message)}</p>'}
    if reference:
        item.update(reference_doctype=reference[0], reference_name=reference[1])
    return _action(rule, key, [item])


async def defer_inventory_review(db, document_id, **finding):
    from backend.kernel.runtime.public import defer_external_batch, is_preview_only

    if not is_preview_only():
        action = await inventory_review_action(db, document_id, **finding)
        defer_external_batch(db, "inventory-review-todos", [action], ErpClient.apply_configured)


def stocktake_review_proof(points):
    return {"points": [[point["item_code"], point["warehouse"], point["batch_no"] or ""]
                       for point in points],
            "confirmed": bool(points) and all(point["identity_status"] == "confirmed" for point in points)}


async def _stocktake_done(ledger, proof, todo):
    if not proof["confirmed"]:
        return False
    points = {tuple(point) for point in proof["points"]}
    rows = await ledger.reconciliation_details(codes=sorted({item for item, _, _ in points}), with_bundles=True)
    # A count that already existed when the request was raised is not its answer.
    opened = str(todo["creation"])
    reconciled = [row for row in rows if row.get("creation") and str(row["creation"]) >= opened
                  and str(row["posting_date"]) >= opened[:10]
                  and not str(row.get("bizhub_source_key") or "").startswith("bos:inventory:opening:")]
    batches = defaultdict(set)
    bundles = {row["serial_and_batch_bundle"] for row in reconciled if row.get("serial_and_batch_bundle") and not row.get("batch_no")}
    if bundles:
        entries = await ledger.erp.list("Serial and Batch Bundle", fields=["name", "`tabSerial and Batch Entry`.batch_no as batch_no"],
            filters=[["name", "in", sorted(bundles)], ["docstatus", "=", 1], ["is_cancelled", "=", 0]])
        for entry in entries:
            if entry.get("batch_no"):
                batches[entry["name"]].add(entry["batch_no"])
    counted = {(row["item_code"], row["warehouse"], batch) for row in reconciled
               for batch in ([row["batch_no"]] if row.get("batch_no") else
                             batches[row["serial_and_batch_bundle"]] if row.get("serial_and_batch_bundle") else [""])}
    return bool(points) and points <= counted


async def _unit_done(ledger, proof, todo):
    return (await ledger.item_uom_factors(proof["item"])).get(proof["unit"], Decimal(0)) > 0


async def _delivery_done(ledger, proof, todo):
    heads = await ledger.erp.list("Delivery Note", fields=["name"], filters=[
        ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["is_return", "=", 0],
        ["customer", "=", proof["customer"]], ["bizhub_source_key", "like", proof["source"] + "%"],
    ])
    lines, matches = {tuple(line) for line in proof["lines"]}, []
    for head in heads:
        for row in (await ledger.erp.get("Delivery Note", head["name"]))["items"]:
            if (row.get(LINE_FIELD), row["item_code"]) in lines:
                matches.append(row)
    if (not lines or lines != {(row[LINE_FIELD], row["item_code"]) for row in matches}
            or not all(row.get("against_sales_order") and row.get("so_detail") for row in matches)):
        return False
    for order in {row["against_sales_order"] for row in matches}:
        doc = await ledger.erp.get("Sales Order", order)
        if (int(doc["docstatus"]) != 1 or doc["customer"] != proof["customer"]
                or (proof["po"] and doc.get("po_no") != proof["po"])):
            return False
        if {row["so_detail"] for row in matches if row["against_sales_order"] == order} - {
                item["name"] for item in doc["items"]}:
            return False
    return True


async def _adjustment_done(ledger, proof, todo):
    key = todo["bizhub_todo_key"]
    filters = [["company", "=", ledger.config.company], ["docstatus", "=", 1],
               ["customer", "=", proof["customer"]]]
    if invoice := proof.get("invoice"):
        if not proof["differences"]:
            original = await ledger.erp.get("Sales Invoice", invoice)
            rates = {item["name"]: Decimal(str(item["rate"])) for item in original["items"]}
            return (int(original["docstatus"]) == 1 and bool(int(original.get("bizhub_estimated") or 0)) == proof["estimated"]
                    and all(rates.get(name) == Decimal(rate) for name, rate in proof["rates"].items()))
        filters.append(["return_against", "=", invoice])
    elif source := proof.get("source"):
        notes = await ledger.erp.list("Delivery Note", fields=["name"], filters=[
            *filters, ["is_return", "=", 1], ["bizhub_source_key", "like", source + "%"],
        ])
        details = {}
        for note in notes:
            doc = await ledger.erp.get("Delivery Note", note["name"])
            for item in doc["items"]:
                if item.get(LINE_FIELD) == proof["line"] and item["item_code"] == proof["item"] and item["uom"] == proof["unit"]:
                    details[item["name"]] = Decimal(str(item["qty"]))
        if not details or -sum(details.values()) != Decimal(proof["quantity"]):
            return False
        credits = await ledger.erp.list("Sales Invoice", fields=["name"], filters=[
            *filters, ["is_return", "=", 1], ["items.dn_detail", "in", list(details)],
        ])
        credited = defaultdict(Decimal)
        for credit in {row["name"] for row in credits}:
            doc = await ledger.erp.get("Sales Invoice", credit)
            if doc.get("return_against") and Decimal(str(doc["total"])) < 0:
                for item in doc["items"]:
                    if item.get("dn_detail") in details:
                        credited[item["dn_detail"]] += Decimal(str(item["qty"]))
        return dict(credited) == details
    else:
        filters.append(["is_return", "=", 1])
    rows = await ledger.erp.list("Sales Invoice", fields=["name", "remarks", "bizhub_source_key",
                                 "is_return", "is_debit_note", "return_against", "total", "update_stock"],
                                 filters=filters, or_filters=[["remarks", "like", f"%{key}%"],
                                                              ["bizhub_source_key", "like", f"{key}:%"]])
    adjusted = defaultdict(Decimal)
    marker = re.compile(r"(?<![\w:-])" + re.escape(key) + r"(?![\w:-])", re.ASCII)
    for row in rows:
        linked = (marker.search(row.get("remarks") or "") or
                  (row.get("bizhub_source_key") or "").rsplit(":", 1)[0] == key)
        if not linked or not row.get("return_against") or int(row.get("update_stock") or 0):
            continue
        if invoice:
            amount = Decimal(str(row["total"]))
            if amount > 0 and int(row.get("is_debit_note") or 0):
                adjusted["debit"] += amount
            elif amount < 0 and int(row.get("is_return") or 0):
                adjusted["credit"] += amount
        else:
            doc = await ledger.erp.get("Sales Invoice", row["name"])
            back = sum((-Decimal(str(item["qty"])) for item in doc["items"]
                        if item["item_code"] == proof["item"] and item["uom"] == proof["unit"]), Decimal(0))
            if back == Decimal(proof["quantity"]) and Decimal(str(row["total"])) < 0:
                return True
    return bool(invoice and {key: amount.quantize(Decimal("0.01")) for key, amount in adjusted.items()} ==
                {key: Decimal(amount) for key, amount in proof["differences"].items()})


_COMPLETION = {
    "inventory_stocktake_review": _stocktake_done,
    "inventory_unit_conversion_review": _unit_done,
    "delivery_order_line_review": _delivery_done,
    "return_receivable_review": _adjustment_done,
    "sales_price_return_review": _adjustment_done,
}
_PROOF = re.compile(r'\bdata-bizhub-review="([^"]+)"')


async def sync_inventory_review_todos(db, *, module=None, record_type=None):
    """Check open ERPNext tasks from the existing attention lifecycle, including native Desk corrections."""
    from backend.config import settings
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.kernel.runtime.public import is_preview_only

    if module not in (None, "inventory", "sales") or is_preview_only() or not settings.erpnext_base_url:
        return
    rules = _rules(get_runtime_registry())
    scopes = defaultdict(dict)
    for kind, rule in rules.items():
        if kind in _COMPLETION:
            scopes[rule["scope"]][kind] = rule
    try:
        ledger = InventoryLedger(config=ledger_config())
        try:
            actions, checked = [], set()
            for scope, kinds in scopes.items():
                rows = await ledger.erp.list("ToDo", fields=["bizhub_todo_key", "description", "creation"], filters=[
                    ["bizhub_todo_key", "like", f"{scope}:%"], ["status", "=", "Open"]])
                for todo in rows:
                    key = todo["bizhub_todo_key"]
                    parts = key.split(":", 2)
                    if len(parts) != 3:
                        continue
                    _, kind, _ = parts
                    if kind not in kinds or key in checked:
                        continue
                    checked.add(key)
                    match = _PROOF.search(todo["description"] or "")
                    if not match:
                        continue
                    try:
                        done = await _COMPLETION[kind](ledger, decode_comment_payload(match[1]), todo)
                    except (LedgerError, KeyError, TypeError, ValueError, InvalidOperation) as error:
                        logging.getLogger(__name__).warning("Inventory ToDo evidence unreadable for %s: %s", kind, type(error).__name__)
                        continue
                    if done:
                        actions.append(_action(kinds[kind], key, []))
            if actions:
                await ledger.erp.apply(actions)
        finally:
            await ledger.close()
    except (LedgerError, LedgerUnavailable) as error:
        logging.getLogger(__name__).warning("Inventory ToDo sync failed: %s", type(error).__name__)
