"""Submit native subcontracting documents together in the ledger request transaction."""

from collections import Counter, defaultdict

import frappe
from frappe.utils import flt, get_datetime, get_time, getdate, nowtime

from bizhub_erp.ledger_apply import WRITER_ROLE, _active_by_key, _attach, _decoded_files, _fresh_key, _refs
from bizhub_erp.money_common import _company, _request
from bizhub_erp.procurement_money import _number

ORDER = "Subcontracting Order"
RECEIPT = "Subcontracting Receipt"
PURCHASE = "Purchase Order"
STOCK = "Stock Entry"
RECORDED_QTY = "bizhub_recorded_received_qty"
DIRECT_SHIP_OFFSET = "bizhub_direct_ship_offset_qty"


def _submit(doc, key, *, draft=False):
    doc.bizhub_source_key = _fresh_key(doc.doctype, key)
    if not draft:
        doc.insert()
    doc.submit()
    return doc


def _active(doctype, key):
    name = _active_by_key(doctype, key)
    return frappe.get_doc(doctype, name, check_permission="read") if name else None


def _draft(doctype, values):
    return frappe.get_doc(dict(values, doctype=doctype))


def _ensure_masters(actions, new_doc):
    for action in actions:
        if action["doctype"] not in {"Item Group", "UOM", "Item"}:
            frappe.throw("委外只能准备库存货品及其分组和单位")
        if not frappe.db.exists(action["doctype"], action["name"]):
            new_doc(action["doctype"], action["doc"]).insert()


def _bom(code, company, new_doc):
    item = frappe.get_doc("Item", code, for_update=True, check_permission="read")
    if not item.is_stock_item:
        frappe.throw(f"{code} 不是库存货品")
    if not item.is_sub_contracted_item:
        item.is_sub_contracted_item = 1
        item.save()
    if not item.default_bom:
        bom = new_doc("BOM", {
            "item": code, "company": company, "quantity": 1,
            "is_default": 1, "is_active": 1, "with_operations": 0,
            "items": [{"item_code": code, "qty": 1, "uom": item.stock_uom, "conversion_factor": 1}],
        })
        bom.insert()
        bom.submit()
        return bom.name
    bom = frappe.get_doc("BOM", item.default_bom, check_permission="read")
    if (bom.docstatus != 1 or not bom.is_active or bom.company != company or len(bom.items) != 1
            or bom.items[0].item_code != code or bom.items[0].bom_no
            or flt(bom.items[0].stock_qty) != flt(bom.quantity)):
        frappe.throw(f"{code} 的默认物料清单不是这道委外需要的一进一出")
    return bom.name


def _dispatch_documents(group, company, *, order_key=None):
    key = group["source_key"]
    docs = {
        "purchase_order": _active(PURCHASE, key + ":purchase"),
        "subcontracting_order": _active(ORDER, order_key or key + ":order"),
        "stock_entry": _active(STOCK, key + ":send"),
    }
    if not any(docs.values()):
        return {}
    po, order, stock = (docs[field] for field in ("purchase_order", "subcontracting_order", "stock_entry"))
    if (not all(docs.values()) or po.company != company or po.supplier != group["supplier"]
            or str(po.transaction_date) != group["transaction_date"] or order.purchase_order != po.name
            or order.supplier_warehouse != group["supplier_warehouse"] or stock.subcontracting_order != order.name
            or Counter((row.item_code, row.warehouse, flt(row.qty)) for row in order.items)
            != Counter((row["item_code"], row["warehouse"], flt(row["qty"])) for row in group["items"])):
        frappe.throw("coating_source_conflict：该来源已经有内容不同或不完整的委外单据")
    return {field: doc.name for field, doc in docs.items()}


