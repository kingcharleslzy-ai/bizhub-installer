"""Calculate subcontracting progress at a business date from submitted vouchers."""

from collections import defaultdict
from decimal import Decimal

import frappe
from frappe.utils import getdate, today

from bizhub_erp.subcontracting import coating_transit

ORDER = "Subcontracting Order"
ENTRY = "Stock Entry"
RECEIPT = "Subcontracting Receipt"
# 借片结算（老外协单先借加工方的片、后发片抵还）：搬迁不建委外单，记成一张只出不进的库存单，
# 明细“抵还原借入”是抵掉借来的片，“原抵还结算所记实损”是同一次发出里的实损（发出＝抵还＋实损）。
BORROW_RETURN, BORROW_LOSS = "抵还原借入", "原抵还结算所记实损"


def _number(value):
    return Decimal(str(value or 0))


def _read_rows(doctype, child, header_fields, line_fields, filters):
    return frappe.get_list(
        doctype,
        fields=["name", *header_fields, *(f"`tab{child}`.`{field}` as `line_{field}`" for field in line_fields)],
        filters=filters,
        limit_page_length=0,
        order_by=f"`tab{doctype}`.name asc, `tab{child}`.idx asc",
    )


def _by_parent(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.name].append(row)
    return grouped


def _qty_by_unit(rows, field):
    totals = defaultdict(Decimal)
    for row in rows:
        totals[row["line_stock_uom"]] += _number(row[field])
    return [{"unit": unit, "qty": qty} for unit, qty in sorted(totals.items()) if qty]


def _documents(rows, doctype, date_field):
    documents = []
    for name, lines in _by_parent(rows).items():
        head = lines[0]
        documents.append({
            "name": name, "doctype": doctype, "posting_date": str(head[date_field]),
            "posting_time": str(head.posting_time), "stock_entry_type": head.get("stock_entry_type"),
            "bizhub_stock_waybill": head.get("bizhub_stock_waybill"), "remarks": head.remarks,
            "items": [{key.removeprefix("line_"): value for key, value in line.items() if key.startswith("line_")}
                      for line in lines],
        })
    return documents


def _latest_receipt_day(received, returned, transit_lines, direct_days):
    dates = [getdate(line.posting_date) for line in received]
    dates.extend(getdate(line.posting_date) for line in returned if line.line_t_warehouse)
    dates.extend(direct_days[name] for line in transit_lines if not line.get("ambiguous_direct_shipments")
                 for name, qty in line.get("direct_shipments", {}).items() if qty > 0 and name in direct_days)
    latest = max(dates, default=None)
    return latest.isoformat() if latest else None


