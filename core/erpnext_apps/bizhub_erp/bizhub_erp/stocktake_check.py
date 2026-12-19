"""Read the inventory baseline for count-only stocktake checks."""

from collections import defaultdict
from datetime import date
from functools import cache
from itertools import count

import frappe
from erpnext.stock.doctype.batch.batch import get_batch_qty
from erpnext.stock.utils import get_stock_balance
from frappe.utils import nowdate

from bizhub_erp.native_attention import settings_for
from bizhub_erp.production_config import msg, term
from bizhub_erp.stock_attention import _crystal_size, batch_label


CHECK = "BizHub Stocktake Check"


def _warehouses(names):
    company = (frappe.defaults.get_user_default("Company")
               or frappe.db.get_single_value("Global Defaults", "default_company"))
    rows = frappe.get_list("Warehouse", filters={
        "company": company, "warehouse_name": ["in", sorted(names)], "is_group": 0,
    }, fields=["name", "warehouse_name"], page_length=0)
    warehouses = {row.warehouse_name: row.name for row in rows}
    if warehouses.keys() != names or len(rows) != len(names):
        frappe.throw("盘点仓库缺失、重名或没有读取权限，请核对企业配置。")
    return warehouses


def _previous_actual(section, cutoff, line_key):
    """Take the latest earlier check that actually recorded this line."""
    for start in count(0, 50):
        rows = frappe.get_list(CHECK, filters={
            "section": section, "effective_date": ["<", cutoff], "docstatus": 0,
        }, fields=["name"], order_by="effective_date desc, stocktake_date desc, creation desc, name desc",
            start=start, page_length=50)
        for row in rows:
            doc = frappe.get_doc(CHECK, row.name)
            doc.check_permission("read")
            for item in doc.items:
                if item.line_key == line_key and item.actual_qty not in (None, ""):
                    return item.actual_qty
        if len(rows) < 50:
            return 0


def _rough_lines(sheet, section, cutoff, batches):
    names = sorted({line["item"] for line in sheet["lines"] if "item" in line})
    items_by_label = defaultdict(list)
    for item in frappe.get_list("Item", filters={"item_name": ["in", names], "has_batch_no": 1, "disabled": 0},
                                fields=["name", "item_name"], page_length=0):
        items_by_label[item.item_name].append(item.name)
    if any(len(items_by_label[name]) != 1 for name in names):
        frappe.throw("批次货品缺失、重名或没有读取权限，请核对企业配置。")

    sizes_by_item = defaultdict(set)
    for line in sheet["lines"]:
        if size := line.get("crystalSize"):
            sizes_by_item[line["item"]].add(size)
    size_of = cache(_crystal_size)
    lines, unknown_size = [], set()
    for line in sheet["lines"]:
        if line.get("previousActual"):
            lines.append(_line(sheet, line, _previous_actual(section, cutoff, line["key"]), None))
            continue
        item, = items_by_label[line["item"]]
        balance = {batch for warehouse in line["warehouses"] for batch in batches(item, warehouse)}
        if size := line.get("crystalSize"):
            unknown_size.update(batch for batch in balance if size_of(batch) not in sizes_by_item[line["item"]])
            balance = {batch for batch in balance if size_of(batch) == size}
        codes = sorted((batch_label(batch) for batch in balance), key=lambda code: (len(code), code))
        lines.append(_line(sheet, line, len(codes), codes))
    warning = (
        msg("stocktake_unknown_size", count=len(unknown_size), unit=term("item_unit"), item=term("item"))
        if unknown_size else None
    )
    return lines, warning


def _line(sheet, line, system_qty, codes, furnace_prefill=None):
    return {
        "line_key": line["key"],
        "label": line["label"],
        "uom": sheet["unit"],
        "system_qty": system_qty,
        "codes": codes,
        "furnace_prefill": furnace_prefill,
        "alert_diff": _limit(line.get("limitRule") or sheet.get("limitRule")),
    }


def _limit(label):
    """差多少算差得多：库存关注规则 nativeAttention.stocktake.limits 里同名那条的 limit（和值班台关注同一份数）。"""
    limits = (settings_for("stocktake") or {}).get("limits") or []
    return next((rule["limit"] for rule in limits if rule.get("label") == label), None)


@frappe.whitelist(methods=["GET"])
def get_system(section: str, effective_date: str):
    """Return system counts, numbered pieces and optional snapshot prefills at close."""
    frappe.has_permission(CHECK, "read", throw=True)
    frappe.has_permission("Stock Ledger Entry", "read", throw=True)
    try:
        cutoff = date.fromisoformat(effective_date)
        if cutoff.isoformat() != effective_date or effective_date > nowdate():
            raise ValueError
    except (TypeError, ValueError):
        frappe.throw("盘点生效日须是站点今天或更早的日期，格式为年-月-日。")

    profile = frappe.conf.get("bizhub_profile_pack") or {}
    config = profile.get("stocktakeSheets") or {}
    sheet = next((sheet for sheet in config.get("checkSheets", []) if sheet["key"] == section), None)
    if not sheet:
        frappe.throw("没有配置这张盘点核对表。")
    positions = sheet.get("warehouses", [])
    names = set(positions) | {warehouse for line in sheet["lines"] for warehouse in line.get("warehouses", [])}
    warehouses = _warehouses(names)
    clock = config["timing"]["closeTime"]

    @cache
    def batches(item, warehouse):
        rows = get_batch_qty(item_code=item, warehouse=warehouses[warehouse], posting_date=effective_date,
                             posting_time=clock, for_stock_levels=True, ignore_reserved_stock=True,
                             do_not_check_future_batches=True)
        return tuple(row.batch_no for row in rows if row.qty > 0)

    def balance(item, warehouse):
        return get_stock_balance(item, warehouses[warehouse], effective_date, clock)

    snapshot = None
    providers = frappe.get_hooks("bizhub_stocktake_lines", {})
    provider = next((paths[-1] for key, paths in providers.items() if sheet.get(key)), None)
    if provider:
        lines, snapshot, warning = frappe.get_attr(provider)(sheet, positions, batches, balance, effective_date, profile)
    else:
        lines, warning = _rough_lines(sheet, section, effective_date, batches)
    return {"section": section, "effective_date": effective_date, "lines": lines,
            "furnace_snapshot_date": snapshot, "warning": warning}