def _dispatch(group, company, request, files, *, order_key=None, new_doc=_draft):
    from erpnext.buying.doctype.purchase_order.purchase_order import make_subcontracting_order
    from erpnext.controllers.subcontracting_controller import make_rm_stock_entry

    if docs := _dispatch_documents(group, company, order_key=order_key):
        return docs, 0
    key, source, outside = group["source_key"], group["source_warehouse"], group["supplier_warehouse"]
    label = group["bizhub_source"]
    day = group["transaction_date"]
    posting = {"posting_date": group.get("posting_date") or day, "set_posting_time": 1}
    if group.get("posting_time"):
        posting["posting_time"] = group["posting_time"]
    rows = sorted(group["items"], key=lambda row: (row["item_code"], row["warehouse"]))
    fee_item = frappe.get_doc("Item", group["fee_item"], check_permission="read")
    if fee_item.is_stock_item or not rows or len({row["item_code"] for row in rows}) != len(rows):
        frappe.throw("委外采购要使用服务货品，每个规格只填一行")
    _ensure_masters(group.get("masters") or (), new_doc)
    bom_by_item = {code: _bom(code, company, new_doc) for code in sorted({row["item_code"] for row in rows})}
    rate = _number(group["rate"])
    billed_qty = _number(group["billed_qty"]) if group.get("billed_qty") is not None else None
    if billed_qty is not None and (billed_qty <= 0 or len(rows) != 1):
        frappe.throw("分别登记送片和计费数量的委外采购只允许一条正数服务行")
    po_rows = []
    for row in rows:
        qty = _number(row["qty"])
        if qty <= 0:
            frappe.throw("委外外发数量必须大于零")
        po_rows.append({
            "item_code": fee_item.name, "uom": fee_item.stock_uom, "stock_uom": fee_item.stock_uom,
            "conversion_factor": 1, "fg_item": row["item_code"], "fg_item_qty": qty,
            "bom": bom_by_item[row["item_code"]], "qty": billed_qty if billed_qty is not None else qty,
            # 每个规格一行，单价可以各给（同规格按片同价）；没给的沿用整单的。
            "rate": _number(row["rate"]) if row.get("rate") is not None else rate,
            "price_list_rate": _number(row["rate"]) if row.get("rate") is not None else rate,
            "warehouse": row["warehouse"], "schedule_date": day,
            **({"cost_center": group["cost_center"]} if group.get("cost_center") else {}),
        })
    po = _submit(new_doc(PURCHASE, {
        "company": company, "supplier": group["supplier"], "is_subcontracted": 1,
        "supplier_warehouse": outside, "transaction_date": day, "schedule_date": day,
        "ignore_pricing_rule": 1, "items": po_rows,
    }), key + ":purchase")
    # Buying Settings can already have called the same native mapper on PO submit.
    drafts = frappe.get_list(ORDER, filters={"purchase_order": po.name, "docstatus": 0},
                             pluck="name", limit_page_length=2)
    if len(drafts) > 1:
        frappe.throw("委外采购单生成了多张草稿，须核对原单")
    order = frappe.get_doc(ORDER, drafts[0]) if drafts else make_subcontracting_order(po.name)
    order.update({"transaction_date": day, "supplier_warehouse": outside, "bizhub_source": label,
                  "set_reserve_warehouse": source, "reserve_stock": 0})
    for row in order.items:
        row.bom = bom_by_item[row.item_code]
    _submit(order, order_key or key + ":order", draft=bool(drafts))

    docs = {"purchase_order": po.name, "subcontracting_order": order.name}
    stock = make_rm_stock_entry(order.name, target_doc=frappe.new_doc(STOCK))
    stock.update({
        **posting, "supplier": group["supplier"], "bizhub_stock_waybill": group.get("waybill_no"),
        "remarks": request.get("remarks"), "bizhub_source": label,
    })
    for row in stock.items:
        row.s_warehouse = source
        row.allow_zero_valuation_rate = 1
    docs["stock_entry"] = _submit(stock, key + ":send").name
    if not request.get("preview"):
        _attach(STOCK, stock.name, _refs(request, files), files)
    return docs, len(docs)


def _receipt_totals(items):
    totals = Counter()
    for row in items:
        totals["loss"] += flt(row.get("process_loss_qty"))
        if row.qty:
            totals[row.warehouse] += flt(row.qty)
        if row.rejected_qty:
            totals[row.rejected_warehouse] += flt(row.rejected_qty)
    return totals


def _posting_key(row):
    return getdate(row.posting_date), get_time(row.posting_time), get_datetime(row.creation)