def execute(filters=None):
    filters = frappe._dict(filters or {})
    columns = [
        {"fieldname": "name", "label": "委外订单", "fieldtype": "Link", "options": ORDER, "width": 180},
        {"fieldname": "supplier_name", "label": "加工方", "fieldtype": "Data", "width": 180},
        {"fieldname": "transaction_date", "label": "下单日期", "fieldtype": "Date", "width": 110},
        {"fieldname": "status", "label": "进度", "fieldtype": "Data", "width": 145},
    ]
    # 外协仓：调用方不给就照企业配置里分规格库存页写的外协仓。为什么：总管按页面取数时只知道公司，
    # 页面和总管都不传就读到同一份（页面取数合同 #4271），仓名不用在页面和视图目录里各抄一遍。
    given = filters.warehouses or _configured_warehouses()
    if not filters.company or not given:
        return columns, []
    through = getdate(filters.through or today())
    start = getdate(filters.get("from")) if filters.get("from") else None
    # 外协仓照企业配置写的仓库名（不带公司缩写）给，也认仓库全名。
    wanted = set(frappe.parse_json(given) if isinstance(given, str) else given)
    warehouses = [row.name for row in frappe.get_list("Warehouse", fields=["name", "warehouse_name"],
                                                      filters={"company": filters.company}, limit_page_length=0)
                  if row.name in wanted or row.warehouse_name in wanted]
    if not warehouses:
        return columns, []
    submitted = [["company", "=", filters.company], ["docstatus", "=", 1]]
    order_filters = [*submitted, ["supplier_warehouse", "in", warehouses], ["transaction_date", "<=", through]]
    if filters.order:
        order_filters.append(["name", "=", filters.order])
    order_items = _by_parent(_read_rows(
        ORDER, "Subcontracting Order Item", ["supplier_name", "transaction_date", "status"],
        ["name", "item_code", "item_name", "qty"], order_filters,
    ))
    borrowed = [] if filters.order else _borrow_settlements(filters.company, through, start, filters.item)
    if not order_items:
        return columns, borrowed
    raw_items = _by_parent(_read_rows(
        ORDER, "Subcontracting Order Supplied Item", [],
        ["name", "rm_item_code", "required_qty"], [*order_filters, ["name", "in", list(order_items)]],
    ))
    # 加工费：委外订单上的服务行（镀膜费、抛光费、加工费，金额照原单）；对账进度照对应采购订单的原生“已开票比例”。
    service_items = _by_parent(_read_rows(
        ORDER, "Subcontracting Order Service Item", ["purchase_order"],
        ["item_name", "amount"], [*order_filters, ["name", "in", list(order_items)]],
    ))
    purchase_orders = sorted({rows[0].purchase_order for rows in service_items.values() if rows[0].purchase_order})
    billed = ({row.name: row.per_billed for row in frappe.get_list(
        "Purchase Order", fields=["name", "per_billed"], filters={"name": ["in", purchase_orders]}, limit_page_length=0,
    )} if purchase_orders and frappe.has_permission("Purchase Order", "read") else {})
    by_order_filter = ["in", list(order_items)]
    vouchers = [*submitted, ["posting_date", "<=", through]]
    entry_lines = _read_rows(
        ENTRY, "Stock Entry Detail",
        ["posting_date", "posting_time", "subcontracting_order", "is_return", "stock_entry_type", "bizhub_stock_waybill", "remarks"],
        ["name", "item_code", "item_name", "batch_no", "serial_and_batch_bundle", "transfer_qty",
         "stock_uom", "s_warehouse", "t_warehouse", "sco_rm_detail"],
        [*vouchers, ["subcontracting_order", *by_order_filter]],
    )
    receipt_lines = _read_rows(
        RECEIPT, "Subcontracting Receipt Item", ["posting_date", "posting_time", "remarks"],
        ["name", "item_code", "item_name", "batch_no", "serial_and_batch_bundle", "qty", "rejected_qty",
         "received_qty", "process_loss_qty", "stock_uom", "subcontracting_order", "subcontracting_order_item",
         # 收货进哪个仓、报废进哪个仓：页面逐张单列“进出”要用（12-08 真人验收 #3880 交回单进出栏是空的）。
         "warehouse", "rejected_warehouse"],
        [*vouchers, ["Subcontracting Receipt Item", "subcontracting_order", *by_order_filter]],
    )

    entries, receipts = defaultdict(list), defaultdict(list)
    for line in entry_lines:
        entries[line.subcontracting_order].append(line)
    for line in receipt_lines:
        receipts[line.line_subcontracting_order].append(line)
    # 每张委外单还剩多少在外、回货里抵掉多少直发：用扩展包的共用读口（和收货过账同一份分配），报表不另算。
    transit = {}
    for warehouse in warehouses:
        transit.update(coating_transit(filters.company, warehouse, as_of=through))
    direct_names = {name for line in transit.values() if not line.get("ambiguous_direct_shipments")
                    for name, qty in line.get("direct_shipments", {}).items() if qty > 0}
    direct_days = {row.name: getdate(row.posting_date) for row in frappe.get_list(
        "Delivery Note", fields=["name", "posting_date"], filters={
            "company": filters.company, "docstatus": 1, "name": ["in", sorted(direct_names)],
        }, limit_page_length=0,
    )} if direct_names and frappe.has_permission("Delivery Note", "read") else {}

    result = []
    for name, items in order_items.items():
        head = items[0]
        stock, received = entries[name], receipts[name]
        if start and getdate(head.transaction_date) < start and not any(
            getdate(line.posting_date) >= start for line in [*stock, *received]
        ):
            continue
        raw_names = {line.line_name for line in raw_items[name]}
        sent = [line for line in stock if line.line_sco_rm_detail in raw_names and not line.is_return]
        returned = [line for line in stock if line.line_sco_rm_detail in raw_names and line.is_return]
        ordered_qty = sum(_number(line.line_qty) for line in items)
        lines = [transit.get(line.line_name) or {} for line in items]
        remaining = sum(_number(line.get("remaining_quantity")) for line in lines)
        offset = sum(_number(line.get("direct_ship_offset")) for line in lines)
        required_qty = sum(_number(line.line_required_qty) for line in raw_items[name])
        supplied_qty = (sum(_number(line.line_transfer_qty) for line in sent)
                        - sum(_number(line.line_transfer_qty) for line in returned))
        status = "Open"
        if head.status == "Closed":
            # 原生“关闭”：人工确认这单不再收货（收回少于发出、差的不再追）；照这个算已回来。
            status = "Closed"
        elif supplied_qty <= 0 and not received:
            status = "Open"
        elif remaining <= 0:
            # 外协仓里已经没有这单的货（结存按外发单从新到旧分配，分不到的旧单算已回），算收齐。
            status = "Completed"
        elif received or offset:
            status = "Partially Received"
        elif supplied_qty > 0:
            status = "Material Transferred" if supplied_qty >= required_qty else "Partial Material Transferred"
        item_codes = {line.line_item_code for line in items} | {line.line_rm_item_code for line in raw_items[name]}
        if filters.item:
            if filters.item not in item_codes:
                continue
            sent = [line for line in sent if line.line_item_code == filters.item]
            received = [line for line in received if line.line_item_code == filters.item]
            returned = [line for line in returned if line.line_item_code == filters.item]
            lines = [transit.get(line.line_name) or {} for line in items if line.line_item_code == filters.item]
        result.append({
            "name": name, "supplier_name": head.supplier_name, "transaction_date": str(head.transaction_date),
            "status": status,
            # 加工成什么：委外订单上各行货品名（页面列表“发了什么”照这个写）。
            "items": list(dict.fromkeys(line.line_item_name or line.line_item_code for line in items)),
            "received_date": _latest_receipt_day(received, returned, lines, direct_days),
            "remaining": float(remaining),
            "direct_ship_offset": float(offset),
            "services": list(dict.fromkeys(line.line_item_name for line in service_items[name] if line.line_item_name)),
            "fee_amount": float(sum(_number(line.line_amount) for line in service_items[name])),
            "per_billed": billed.get(service_items[name][0].purchase_order) if service_items[name] else None,
            "supplied": _qty_by_unit(sent, "line_transfer_qty"),
            "accepted": _qty_by_unit(received, "line_qty"),
            "rejected": _qty_by_unit(received, "line_rejected_qty"),
            "loss": _qty_by_unit(received, "line_process_loss_qty"),
            "returned": _qty_by_unit(returned, "line_transfer_qty"),
            "documents": sorted(
                [*_documents(stock, ENTRY, "posting_date"), *_documents(received, RECEIPT, "posting_date")],
                key=lambda doc: (doc["posting_date"], doc["posting_time"], doc["name"]),
            ) if filters.order else [],
        })
    return columns, sorted([*result, *borrowed], key=lambda row: (row["transaction_date"], row["name"]), reverse=True)


