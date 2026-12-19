"""In-transaction byproduct rough consumption reconciliation for Processing Tasks."""

from datetime import date

import frappe
from frappe.utils import now_datetime

from bizhub_erp.business_rule_errors import BusinessRuleRejected
from bizhub_erp.ledger_apply import _fresh_key
from bizhub_erp.native_attention import day, is_opening_record, settings_for
from bizhub_erp.processing_completion import TASK
from bizhub_erp.production_config import msg, term
from bizhub_erp.stock_attention import _key, batches, stock_for_batch

PICKUP = "Stock Entry"
SEED_ISSUE_SOURCE = "processing_seed_issue"


def _processing_warehouses(company, config):
    abbr = frappe.db.get_value("Company", company, "abbr")
    suffix = f" - {abbr}" if abbr else ""
    return {name + suffix for name in config["warehouseNames"]}


def pickup_batches(doc, config, *, distinct=True):
    warehouses = _processing_warehouses(doc.company, config)
    matched = [batch for row in (doc.get("items") or []) if row.get("s_warehouse")
               and row.get("t_warehouse") in warehouses for batch in batches(row)]
    return sorted(set(matched) if distinct else matched)


def _pickups_for_batch(batch, company, config):
    warehouses = _processing_warehouses(company, config)
    return {entry.name: entry for entry, row in stock_for_batch(batch, company, config["pickupTypes"])
            if row.get("s_warehouse") and row.get("t_warehouse") in warehouses}


def current_pickup(pickup, batch, config):
    return not any(_key(entry) > _key(pickup)
                   for entry in _pickups_for_batch(batch, pickup.company, config).values())


def _historical_opening(doc):
    business_day = day(doc.get("business_date") or doc.get("posting_date"))
    return is_opening_record(doc) and (business_day is None or business_day < date(2026, 1, 1))


def _processing_stock(batch, warehouse):
    # The internal stock helper skips per-user permission checks; this runs inside document events.
    from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import get_batch_qty_for_stock

    at = now_datetime()
    return get_batch_qty_for_stock(batch_no=batch, warehouse=warehouse, posting_datetime=at, for_stock_levels=True,
                                   ignore_reserved_stock=True, do_not_check_future_batches=True)


def seed_issue_key(task):
    return f"bizhub:{SEED_ISSUE_SOURCE}:{task.name}"


def _seed_issue_task_name(key):
    prefix = f"bizhub:{SEED_ISSUE_SOURCE}:"
    if not key or not key.startswith(prefix):
        return None
    name, separator, suffix = key[len(prefix):].partition("~")
    if not separator or (suffix.isascii() and suffix.isdecimal()):
        return name


def _seed_issue_rows(task):
    """Match issue vouchers by task source key, including amended numeric suffixes."""
    rows = frappe.db.get_values(PICKUP, {
        "bizhub_source": SEED_ISSUE_SOURCE, "docstatus": ["<", 2],
        "bizhub_source_key": ["like", f"{seed_issue_key(task)}%"],
    }, ["name", "docstatus", "bizhub_source_key"], as_dict=True, for_update=True, order_by="name")
    return [row for row in rows if _seed_issue_task_name(row.bizhub_source_key) == task.name]