def coating_transit(company, warehouse, *, item_codes=(), as_of=None, posting_time=None):
    """Allocate the warehouse balance and trace sales to the only batch in transit at shipment."""
    orders = frappe.get_list(
        ORDER,
        filters=[["company", "=", company], ["supplier_warehouse", "=", warehouse], ["docstatus", "=", 1],
                 *([["transaction_date", "<=", as_of]] if as_of else []),
                 *([[f"{ORDER} Item", "item_code", "in", list(item_codes)]] if item_codes else [])],
        fields=["name", "transaction_date", "status", "`tabSubcontracting Order Item`.name as line",
                "`tabSubcontracting Order Item`.item_code as item_code",
                "`tabSubcontracting Order Item`.qty as qty",
                "`tabSubcontracting Order Item`.received_qty as received_qty"],
        order_by="transaction_date desc, name desc, `tabSubcontracting Order Item`.idx asc",
        limit_page_length=0,
    )
    if not orders:
        return {}

    profile = frappe.conf.get("bizhub_profile_pack") or {}
    direct_ship_from = profile.get("directShipFrom")
    direct_ship_from = getdate(direct_ship_from) if direct_ship_from else None

    name_to_order = {row.line: row for row in orders}
    order_names = sorted({row.name for row in orders})
    by_item = defaultdict(list)
    for row in orders:
        by_item[row.item_code].append(row)
    stocks = frappe.get_list(
        STOCK, filters={"company": company, "docstatus": 1, "subcontracting_order": ["in", order_names]},
        fields=["name", "subcontracting_order"], limit_page_length=0,
    )
    dispatches = {row.name: row.subcontracting_order for row in stocks}
    movements = frappe.get_list(
        "Stock Ledger Entry",
        filters={"company": company, "warehouse": warehouse, "is_cancelled": 0, "item_code": ["in", sorted(by_item)],
                 **({"posting_date": ["<=", as_of]} if as_of else {})},
        fields=["item_code", "voucher_type", "voucher_no", "actual_qty", "qty_after_transaction",
                "posting_date", "posting_time", "creation"],
        limit_page_length=0,
    )
    sales_returns = [row.voucher_no for row in movements if row.voucher_type == "Delivery Note" and row.actual_qty > 0]
    return_against = {}
    if sales_returns:
        return_against = {row.name: row.return_against for row in frappe.get_list(
            "Delivery Note", filters={"company": company, "name": ["in", sorted(set(sales_returns))], "is_return": 1},
            fields=["name", "return_against"], limit_page_length=0,
        )}

    receipt_items = "`tabSubcontracting Receipt Item`"
    offsets_available = frappe.get_meta(RECEIPT).has_field(DIRECT_SHIP_OFFSET)
    receipts = frappe.get_list(
        RECEIPT,
        filters=[["company", "=", company], ["docstatus", "=", 1], ["supplier_warehouse", "=", warehouse],
                 *([["posting_date", "<=", as_of]] if as_of else [])],
        fields=["name", "posting_date", "posting_time", "creation", *([DIRECT_SHIP_OFFSET] if offsets_available else []),
                f"{receipt_items}.subcontracting_order_item as order_item", f"{receipt_items}.received_qty as received_qty"],
        limit_page_length=0,
    )
    by_receipt = defaultdict(list)
    for row in receipts:
        by_receipt[row.name].append(row)

    balance, supplied, received, offsets = Counter(), Counter(), Counter(), Counter()
    shipments = defaultdict(Counter)
    ambiguous = set()
    events = [(row, None) for row in movements]
    events.extend((rows[0], rows) for rows in by_receipt.values())
    limit = (getdate(as_of), get_time(posting_time or "23:59:59.999999")) if as_of else None
    for row, receipt in sorted(events, key=lambda event: _posting_key(event[0])):
        if limit and _posting_key(row)[:2] > limit:
            break
        if receipt is not None:
            for detail in receipt:
                received[detail.order_item] += flt(detail.received_qty)
            offset = flt(row.get(DIRECT_SHIP_OFFSET))
            lines = {detail.order_item for detail in receipt}
            if offset and len(lines) == 1:
                line, = lines
                offsets[line] += offset
                for voucher in list(shipments[line]):
                    taken = min(offset, shipments[line][voucher])
                    shipments[line][voucher] -= taken
                    offset -= taken
                    if not offset:
                        break
            elif offset:
                ambiguous.update(lines)
            continue
        code, qty, voucher = row.item_code, flt(row.actual_qty), row.voucher_no
        # 期初盘点的流水增量可以是零，结存以 ERPNext 当时的记账值为准。
        balance[code] = flt(row.qty_after_transaction)
        if row.voucher_type == STOCK and voucher in dispatches:
            supplied[dispatches[voucher], code] += qty
        if (row.voucher_type != "Delivery Note" or direct_ship_from is None
                or getdate(row.posting_date) < direct_ship_from):
            continue
        if qty > 0 and (original := return_against.get(voucher)):
            remaining = qty
            for line in by_item[code]:
                direct = shipments[line.line]
                restored = min(remaining, direct[original])
                direct[original] -= restored
                remaining -= restored
        if qty >= 0:
            continue
        eligible = []
        for line in by_item[code]:
            available = (min(flt(line.qty), supplied[line.name, code]) - received[line.line]
                         - offsets[line.line] - sum(shipments[line.line].values()))
            if available > 0:
                eligible.append((line.line, available))
        if len(eligible) == 1 and eligible[0][1] >= -qty:
            shipments[eligible[0][0]][voucher] += -qty
        else:
            ambiguous.update(line for line, _ in eligible)

    result = {}
    for line in orders:  # The query orders new batches first, before any supplier or order filtering.
        physical_received = received[line.line] if as_of else flt(line.received_qty)
        pending = max(0, flt(line.qty) - physical_received - offsets[line.line])
        if line.status in ("Closed", "Completed"):
            pending = 0
        available = min(pending, max(0, balance[line.item_code]))
        balance[line.item_code] -= available
        direct = dict(+shipments[line.line])
        receivable = min(available, max(0, pending - sum(direct.values())))
        offset_evidenced = pending - receivable == sum(direct.values()) and line.line not in ambiguous
        result[line.line] = {
            "order_quantity": pending, "remaining_quantity": available,
            "receivable_quantity": receivable,
            "reported_quantity_limit": pending if offset_evidenced else receivable,
            "offset_evidenced": offset_evidenced,
            "direct_ship_offset": offsets[line.line], "direct_shipments": direct,
            "ambiguous_direct_shipments": line.line in ambiguous,
        }
    return result


