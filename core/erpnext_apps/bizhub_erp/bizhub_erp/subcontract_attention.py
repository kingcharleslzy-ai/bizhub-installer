"""In-transaction guard preventing subcontracting service invoices from exceeding billable receipts."""

import frappe

from bizhub_erp.ledger_apply import BusinessRuleRejected, _is_frozen_migration
from bizhub_erp.native_attention import day, settings_for
from bizhub_erp.stock_attention import quantity

ORDER = "Subcontracting Order"
RECEIPT_ITEM = "Subcontracting Receipt Item"
INVOICE_ITEM = "Purchase Invoice Item"


def _uses_rule(doc, config):
    covered = config.get("coveredSuppliers")
    return (doc.get("transaction_date") and day(doc.transaction_date) >= day(config["from"])
            and (not covered or doc.supplier in covered))


def _overbilled_reason(doc, config, invoice):
    if doc.docstatus != 1 or not doc.get("purchase_order") or not _uses_rule(doc, config):
        return None
    over = []
    abbr = frappe.db.get_value("Company", doc.company, "abbr")
    suffix = f" - {abbr}" if abbr else ""
    extras = {name + suffix for name in config.get("extraBillableWarehouseNames", {}).get(doc.supplier, [])}
    for row in (doc.get("items") or []):
        if not row.get("purchase_order_item"):
            continue
        billable_warehouses = {row.warehouse, *extras} - {None, ""}
        if not billable_warehouses:
            continue
        proposed = [line for line in (invoice.get("items") or [])
                    if line.get("purchase_order") == doc.purchase_order and line.get("po_detail") == row.purchase_order_item]
        if not proposed:
            continue
        received = sum((quantity(value) for value in frappe.db.get_values(RECEIPT_ITEM, {
            "docstatus": 1, "subcontracting_order_item": row.name, "warehouse": ["in", sorted(billable_warehouses)],
        }, "qty", pluck=True, for_update=True)), quantity(0))
        billed = sum((quantity(value) for value in frappe.db.get_values(INVOICE_ITEM, {
            "docstatus": 1, "purchase_order": doc.purchase_order, "po_detail": row.purchase_order_item,
            "parent": ["!=", invoice.name],
        }, "qty", pluck=True, for_update=True)), quantity(0))
        billed += sum((quantity(line.qty) for line in proposed), quantity(0))
        if billed > received:
            over.append(f"{row.item_code} 已计费 {billed}，可计费回收 {received}。")
    return "；".join(over) or None


def validate_invoice(doc, method=None):
    """委外加工费发票提交前核对：已计费数量不能超过已收回、可计费的数量。"""
    if _is_frozen_migration(doc):
        return
    config = settings_for("procurement")
    if not config or doc.get("is_return"):
        return
    purchase_orders = sorted({row.purchase_order for row in (doc.get("items") or []) if row.get("purchase_order")})
    if not purchase_orders:
        return
    orders = frappe.get_all(ORDER, filters={"purchase_order": ["in", purchase_orders], "company": doc.company,
                            "supplier": doc.supplier, "docstatus": 1}, pluck="name", order_by="name asc")
    for name in orders:
        order = frappe.get_doc(ORDER, name, for_update=True)
        if reason := _overbilled_reason(order, config, doc):
            frappe.throw(f"委外订单 {name} 的加工费不能提交。{reason}", BusinessRuleRejected)