def reconcile_seed_rough(doc, method=None):
    """Reconcile internal byproduct stock consumption on task save and daily compensation."""
    if frappe.flags.in_import or _historical_opening(doc):
        return None

    rows = _seed_issue_rows(doc)
    issued = [row.name for row in rows if row.docstatus == 1]
    active = (doc.docstatus < 2 and not doc.get("voided") and (doc.get("seed_quantity") or 0) > 0
              and doc.get("batch") and doc.get("pickup_stock_entry"))
    if not active:
        for name in issued:
            frappe.get_doc(PICKUP, name, for_update=True).cancel()
        return None

    if len(issued) > 1:
        frappe.throw(f"加工任务 {doc.name} 有多张有效耗用凭证，请核对原单。", BusinessRuleRejected)
    previous = frappe.get_doc(PICKUP, issued[0], for_update=True) if issued else None
    previous_batch = None
    if previous:
        line_batches = [batches(row) for row in previous.items]
        batch_numbers = {batch for line in line_batches for batch in line}
        if previous.purpose != "Material Issue" or not all(line_batches) or len(batch_numbers) != 1:
            frappe.throw(msg("seed_issue_batch_ambiguous", name=previous.name), BusinessRuleRejected)
        previous_batch = batch_numbers.pop()

    if previous_batch == doc.batch and previous.get("bizhub_input_stock_entry") == doc.pickup_stock_entry:
        return None

    for batch in sorted({previous_batch, doc.batch} - {None}):
        frappe.db.get_value("Batch", batch, "name", for_update=True)

    config = settings_for("processing")
    pickup = frappe.get_doc(PICKUP, doc.pickup_stock_entry, for_update=True) if config else None
    if (not pickup or pickup.docstatus != 1 or pickup.get("stock_entry_type") not in config["pickupTypes"]
            or doc.batch not in pickup_batches(pickup, config) or not current_pickup(pickup, doc.batch, config)):
        if previous:
            frappe.throw("更正后的领料凭证必须是该批次当前有效的加工领料，原耗用凭证仍保留。", BusinessRuleRejected)
        return None

    if any(row.docstatus == 0 for row in rows):
        if previous:
            frappe.throw("已有未完成的耗用凭证，请核对原单。", BusinessRuleRejected)
        return None

    if previous:
        previous.cancel()
    lines = []
    for warehouse in sorted(_processing_warehouses(pickup.company, config)):
        qty = _processing_stock(doc.batch, warehouse)
        if qty > 0:
            lines.append({
                "item_code": frappe.db.get_value("Batch", doc.batch, "item"), "qty": float(qty),
                "s_warehouse": warehouse, "batch_no": doc.batch, "use_serial_batch_fields": 1,
                "allow_zero_valuation_rate": 1, "bizhub_line_key": f"{SEED_ISSUE_SOURCE}:{doc.name}",
            })
    if not lines:
        if previous:
            frappe.throw(msg("seed_issue_no_stock"), BusinessRuleRejected)
        return None
    confirmed = day(doc.seed_quantity_confirmed_date) or day(doc.business_date)
    grams = "、".join(f"{line['qty']:g} 克" for line in lines)
    entry = frappe.get_doc({
        "doctype": PICKUP, "company": pickup.company, "stock_entry_type": "Material Issue", "purpose": "Material Issue",
        "posting_date": max(confirmed, day(pickup.posting_date)), "set_posting_time": 1,
        "remarks": msg("seed_issue_remarks", qty=doc.seed_quantity, unit=term("byproduct_unit"),
                       name=doc.name, grams=grams),
        "bizhub_source_key": _fresh_key(PICKUP, seed_issue_key(doc)), "bizhub_source": SEED_ISSUE_SOURCE,
        "bizhub_input_stock_entry": doc.pickup_stock_entry, "items": lines,
    }).insert()
    entry.submit()
    return entry.name


def settle_seed_rough():
    """Compensate missed, re-linked, or cancelled byproduct consumption vouchers."""
    if frappe.flags.in_import or not settings_for("processing"):
        return
    names = set(frappe.get_all(TASK, filters={
        "docstatus": ["<", 2], "voided": 0, "seed_quantity": [">", 0],
        "batch": ["is", "set"], "pickup_stock_entry": ["is", "set"],
    }, pluck="name", page_length=0))
    keys = frappe.get_all(PICKUP, filters={"bizhub_source": SEED_ISSUE_SOURCE, "docstatus": 1},
                          pluck="bizhub_source_key", page_length=0)
    names.update(filter(None, map(_seed_issue_task_name, keys)))

    for name in sorted(names):
        try:
            if frappe.db.get_value(TASK, name, "name", for_update=True):
                reconcile_seed_rough(frappe.get_doc(TASK, name, for_update=True))
        except (frappe.ValidationError, frappe.PermissionError):
            frappe.db.rollback()
            frappe.log_error(title=msg("seed_issue_error_title", name=name))
        frappe.db.commit()