@frappe.whitelist()
def coating_order_outstanding(warehouse, as_of=None, company=None):
    """Read the same stock allocation used when submitting a coating receipt."""
    target_company = company or frappe.db.get_value("Warehouse", warehouse, "company") or _company()
    if target_company and not frappe.has_permission("Company", "read", doc=target_company):
        frappe.throw("无权查看该公司委外在途结余。", frappe.PermissionError)
    return {
        line: {
            key: row[key]
            for key in (
                "remaining_quantity", "reported_quantity_limit", "direct_ship_offset",
                "direct_shipments", "ambiguous_direct_shipments",
            )
        }
        for line, row in coating_transit(target_company, warehouse, as_of=as_of).items()
    }


def _plan_coating_receipt(request, order, line, amounts, day):
    posting_time = request.get("posting_time") or nowtime()
    projection = coating_transit(order.company, order.supplier_warehouse,
                                 item_codes=sorted({row.item_code for row in order.items}),
                                 as_of=day, posting_time=posting_time)
    transit = projection[line.name]
    pending, available = transit["order_quantity"], transit["receivable_quantity"]
    initial = sum(amounts.values())
    shortage = max(0, initial - available)
    shipments = transit["direct_shipments"]
    uncredited = sum(shipments.values())
    gap = pending - available
    enough_evidence = transit["offset_evidenced"]
    if initial > pending or (shortage and (not enough_evidence or shortage > amounts["good"] + amounts["uncoated"])):
        return {"status": "needs_review", "created": 0, "risk_code": "numeric_closure_failed",
                "error": f"coating_return_exceeds_outbound：委外订单 {order.name} 在外 {available:g} 片，"
                         f"本次报回及损耗 {initial:g} 片，缺口无法由同一外发单未抵扣的直发核清",
                "subcontracting_order": order.name, "remaining_quantity": available}
    if initial >= available and gap and (uncredited or transit["ambiguous_direct_shipments"]) and not enough_evidence:
        return {"status": "needs_review", "created": 0, "risk_code": "reference_ambiguous",
                "error": f"委外订单 {order.name} 的在途直发与缺口无法唯一核对，请确认原外发及发货单",
                "subcontracting_order": order.name, "remaining_quantity": available}
    offset = gap if enough_evidence and initial >= available else 0
    recorded = initial - amounts["loss"]
    if shortage:
        _deduct_reported_direct_shipments(amounts, shortage)
    if not sum(amounts[kind] for kind in ("good", "uncoated", "defective", "scrap")) and offset:
        return {"status": "needs_review", "created": 0, "risk_code": "numeric_closure_failed",
                "error": f"委外订单 {order.name} 扣除直发后没有实际回片，请核对原单",
                "subcontracting_order": order.name, "remaining_quantity": available}
    remarks = request.get("remarks")
    if offset:
        sales = "、".join(f"{name}（{qty:g} 片）" for name, qty in shipments.items())
        note = f"加工方原报收回 {recorded:g} 片。同批在途直发 {sales}，本次实记收回 {recorded - shortage:g} 片，抵扣直发 {offset:g} 片。"
        if shortage:
            note += "按原数过账时同批在途不足，推定原报已含其中的在途直发，实际回货片数待核原单。"
        remarks = "\n".join(filter(None, (remarks, note)))
    settled = sum(amounts.values())
    close_order = (
        any(projection[row.name]["direct_ship_offset"] for row in order.items) or bool(offset)
    ) and all(
        flt(row.received_qty) + projection[row.name]["direct_ship_offset"]
        + (settled + offset if row.name == line.name else 0) >= flt(row.qty) for row in order.items
    )
    return {"amounts": amounts, "recorded_received_qty": recorded, "direct_ship_offset_qty": offset,
            "remaining_quantity": pending - settled - offset, "remarks": remarks,
            "close_order": close_order, "posting_time": posting_time}