def _configured_warehouses():
    pages = (frappe.conf.get("bizhub_profile_pack") or {}).get("inventoryPages") or []
    return [name for page in pages if page.get("form") == "matrix" for name in page.get("subcontractingWarehouses") or []]


def _borrow_settlements(company, through, start, item=None):
    """借片结算一张一行（老外发台账能查到的，新台账也列）：发出＝抵还＋实损，回来＝抵还的片数，借还抵平算已回来。"""
    lines = _read_rows(
        ENTRY, "Stock Entry Detail", ["posting_date", "posting_time", "supplier", "supplier_name", "remarks"],
        ["name", "item_code", "item_name", "transfer_qty", "stock_uom", "description"],
        [["company", "=", company], ["docstatus", "=", 1], ["purpose", "=", "Material Issue"],
         ["posting_date", "<=", through], ["Stock Entry Detail", "description", "in", [BORROW_RETURN, BORROW_LOSS]]],
    )
    rows = []
    for name, entry in _by_parent(lines).items():
        head = entry[0]
        repaid = [line for line in entry if line.line_description == BORROW_RETURN]
        lost = [line for line in entry if line.line_description == BORROW_LOSS]
        if not repaid or (start and getdate(head.posting_date) < start) or (
                item and item not in {line.line_item_code for line in entry}):
            continue
        rows.append({
            "name": name, "supplier_name": head.supplier_name or head.supplier, "transaction_date": str(head.posting_date),
            "status": "Completed", "borrow_settlement": True,
            "items": list(dict.fromkeys(line.line_item_name or line.line_item_code for line in entry)),
            "received_date": None, "remaining": 0.0, "direct_ship_offset": 0.0, "services": [], "fee_amount": 0.0,
            "per_billed": None,
            "supplied": _qty_by_unit(entry, "line_transfer_qty"),
            "accepted": _qty_by_unit(repaid, "line_transfer_qty"),
            "rejected": [], "loss": _qty_by_unit(lost, "line_transfer_qty"), "returned": [], "documents": [],
        })
    return rows