def _deduct_reported_direct_shipments(amounts, quantity):
    good = min(quantity, amounts["good"])
    amounts["good"] -= good
    amounts["uncoated"] -= quantity - good


def _receipt_allocations(line, destinations, amounts):
    allocations = Counter()
    targets = {"good": line.warehouse, **destinations}
    for kind in ("good", "uncoated", "defective", "scrap"):
        if amounts[kind]:
            allocations[targets[kind]] += amounts[kind]
    return allocations


def _receive(request, company, files):
    from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
        make_subcontracting_receipt,
        set_subcontracting_order_status,
    )

    key = request["source_key"]
    selected = request.get("subcontracting_order")
    destinations = request["destinations"]
    amounts = {kind: _number(value) for kind, value in request["amounts"].items()}
    loss = amounts["loss"]
    day = getdate(request["posting_date"])
    if min(amounts.values()) < 0 or not sum(amounts.values()):
        frappe.throw("回收须有正数量")
    if not selected:
        if prior := _active(RECEIPT, key):
            selected = prior.items[0].subcontracting_order
        else:
            frappe.throw("coating_outbound_required：请选择委外订单")
    order = frappe.get_doc(ORDER, selected, for_update=True, check_permission="read")
    if (order.docstatus != 1 or order.company != company or order.supplier != request["supplier"]
            or getdate(order.transaction_date) > day):
        frappe.throw("coating_outbound_mismatch：委外订单、加工方或日期对不上")
    matches = [row for row in order.items if row.item_code == request["item_code"]]
    if len(matches) != 1:
        frappe.throw("coating_outbound_mismatch：委外订单的规格对不上或有多行")
    line, = matches
    sent = request.get("source_sent_quantity")
    if sent is not None and _number(sent) != flt(line.qty):
        frappe.throw("coating_sent_quantity_mismatch：原话已发数和委外订单对不上")
    if prior := _active(RECEIPT, key):
        actual = _receipt_totals(prior.items)
        recorded, offset = flt(prior.get(RECORDED_QTY)), flt(prior.get(DIRECT_SHIP_OFFSET))
        if offset:
            reduction = recorded - (sum(actual.values()) - actual["loss"])
            if sum(amounts.values()) - loss != recorded or not 0 <= reduction <= min(
                offset, amounts["good"] + amounts["uncoated"]
            ):
                frappe.throw("coating_source_conflict：该来源已有内容不同的委外收货")
            _deduct_reported_direct_shipments(amounts, reduction)
        allocations = _receipt_allocations(line, destinations, amounts)
        if (prior.company != company or prior.supplier != order.supplier or getdate(prior.posting_date) != day
                or {row.subcontracting_order_item for row in prior.items} != {line.name}
                or actual != allocations + Counter({"loss": loss})):
            frappe.throw("coating_source_conflict：该来源已有内容不同的委外收货")
        return {"docs": {"subcontracting_order": order.name, "subcontracting_receipt": prior.name}, "created": 0}
    left = request.get("remaining_quantity")
    plan = _plan_coating_receipt(request, order, line, amounts, day)
    if plan.get("status") == "needs_review":
        return plan
    if left is not None and _number(left) != plan["remaining_quantity"]:
        frappe.throw("coating_remaining_quantity_mismatch：原话剩余数和委外订单对不上")
    allocations = _receipt_allocations(line, destinations, plan["amounts"])
    settled = sum(allocations.values()) + loss
    if not allocations:
        frappe.throw("coating_loss_only_requires_review：原生委外收货须有实际回片，整批损耗请复核")
    previous = frappe.flags.args
    try:
        frappe.flags.args = {"items": [{"name": line.name, "qty": settled}]}
        receipt = make_subcontracting_receipt(order.name)
    finally:
        frappe.flags.args = previous
    original, = receipt.items
    values = original.as_dict(no_default_fields=True, no_child_table_fields=True, no_private_properties=True)
    receipt.set("items", [])
    receipt.update({"posting_date": day, "set_posting_time": 1, "remarks": plan["remarks"],
                    "bizhub_source": request["bizhub_source"],
                    "set_warehouse": None, "rejected_warehouse": None})
    receipt.posting_time = plan["posting_time"]
    if plan["direct_ship_offset_qty"]:
        receipt.set(RECORDED_QTY, plan["recorded_received_qty"])
        receipt.set(DIRECT_SHIP_OFFSET, plan["direct_ship_offset_qty"])
    for index, (target, amount) in enumerate(allocations.items()):
        is_rejected = target in {destinations["defective"], destinations["scrap"]}
        process_loss = loss if index == 0 else 0
        receipt.append("items", {
            **values, "warehouse": line.warehouse if is_rejected else target,
            "qty": 0 if is_rejected else amount, "rejected_qty": amount if is_rejected else 0,
            "rejected_warehouse": target if is_rejected else None, "process_loss_qty": process_loss,
            "received_qty": amount + process_loss,
        })
    _submit(receipt, key)
    if plan["close_order"]:
        # 提交收货已经更新了委外单的实收数，原生关单须读取更新后的状态。
        set_subcontracting_order_status(order.name, "Closed")
    if not request.get("preview"):
        _attach(RECEIPT, receipt.name, _refs(request, files), files)
    return {"docs": {"subcontracting_order": order.name, "subcontracting_receipt": receipt.name}, "created": 1,
            "receipt_plan": plan}


@frappe.whitelist(methods=["POST"])
def apply(payload=None):
    if WRITER_ROLE not in frappe.get_roles():
        frappe.throw("这个口子只给写账接口账号用", frappe.PermissionError)
    request = _request(payload)
    company = _company()
    if request.get("company") != company:
        frappe.throw("委外单据的公司对不上")
    files = _decoded_files(request.get("files") or {})
    preview = bool(request.get("preview"))
    extra = {}
    try:
        if request["operation"] == "dispatch":
            groups = request["groups"]
            if prefix := request.get("source_prefix"):
                active_keys = set(frappe.get_list(ORDER, filters={
                    "company": company, "docstatus": 1, "bizhub_source_key": ["like", prefix + ":%"],
                }, pluck="bizhub_source_key", limit_page_length=0))
                submitted_keys = {group["source_key"] + ":order" for group in groups}
                if active_keys and {key.split("~", 1)[0] for key in active_keys} != submitted_keys:
                    frappe.throw("coating_source_conflict：该来源已办的加工方或日期发生变化")
            docs, created = {}, 0
            for group in groups:
                saved, count = _dispatch(group, company, request, files)
                docs[group["source_key"]] = saved
                created += count
        elif request["operation"] == "receive":
            result = _receive(request, company, files)
            if result.get("status") == "needs_review":
                return result
            docs, created = result["docs"], result["created"]
            if "receipt_plan" in result:
                extra["receipt_plan"] = result["receipt_plan"]
        else:
            frappe.throw("未知的委外操作")
        return {"status": ("preview" if preview else "applied") if created else "already_done",
                "created": created, "docs": docs, **extra}
    finally:
        if preview:
            frappe.db.rollback()
