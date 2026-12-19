"""采购应付直写：计划由本模块翻成动作，现有执行器在同一事务执行。"""

from decimal import Decimal, InvalidOperation
from math import isfinite

import frappe
from frappe.utils import flt

from bizhub_erp.api import active_role_recipients
from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import cents
from bizhub_erp.ledger_apply import PURCHASE_RECEIPT_LINKS, carry_receipt_row, receipt_batch, _active_by_key, _linked, _purchase_receipts
from bizhub_erp.money_common import (
	_allocations, _bank_side, _by_date, _company, _digest, _distinct_slotted_source, _identity_of, _note,
	_put_vat_invoice, _request, _run, _set_payment_allocations, _set_vat_allocations, _set_vat_face_lines,
	_source_key, held, source_message,
)

PREFIX = "bizhub:procurement_money"
INVOICE, ORDER, RECEIPT, PAYMENT, VAT = (
	"Purchase Invoice", "Purchase Order", "Purchase Receipt", "Payment Entry", "VAT Invoice",
)


def _text(value):
	return str(value or "").strip()


def _number(value):
	try:
		number = float(Decimal(str(value)))
	except (InvalidOperation, ValueError, OverflowError):
		frappe.throw("请填写有效的数量、单价或金额")
	if not isfinite(number):
		frappe.throw("请填写有效的数量、单价或金额")
	return number


def _date(value):
	return _text(value)[:10]


def _entity(value):
	return "" if value == "未指明主体" else _text(value)


def _done(ref, name, summary):
	return {"status": "already_done", "docs": {ref: name}, "cancelled": [], "name": name, "summary": summary}


def _source_doc(doctype, identity, *, docstatus=1, **filters):
	# 加锁读（读当前已提交的值）：采购行办理先锁了本账再来查，前一笔刚提交的同来源单要看得见（C210a），
	# 普通读会沿用事务开头的快照。来源键有唯一索引，按前缀查只锁这一个来源的范围。
	names = frappe.db.get_values(doctype, {**filters, "docstatus": docstatus,
		"bizhub_source_key": ["like", f"{identity}:%"]}, ["name", "bizhub_source_key"], as_dict=True, for_update=True)
	for row in names:
		if _identity_of(row.bizhub_source_key) == identity:
			doc = frappe.get_doc(doctype, row.name, for_update=True, check_permission="read")
			if doc.docstatus == docstatus:
				return doc
	return None


def _ensure(doctype, name, values):
	return {"op": "ensure", "doctype": doctype, "name": name, "doc": values}


def _leaf(doctype):
	return frappe.db.get_value(doctype, {"is_group": 0}, "name", order_by="name asc")


def _masters(supplier, entity, *, item="", item_name="", uom="", stock_uom="", preview=False):
	actions = []
	if supplier and not frappe.db.exists("Supplier", supplier):
		# 新供应商放采购设置里的默认供应商组（原生）；供应商组也表示加工方等身份，不按排序落进别的组。
		group = frappe.db.get_single_value("Buying Settings", "supplier_group") or _leaf("Supplier Group")
		actions.append(_ensure("Supplier", supplier, {"supplier_name": supplier, "supplier_group": group}))
	if entity and not frappe.db.exists("Payer Entity", entity):
		actions.append(_ensure("Payer Entity", entity, {"entity_name": entity}))
	if uom and not frappe.db.exists("UOM", uom):
		actions.append(_ensure("UOM", uom, {"uom_name": uom, "must_be_whole_number": 0}))
	if item and not stock_uom:
		actions.append(_ensure("Item", item, {"item_code": item, "item_name": item_name[:140],
			"item_group": _leaf("Item Group"), "stock_uom": uom, "is_stock_item": 0,
			"include_item_in_manufacturing": 0}))
	elif not preview and uom and uom != "Nos" and stock_uom == "Nos" and item.startswith(("BH-M-", "BH-N-")):
		# 照抄留下的占位单位只在正式办理时更换，预览沿用原货品。
		actions.append({"op": "set", "doctype": "Item", "name": item, "values": {"stock_uom": uom}})
	return actions


def _real_reference(value):
	value = _text(value)
	return "" if value.startswith(("bizhub:", "bos:")) else value


def _supplier_payment(name, *, cancelled=False):
	if not name or not frappe.db.exists(PAYMENT, name):
		frappe.throw("找不到这笔供应方付款 " + name)
	doc = frappe.get_doc(PAYMENT, name, for_update=True, check_permission="read")
	if doc.payment_type != "Pay" or doc.party_type != "Supplier" or doc.docstatus not in ((1, 2) if cancelled else (1,)):
		frappe.throw("这笔单不是有效的供应方付款 " + name)
	return doc


def _group_payment_names(request, filters, amount, reference, *, identity=""):
	values = (request.get("source_message"), *(request.get("source_message_ids") or ()))
	messages = {source_message(value) for value in values} - {""}
	if not messages:
		return set()
	rows = frappe.get_all(PAYMENT, filters={**filters, "bizhub_source_message": ["in", sorted(messages)]},
		fields=["name", "reference_no", "paid_amount", "bizhub_source_key"])
	return {row.name for row in rows if cents(row.paid_amount) == cents(amount)
		and not (reference and (other := _real_reference(row.reference_no)) and reference != other)
		and not _distinct_slotted_source(identity, _identity_of(row.get("bizhub_source_key")))}


def _same_payment(request, identity, supplier, amount, reference):
	doc = _source_doc(PAYMENT, identity, payment_type="Pay", party_type="Supplier")
	filters = {"docstatus": 1, "payment_type": "Pay", "party_type": "Supplier", "party": supplier}
	if request.get("source_message_ids"):
		names = _group_payment_names(request, filters, amount, reference, identity=identity)
		if doc:
			names.add(doc.name)
		if len(names) > 1:
			frappe.throw("这组消息对应多张有效付款单，请先核对原付款：" + "、".join(sorted(names)))
		if names and not doc:
			doc = _supplier_payment(names.pop())
			return doc, bool(doc.get("bizhub_source_key"))
	if doc:
		return doc, True
	if reference:
		name = frappe.db.get_value(PAYMENT, {**filters, "reference_no": reference, "paid_amount": amount}, "name")
		if name:
			return _supplier_payment(name), False
	message = source_message(request.get("source_message"))
	if message:
		for row in frappe.get_all(PAYMENT, filters={**filters, "bizhub_source_message": message},
				fields=["name", "reference_no", "bizhub_source_key"]):
			other = _real_reference(row.reference_no)
			if (not (reference and other and reference != other)
					and not _distinct_slotted_source(identity, _identity_of(row.get("bizhub_source_key")))):
				return _supplier_payment(row.name), False
	return None, False


def _purchase_allocations(rows):
	return _allocations(rows, "purchase_invoice", "应付单", number=_number)


def _references(allocations, *, include_amount=True):
	return [{"reference_doctype": INVOICE, "reference_name": name,
		**({"allocated_amount": amount} if include_amount else {})} for name, amount in sorted(allocations.items())]


@frappe.whitelist(methods=["POST"])
def pay_supplier(payload=None):
	from erpnext.accounts.party import get_party_account

	request = _request(payload)
	supplier, amount = _text(request.get("supplier")), _number(request.get("amount"))
	if not supplier or amount <= 0:
		frappe.throw("付款要写供应方和大于 0 的金额")
	posting = _date(request.get("posting_date")) or frappe.utils.today()
	mode, reference = _text(request.get("mode_of_payment")), _real_reference(request.get("reference_no"))
	entity, company = _entity(request.get("entity")), _company()
	total = _purchase_allocations(request.get("allocations"))
	content = {"supplier": supplier, "amount": amount, "posting_date": posting, "mode": mode,
		"reference_no": reference, "entity": entity, "allocations": total}
	key = _source_key(request, f"{PREFIX}:payment", content)
	identity = _identity_of(key)
	if target := _text(request.get("payment_entry")):
		# 更正入口指明改哪一笔（如现金改转账）：原付款没有来源键也能按原生作废＋修订更正，挂接照旧跟过去。
		# 为什么：旧付款多半没有来源键，按流水号认出来会当成“内容不同的另一笔”拦下，所有者答了“改成转账”也落不了账（12-07）。
		old, same_source = _supplier_payment(target), True
		if old.party != supplier or cents(old.paid_amount) != cents(amount):
			frappe.throw("更正付款不改供应方和金额，请核对原付款")
	else:
		old, same_source = _same_payment(request, identity, supplier, amount, reference)
	if not old and request.get("reissue") is not True:
		cancelled = _source_doc(PAYMENT, identity, docstatus=2, payment_type="Pay", party_type="Supplier")
		if cancelled or _group_payment_names(request,
				{"docstatus": 2, "payment_type": "Pay", "party_type": "Supplier", "party": supplier},
				amount, reference, identity=identity):
			frappe.throw("这笔付款已作废，原消息重交不再记")
	if old:
		linked = {name: value for (kind, name), value in _linked(old).items() if kind == INVOICE and cents(value) > 0}
		if request.get("allocations") is None:
			total = linked
		if not request.get("entity"):
			entity = _entity(old.get("payer_entity"))
		old_reference = _real_reference(old.reference_no)
		old_mode = _text(old.mode_of_payment)
		reference = reference or old_reference
		mode = mode or old_mode
		same_details = (old.party == supplier and cents(old.paid_amount) == cents(amount)
			and _date(old.posting_date) == posting and (not old_mode or old_mode == mode)
			and (not old_reference or reference == old_reference)
			and (not request.get("entity") or _entity(old.get("payer_entity")) == entity))
		if same_details:
			# 后面的采购可能已用了这笔预付。重送付款原话不能把后续挂接撤掉。
			if request.get("merge_allocations"):
				if any(name in linked and cents(linked[name]) != cents(value) for name, value in total.items()):
					frappe.throw("这笔付款已经挂了不同的金额，请先核对原挂接")
				missing = {name: value for name, value in total.items() if name not in linked}
				if missing:
					if cents(sum(linked.values()) + sum(missing.values())) > cents(amount):
						frappe.throw("这笔付款的剩余金额不够挂这张应付单")
					return _run(request, [{"op": "reconcile", "doctype": PAYMENT, "name": old.name,
						"allocations": _references(missing)}], f"补上付款 {old.name} 的采购挂接") | {"name": old.name}
			return _done("payment", old.name, f"这笔付款已经记过（{old.name}）")
		if not same_source:
			frappe.throw(f"付款 {old.name} 的流水号或来源消息已记过，内容不同，请核对原付款")
	if old:
		identity = _identity_of(old.bizhub_source_key) or identity
		if request.get("merge_allocations"):
			total = {**linked, **total}
		content.update(entity=entity, allocations=total, reference_no=reference, mode=mode)
		key = _source_key({"source_key": identity}, f"{PREFIX}:payment", content)
	if cents(sum(total.values())) > cents(amount):
		frappe.throw("挂接合计超过付款金额")
	actions = _masters(supplier, entity)
	basis = _text(request.get("basis"))
	doc = {"payment_type": "Pay", "company": company, "party_type": "Supplier", "party": supplier,
		"posting_date": posting, "set_posting_time": 1, **_bank_side(company, mode, entity=entity),
		"paid_to": get_party_account("Supplier", supplier if frappe.db.exists("Supplier", supplier) else None, company), "paid_amount": amount, "received_amount": amount,
		"reference_no": reference or identity, "reference_date": posting, "mode_of_payment": mode or None,
		"payer_entity": entity, "bizhub_source_key": key,
		"bizhub_source_message": source_message((old.get("bizhub_source_message") if old else None) or request.get("source_message")),
		"references": _references(total)}
	if basis:
		doc.update(custom_remarks=1, remarks=basis)
	if old:
		doc["amended_from"] = old.name
		actions.append({"op": "cancel", "doctype": PAYMENT, "name": old.name})
	actions.append({"ref": "payment", "op": "submit", "doctype": PAYMENT, "doc": doc,
		"attachments": request.get("attachments")})
	if old:
		actions += _note(PAYMENT, "$payment", basis, "更正付款")
	if not total:
		# 认不出付的是哪张应付单（读单带 auto_allocate）：按应付单记账日期从早到晚挂满，挂不下的留作预付（所有者 11-19）
		actions += _by_date(request, "$payment")
	return _run(request, actions, f"给{supplier}{'更正' if old else '记'}一笔付款 {amount:,.2f}，挂 {len(total)} 张应付单", "payment")


@frappe.whitelist(methods=["POST"])
def set_payment_allocations(payload=None):
	request = _request(payload)
	name = _text(request.get("payment_entry"))
	_supplier_payment(name)
	return _set_payment_allocations(request, name, _purchase_allocations(request.get("allocations")), INVOICE, "付款")


def _purchase_doc(request, *, cancelled=False):
	targets = [(doctype, _text(request.get(field))) for doctype, field in
		((INVOICE, "purchase_invoice"), (ORDER, "purchase_order")) if _text(request.get(field))]
	if len(targets) != 1:
		frappe.throw("请填写一张应付单或采购订单")
	doctype, name = targets[0]
	if not frappe.db.exists(doctype, name):
		frappe.throw("找不到这张采购单 " + name)
	doc = frappe.get_doc(doctype, name, for_update=True, check_permission="read")
	if doc.docstatus not in ((1, 2) if cancelled else (1,)):
		frappe.throw("这张采购单还未提交或已经作废 " + name)
	return doc


def _purchase_line(line, request):
	supplier, item = _text(line.get("supplier")), _text(line.get("item_code"))
	qty, amount = _number(line.get("qty")), line.get("amount")
	if not supplier or not item or qty <= 0:
		frappe.throw("采购行要写供应方、货品和大于 0 的数量")
	if "amount" not in line or (amount is not None and _number(amount) < 0):
		frappe.throw("请填写采购金额，金额未定时填空值")
	amount = _number(amount) if amount is not None else None
	doctype = ORDER if amount is None else INVOICE
	stock_uom = frappe.db.get_value("Item", item, "stock_uom")
	if line.get("stock_receipt"):
		receipt = line.get("received") or {}
		if not amount or not receipt.get("warehouse") or not receipt.get("batch_no") or not stock_uom:
			frappe.throw("按采购价入库要有库存货品、正金额、仓库和批号")
		if not frappe.db.get_value("Item", item, "is_stock_item") or stock_uom != line.get("uom"):
			frappe.throw("采购入库要用库存货品的计量单位")
	uom = _text(line.get("uom")) or stock_uom or "Nos"
	entity = _entity(line.get("entity"))
	posting = _date(line.get("posting_date"))
	if not posting:
		frappe.throw("采购行要写业务日期")
	received = line.get("received")
	if doctype == ORDER and received and received.get("date"):
		posting = min(posting, _date(received["date"]))
	rate = _rate(amount, qty) if amount is not None else 0
	row = {"item_code": item, "qty": qty, "uom": uom, "rate": rate, "price_list_rate": rate}
	order_name = _text(line.get("subcontracting_order"))
	if order_name:
		order = frappe.get_doc("Subcontracting Order", order_name, for_update=True, check_permission="read")
		if (amount is None or order.docstatus != 1 or order.company != _company() or order.supplier != supplier
				or _date(order.transaction_date) > posting):
			frappe.throw("委外订单、加工方、应付日期或金额对不上")
		po = frappe.get_doc(ORDER, order.purchase_order, check_permission="read")
		service_rows = {item.purchase_order_item for item in order.items}
		po_detail = line.get("purchase_order_item")
		matches = [detail for detail in po.items if detail.name in service_rows and detail.item_code == item
			and (not po_detail or detail.name == po_detail)]
		if po.docstatus != 1 or not po.is_subcontracted or len(matches) != 1:
			frappe.throw("这张委外订单的加工费采购行不唯一，须核对具体规格")
		uom = matches[0].uom
		row.update(purchase_order=po.name, po_detail=matches[0].name, uom=uom)
	bill_date = _date(line.get("bill_date"))
	doc = {"supplier": supplier, "company": _company(), "payer_entity": entity, "ignore_pricing_rule": 1}
	if doctype == ORDER:
		doc.update(transaction_date=posting, schedule_date=posting)
		row["schedule_date"] = posting
	else:
		doc.update(posting_date=posting, set_posting_time=1, bill_date=bill_date or None, update_stock=0)
		if request.get("allocate_advances") and not held("Supplier", supplier):
			# 先付后开单的（预存电费：月初付款，月底才出账单）：开应付单时用 ERPNext 自带“自动分配预付”把这家还没挂的
			# 付款按先后挂上。为什么：付款记账时按先后挂满（所有者 11-19），多出的留作预付；之后没人再挂，月账单一直显示没付、
			# 预付一直显示“还没挂到采购应付单上”（12-08 国网 6 万）。只给调用方点名要的用（电费），勾了“这家付款先挂着”的不挂。
			doc["allocate_advances_automatically"] = 1
	content = {"supplier": supplier, "item_code": item, "qty": qty, "uom": uom, "amount": amount,
		"posting_date": posting, "bill_date": bill_date if doctype == INVOICE else "", "entity": entity}
	if order_name:
		content.update(subcontracting_order=order_name, po_detail=row["po_detail"])
	doc["bizhub_source_key"] = _source_key(line, f"{PREFIX}:line", content)
	row["description"] = line.get("description") or line.get("item_name") or item
	basis = _text(request.get("basis"))
	note = ""
	if amount is not None and line.get("stated_rate") is not None:
		stated_rate = _number(line["stated_rate"])
		stated = qty * stated_rate
		if cents(stated) != cents(amount):
			note = (f"原话数量 {qty} × 原话单价 {stated_rate} ＝ {stated:,.2f}，和原话金额 {amount:,.2f} 对不上。"
				"按原话金额记（金额是原话直接说的总数，单价可能是约数或口误）")
	doc["remarks"] = "；".join(part for part in (note, basis) if part)
	masters = _masters(supplier, entity, item=item, item_name=_text(line.get("item_name")) or item,
		uom=uom, stock_uom=stock_uom, preview=bool(request.get("preview")))
	return doctype, doc, row, masters, note and doc["remarks"]


def _rate(amount, qty):
	"""单价＝金额÷数量（9 位）；乘回去差一分就不记（ERPNext 按数量×单价算金额，不能让应付差钱）。"""
	rate = round(Decimal(str(amount)) / Decimal(str(qty)), 9)
	if cents(float(rate * Decimal(str(qty)))) != cents(amount):
		frappe.throw(f"金额 {flt(amount):,.2f} 按数量 {flt(qty, 9)} 除出的单价乘不回原金额，请改用合适的单位或数量")
	return float(rate)


def _same_line(old, doc, row, *, compare_price=True):
	if str(old.get("bizhub_source_key") or "").split("~", 1)[0] == doc["bizhub_source_key"]:
		return True
	if old.doctype == INVOICE and old.get("is_opening") == "Yes":
		# 照抄期老单（期初、占位单位 Nos 数量 1，起算日前老单不动）：老消息重交只按钱这一面认——供应方、日期、金额一样就是已记过
		return (old.supplier == doc["supplier"] and old.company == doc["company"]
			and doc.get("posting_date") in (_date(old.get("bill_date")), _date(old.posting_date))
			and cents(old.grand_total) == cents(row["qty"] * row["rate"]))
	if len(old.items) != 1:
		return False
	before = old.items[0]
	posting = "transaction_date" if old.doctype == ORDER else "posting_date"
	return (old.supplier == doc["supplier"] and old.company == doc["company"]
		and _entity(old.get("payer_entity")) == doc["payer_entity"]
		and _date(old.get(posting)) == doc[posting]
		and (old.doctype == ORDER or _date(old.bill_date) == _date(doc.get("bill_date")))
		and before.item_code == row["item_code"] and before.uom == row["uom"]
		and all(before.get(field) == row[field] for field in ("purchase_order", "po_detail") if field in row)
		and flt(before.qty, 9) == flt(row["qty"], 9)
		and (not compare_price or (flt(before.rate, 9) == flt(row["rate"], 9)
			and cents(before.amount) == cents(row["qty"] * row["rate"]))))


def _receipt_action(doctype, name, items, doc, received, identity, *, previous_rows=()):
	link = PURCHASE_RECEIPT_LINKS.get(doctype)
	posting = _date(received.get("date"))
	if not posting:
		frappe.throw("到货要写日期")
	rows = []
	for row_name, item in items:
		row = {key: item.get(key) for key in ("item_code", "description", "qty", "uom", "rate", "conversion_factor") if item.get(key) is not None}
		if link:
			field, row_field = link
			row.update({field: name, row_field: row_name})
		if frappe.db.get_value("Item", item.get("item_code"), "is_stock_item"):
			if received.get("warehouse"):
				row["warehouse"] = received["warehouse"]
			batch = received.get("batch_no")
			if not batch and previous_rows and frappe.db.get_value("Item", item.get("item_code"), "has_batch_no"):
				batches = {receipt_batch(prior) for prior in previous_rows
					if prior.item_code == item.get("item_code")}
				if len(batches) > 1 or None in batches:
					frappe.throw("原收货行没有唯一批号，请填写本次收货批号")
				batch = next(iter(batches), None)
			if batch:
				row.update(batch_no=batch, use_serial_batch_fields=1)
			if not flt(row.get("rate")):
				row["allow_zero_valuation_rate"] = 1
		rows.append(row)
	content = {"name": name, "received": received} if link else {
		"supplier": doc["supplier"], "company": doc["company"], "received": received,
		"rows": [{field: row[field] for field in ("item_code", "qty", "uom")} for row in rows],
	}
	key = _source_key({"source_key": identity}, f"{PREFIX}:receipt", content)
	return {"op": "submit", "doctype": RECEIPT, "doc": {
		"supplier": doc.get("supplier"), "company": doc.get("company"), "posting_date": posting,
		"set_posting_time": 1, "bizhub_source_key": key, "items": rows}}


def _receipt_only(line, request, ref):
	receipt = line.get("received")
	estimate = _number(line["receipt_only_rate"])
	if line.get("amount") is not None or not receipt or estimate <= 0:
		frappe.throw("只收货要用正的估价并填写到货资料，采购金额须留空")
	# Reuse the stock purchase validation and item fields, with no payable action.
	_, doc, row, masters, _ = _purchase_line(
		{**line, "amount": estimate * _number(line["qty"]), "stock_receipt": True}, request)
	row["rate"] = row["price_list_rate"] = estimate
	identity = _identity_of(doc["bizhub_source_key"])
	action = _receipt_action(None, None, [(None, row)], doc, receipt, identity)
	action.update(ref=ref, attachments=request.get("attachments"))
	action["doc"].update(remarks="；".join(filter(None, (doc["remarks"], _text(line.get("receipt_only_note"))))),
		bizhub_source_message=source_message(request.get("source_message")), ignore_pricing_rule=1)
	key = action["doc"]["bizhub_source_key"]
	current = _source_doc(RECEIPT, identity)
	if current and _text(current.bizhub_source_key).split("~", 1)[0] == key:
		return RECEIPT, current.name, identity, [], False
	if request.get("reissue") is not True and (earlier := _superseded(RECEIPT, key)):
		return RECEIPT, current.name if current else earlier, identity, [], True
	if current or _source_doc(INVOICE, identity) or _source_doc(ORDER, identity):
		frappe.throw("同一来源已记采购或收货，内容不同请先核对原单")
	return RECEIPT, f"${ref}", identity, [*masters, action], False


def _receipt_candidates(supplier, item_code, window):
	receipts = frappe.get_all(RECEIPT, filters={
		"supplier": supplier, "company": _company(), "docstatus": 1, "is_return": 0,
	}, fields=["name", "posting_date"], order_by="posting_date asc, name asc")
	if not receipts:
		return []
	by_name = {receipt.name: receipt for receipt in receipts}
	items = frappe.get_all("Purchase Receipt Item", filters={
		"parent": ["in", list(by_name)], "item_code": item_code, "docstatus": 1, "billed_amt": 0,
	}, fields=["name", "parent", "idx", "qty", "uom", "rate", "purchase_invoice"], order_by="parent asc, idx asc, name asc")
	if not items:
		return []
	billed = set(frappe.get_all("Purchase Invoice Item", filters={
		"pr_detail": ["in", [item.name for item in items]], "docstatus": 1,
	}, pluck="pr_detail"))
	choices = [{
		"purchase_receipt": item.parent, "purchase_receipt_item": item.name, "idx": item.idx,
		"qty": item.qty, "uom": item.uom, "estimated_rate": item.rate,
		"posting_date": _date(by_name[item.parent].posting_date),
	} for item in items if not item.purchase_invoice and item.name not in billed]
	if window:
		choices.sort(key=lambda choice: not window[0] <= choice["posting_date"] <= window[1])
	return choices


@frappe.whitelist(methods=["POST"])
def purchase_receipt_candidates(payload=None):
	request = _request(payload)
	supplier, item_code = _text(request.get("supplier")), _text(request.get("item_code"))
	if not supplier or not item_code:
		frappe.throw("查未开票收货行要指定供应方和货品")
	return {"candidates": _receipt_candidates(supplier, item_code, request.get("receipt_match_window"))[:10]}


def _selected_receipt_line(choice, doc, row):
	# Take current locking reads before planning any actions so a concurrent
	# submit or cancellation sends the whole batch back for review.
	selected = choice["purchase_receipt_item"]
	receipt = frappe.db.get_value(RECEIPT, choice["purchase_receipt"],
		["supplier", "company", "docstatus", "is_return", "status"], as_dict=True, for_update=True)
	if (not receipt or receipt.docstatus != 1 or receipt.is_return or receipt.status == "Closed"
			or receipt.supplier != doc["supplier"] or receipt.company != doc["company"]):
		return None
	item = frappe.db.get_value("Purchase Receipt Item", selected,
		["parent", "docstatus", "item_code", "qty", "uom", "billed_amt", "purchase_invoice"],
		as_dict=True, for_update=True)
	if (not item or item.parent != choice["purchase_receipt"] or item.docstatus != 1
			or item.item_code != row["item_code"] or item.purchase_invoice or flt(item.billed_amt)
			or frappe.db.get_value("Purchase Invoice Item",
				{"pr_detail": selected, "docstatus": 1}, "name", for_update=True)):
		return None
	return item


def _receipt_matches(receipts, received):
	if not received:
		return not receipts
	return bool(receipts) and all(_date(receipt.posting_date) == _date(received.get("date")) and
		all((not received.get("warehouse") or received["warehouse"] == row.warehouse)
			and (not received.get("batch_no") or received["batch_no"] == row.batch_no or (
				row.serial_and_batch_bundle and frappe.db.exists("Serial and Batch Entry",
					{"parent": row.serial_and_batch_bundle, "batch_no": received["batch_no"]})))
			for row in receipt.items if frappe.db.get_value("Item", row.item_code, "is_stock_item")) for receipt in receipts)


def _receipt_cancels(doc, receipts):
	field, _ = PURCHASE_RECEIPT_LINKS[doc.doctype]
	if any(any(row.get(field) != doc.name for row in receipt.items) for receipt in receipts):
		frappe.throw("收货单还挂着其它采购单，请先在 ERPNext 核对并处理收货单")
	return [{"op": "cancel", "doctype": RECEIPT, "name": receipt.name} for receipt in receipts]


def _pricing_action(order, lines, posting, bill_date, basis, ref, *, key=None):
	values = {"posting_date": posting, "set_posting_time": 1, "bill_date": bill_date or None,
		"payer_entity": _entity(order.get("payer_entity"))}
	if basis:
		values["remarks"] = basis
	identity = _identity_of(order.get("bizhub_source_key")) or f"{PREFIX}:order:{order.name}"
	values["bizhub_source_key"] = key or _source_key({"source_key": identity}, f"{PREFIX}:price",
		{"order": order.name, "lines": lines, "posting_date": posting, "bill_date": bill_date})
	return {"ref": ref, "op": "invoice_from", "lines": lines, "doc": values}


def _line_reminders(doctype, target, note):
	if not note:
		return []
	return [{"op": "remind", "doctype": doctype, "name": target, "description": note,
		"key_prefix": "procurement:line_amount_mismatch",
		"user": user, "per_recipient": True} for user in active_role_recipients(["Purchase Manager"])]


def _superseded(doctype, key):
	"""同一来源原样再交：这次交来的内容，这个来源以前交过一模一样的一版（来源键尾是内容摘要，键相同就是内容相同），
	那一版已经作废——被后来的更正、重搬、值班台修订或作废取代了。按 ERPNext 原生修订链（作废的旧版保留原来源键）认，
	不看是谁改的：照抄期、重搬的版本来源键另有摘要或带 ``~n``，更正入口的版本摘要算的是“改了什么”，都对不上这次的键。"""
	return frappe.db.get_value(doctype, {"docstatus": 2, "bizhub_source_key": key}, "name")


def _receipt_superseded(identity, received):
	"""到货这句以前说过、后来被更正或撤掉：这一行（各版应付单／订单）有作废的收货单，日期、仓库、批号和这次一样。"""
	names = {doctype: frappe.get_all(doctype, filters={"bizhub_source_key": ["like", f"{identity}:%"]},
		fields=["name", "bizhub_source_key"]) for doctype in (INVOICE, ORDER)}
	for doctype, rows in names.items():
		field, _row_field = PURCHASE_RECEIPT_LINKS[doctype]
		for row in rows:
			if _identity_of(row.bizhub_source_key) != identity:
				continue
			cancelled = frappe.get_all("Purchase Receipt Item", filters={field: row.name, "docstatus": 2},
				pluck="parent", distinct=True)
			if any(_receipt_matches([frappe.get_doc(RECEIPT, name)], received) for name in sorted(set(cancelled))):
				return True
	return False


def _line_actions(line, request, ref, candidates, claimed, review):
	"""一行采购的动作。最后一项为真＝这行是原样再交的旧话（见 ``_superseded``），零写入，以后来的决定为准。"""
	received = line.get("received")
	if received is not None and (not isinstance(received, dict) or not _date(received.get("date"))):
		frappe.throw("到货要填写日期；撤到货请明确传空")
	if line.get("receipt_only_rate") is not None:
		return _receipt_only(line, request, ref)
	selected = _text(line.get("purchase_receipt_item"))
	if line.get("stock_receipt") and line.get("qty") in (None, ""):
		# 只用明确选中的收货行补克数；下面沿用正式关系核对和加锁读回。
		qty = frappe.db.get_value("Purchase Receipt Item", selected, "qty") if selected else None
		if not qty:
			candidates[ref] = _receipt_candidates(_text(line.get("supplier")), _text(line.get("item_code")),
				line.get("receipt_match_window"))
			review[ref] = ("formal_relation_ambiguous", "请确认这笔发票对应的未开票收货行")
			return INVOICE, f"${ref}", _identity_of(_source_key(line, f"{PREFIX}:line", line)), [], False
		line = {**line, "qty": qty}
	doctype, doc, row, masters, note = _purchase_line(line, request)
	identity = _identity_of(doc["bizhub_source_key"])
	invoice = _source_doc(INVOICE, identity)
	order = _source_doc(ORDER, identity)
	old = (order or invoice) if doctype == ORDER else (invoice or order)
	replay = request.get("reissue") is not True   # 人确认要照这次内容重记的传 reissue，同付款
	if replay and not (old and _same_line(old, doc, row)):
		earlier = _superseded(doctype, doc["bizhub_source_key"])
		if earlier:
			return doctype, old.name if old else earlier, identity, [], True
	if old and old.doctype == INVOICE and doctype == ORDER:
		frappe.throw("这行已有应付单，要撤掉金额请先核对并作废应付单")
	actions, target = [], f"${ref}"
	old_items = (old.get("items") or []) if old else []
	receipt_given = "received" in line
	if selected and (not line.get("stock_receipt") or (old and
			(len(old_items) != 1 or old_items[0].get("pr_detail") != selected
				or not _same_line(old, doc, row, compare_price=False)))):
		review[ref] = ("formal_relation_ambiguous", "所选收货行与这笔采购的原单对不上")
		return doctype, target, identity, [], False
	if any(item.get("pr_detail") for item in old_items):
		if (len(old_items) != 1 or old.supplier != doc["supplier"] or old.company != doc["company"]
				or any(old_items[0].get(field) != row[field] for field in ("item_code", "uom"))
				or Decimal(str(old_items[0].qty)) != Decimal(str(line["qty"]))):
			frappe.throw("这张应付单已从收货单开出，供应方、货品和数量请先核对原收货单")
		row.update(qty=old_items[0].qty, rate=_rate(line["amount"], old_items[0].qty))
		receipt_given = False
	receipts = _purchase_receipts(old.doctype, old.name) if old and receipt_given else []
	receipt_same = _receipt_matches(receipts, received) if receipt_given else True
	receipt_basis = old
	if doctype == INVOICE and order and invoice and any(item.get("purchase_order") == order.name for item in invoice.items):
		receipt_basis = order
		if receipt_given:
			receipts = _purchase_receipts(ORDER, order.name)
			receipt_same = _receipt_matches(receipts, received)
	if replay and receipt_given and not receipt_same and _receipt_superseded(identity, received):
		receipt_same = True   # 到货是旧话：现在的收货单（更正后的）不动
	if old is None and line.get("stock_receipt"):
		choices = _receipt_candidates(doc["supplier"], row["item_code"], line.get("receipt_match_window"))
		candidates[ref] = choices
		if choices or selected:
			choice = next((item for item in choices if item["purchase_receipt_item"] == selected), None)
			item = _selected_receipt_line(choice, doc, row) if choice and selected not in claimed else None
			if not item:
				review[ref] = ("formal_relation_ambiguous", "请确认这笔发票对应的未开票收货行")
				return doctype, target, identity, [], False
			qty = Decimal(str(line["qty"]))
			rate = Decimal(str(line["stated_rate"] if line.get("stated_rate") is not None else row["rate"]))
			if (item.uom != row["uom"] or Decimal(str(item.qty)) != qty
					or cents(qty * rate) != cents(line["amount"])):
				review[ref] = ("numeric_closure_failed", "所选收货行的克数或发票数量、单价、金额对不上")
				return doctype, target, identity, [], False
			claimed.add(selected)
			actions.extend(masters)
			actions.append({"ref": ref, "op": "invoice_from", "doc": doc,
				"lines": [{"pr_detail": selected, "qty": item.qty, "rate": float(rate)}],
				"attachments": request.get("attachments")})
			return doctype, target, identity, actions, False
	if (received and receipts and not received.get("batch_no") and len(old_items) == 1
			and frappe.db.get_value("Item", row["item_code"], "has_batch_no")
			and old_items[0].item_code != row["item_code"]):
		frappe.throw("换了收货货品，请填写本次收货批号")
	if old and old.doctype == ORDER and doctype == INVOICE:
		if (len(old.items) != 1 or old.supplier != doc["supplier"] or old.company != doc["company"]
				or old.items[0].item_code != row["item_code"] or old.items[0].uom != row["uom"]
				or flt(old.items[0].qty, 9) != flt(row["qty"], 9)
				or _entity(old.get("payer_entity")) != doc["payer_entity"]):
			frappe.throw("定价用原采购订单的供应方、货品、数量、单位和主体；请先更正订单")
		actions.append(_pricing_action(old, [{"po_detail": old.items[0].name, "rate": row["rate"]}],
			doc["posting_date"], doc["bill_date"], doc["remarks"], ref, key=doc["bizhub_source_key"]))
		actions[-1]["attachments"] = request.get("attachments")
	elif old and _same_line(old, doc, row):
		target = old.name
	elif row.get("po_detail") and not old:
		actions.extend(masters)
		actions.append({"ref": ref, "op": "invoice_from", "lines": [{
			"po_detail": row["po_detail"], "qty": row["qty"], "rate": row["rate"],
		}], "doc": doc, "attachments": request.get("attachments")})
	elif old:
		if len(old.items) != 1:
			frappe.throw("同一来源的采购单有多行，请按原单行号更正")
		if row.get("po_detail") and old.items[0].get("po_detail") != row["po_detail"]:
			frappe.throw("原应付单与本次选择的委外采购行不同，请先核对原单及付款关联")
		actions.extend(masters)
		if not doc["remarks"]:
			doc.pop("remarks")
		actions.append({"ref": ref, "op": "amend", "doctype": doctype, "name": old.name,
			"items": [{"row": old.items[0].name, **row}], "doc": doc, "replace_receipts": not receipt_same and receipt_basis is old,
			"attachments": request.get("attachments")})
		actions += _note(doctype, target, request.get("basis"), "更正采购")
	else:
		actions.extend(masters)
		actions.append({"ref": ref, "op": "submit", "doctype": doctype, "doc": {**doc, "items": [row]},
			"attachments": request.get("attachments")})
	if receipt_given and not receipt_same:
		if receipt_basis and (target == receipt_basis.name or (receipt_basis.doctype == ORDER and doctype == INVOICE)):
			actions.extend(_received_actions(receipt_basis, received, receipts))
		else:
			if receipt_basis and receipts:
				_receipt_cancels(receipt_basis, receipts)  # 核对是否还挂着其它采购单
			if received:
				actions.append(_receipt_action(doctype, target, [(f"${ref}.items.0", row)], doc, received,
					identity + "/receipt", previous_rows=[item for receipt in receipts for item in receipt.items]))
	if target.startswith("$"):
		actions.extend(_line_reminders(doctype, target, note))
	return doctype, target, identity, actions, False


def _line_links(line, doctype, target, vat_actions):
	if (line.get("pay_from") or line.get("vat")) and doctype != INVOICE:
		frappe.throw("金额未定，请先定价开应付单再挂付款或发票")
	actions = []
	payments = _allocations(line.get("pay_from"), "payment_entry", "付款单", number=_number)
	for payment, amount in payments.items():
		old = _supplier_payment(payment)
		linked = _linked(old).get((INVOICE, target), 0) if not target.startswith("$") else 0
		if cents(linked) == cents(amount):
			continue
		if linked or target.startswith("$"):
			actions.append({"op": "unreconcile", "doctype": PAYMENT, "name": payment,
				"references": _references({target: 0}, include_amount=False)})
		actions.append({"op": "reconcile", "doctype": PAYMENT, "name": payment,
			"allocations": _references({target: amount})})
	for vat, amount in _allocations(line.get("vat"), "vat_invoice", "增值税发票", number=_number).items():
		doc = frappe.get_doc(VAT, vat, for_update=True, check_permission="read")
		if doc.direction != "进项" or doc.docstatus != 1:
			frappe.throw("请填写有效的进项增值税发票 " + vat)
		rows = vat_actions.setdefault(vat, {})
		rows[target] = amount if flt(doc.grand_total) > 0 else -amount
	return actions


def _retire_targets(identities, wanted):
	if not isinstance(identities, list) or any(not isinstance(key, str) or not key.strip() for key in identities):
		frappe.throw("请按来源列出要撤掉的采购行")
	if wanted.intersection(identities):
		frappe.throw("同一采购行不能同时保留和撤掉")
	targets = []
	for doctype in (INVOICE, ORDER, RECEIPT):
		for identity in sorted(set(identities)):
			doc = _source_doc(doctype, identity)
			if doc is not None:
				targets.append(doc)
	return targets


def _earlier_version(kept, targets):
	"""这次交来的行集合是不是这条来源更早的一版（C213，#3760）：留着的行都和账上一样（没有要改的），要撤的行全是在留着的
	行之后才记上的——也就是这次交来的正是后来多出那几行之前的样子。为什么：原消息后来改成多了一行，再交更早那一版时，
	逐行看每行都“没变”，按差集会把后来多的那行撤掉；要按整版比，认出是旧版就整次零写（同 ``_superseded`` 原样再交的旧话
	不盖回后来的决定）。真要按这版删掉后来那行的，由人确认后带 reissue 重交。"""
	if not kept or not targets:
		return False
	latest = max(frappe.db.get_value(doctype, name, "creation") for doctype, name in kept)
	return all(doc.creation > latest for doc in targets)


def _retire_purchase_lines(targets):
	for doc in targets:
		if doc.doctype == INVOICE and any(frappe.db.exists(table, {
			"reference_doctype": INVOICE, "reference_name": doc.name, "docstatus": 1,
		}) for table in ("Payment Entry Reference", "VAT Invoice Allocation")):
			frappe.throw(f"应付单 {doc.name} 还挂着付款或进项发票，请先撤挂，再重交整张采购单")
	receipts = {}
	for doc in targets:
		if doc.doctype in PURCHASE_RECEIPT_LINKS:
			for action in _receipt_cancels(doc, _purchase_receipts(doc.doctype, doc.name)):
				receipts[action["name"]] = action
	return [*receipts.values(), *({"op": "cancel", "doctype": doc.doctype, "name": doc.name} for doc in targets)]


@frappe.whitelist(methods=["POST"])
def put_purchase_lines(payload=None):
	request = _request(payload)
	if version := request.get("electricity_record"):
		# Keep the source row locked through posting so an older in-flight bill cannot amend a newer one.
		modified = frappe.db.get_value("Electricity Record", version["name"], "modified", for_update=True)
		if not modified or str(modified) != version["modified"]:
			return {"status": "superseded", "docs": {}}
	lines = request.get("lines") or []
	retire = request.get("retire", [])
	if not lines and not retire:
		frappe.throw("请填写要记的采购行")
	# 同一本账的采购行办理串行，查同来源现单在拿到锁以后读（C210a，#3760）。为什么：已有现单时后面按单加行锁，
	# 第一次记时还没有单可锁，同一来源两次并发提交（内容不同）都查成“没有”，各开一张有效应付单，钱记两遍。
	# 来源身份在账上没有自己的行，两次提交的供应方也可能读得不一样，所以锁本账公司这一行（同收付款锁账户、交单锁客户的做法）。
	frappe.db.get_value("Company", _company(), "name", for_update=True)
	actions, links, known, vat_actions, seen, superseded = [], [], {}, {}, set(), []
	candidates, claimed, review, kept = {}, set(), {}, []
	for index, line in enumerate(lines):
		ref = f"line{index}"
		doctype, target, identity, planned, stale = _line_actions(line, request, ref, candidates, claimed, review)
		if identity in seen:
			frappe.throw("同一来源的采购行不能列两次")
		seen.add(identity)
		if ref in review:
			continue
		known.update({ref: target} if not target.startswith("$") else {})
		if stale:
			superseded.append(ref)
			continue
		kept.append((doctype if not target.startswith("$") else None, target))
		actions.extend(planned)
		links.extend(_line_links(line, doctype, target, vat_actions))
	if review:
		risk_code, error = next(iter(review.values()))
		return {"status": "needs_review", "docs": {}, "created": 0, "risk_code": risk_code, "error": error,
			"purchase_receipt_candidates": {ref: candidates.get(ref, []) for ref in review}}
	targets = _retire_targets(retire, seen)
	if (request.get("reissue") is not True and not actions and not links and not vat_actions
			and all(doctype for doctype, _ in kept) and _earlier_version(kept, targets)):
		summary = f"办理 {len(lines)} 行采购"
		return {"status": "already_done", "docs": known, "cancelled": [], "summary": summary,
			"name": known.get("line0"), "superseded": [f"line{index}" for index in range(len(lines))]}
	actions = _retire_purchase_lines(targets) + actions + links
	if superseded and actions:
		# 同内核：内容不在本来源说过的版本里、又有行已被后来的决定改过，不静默盖回也不丢，交人核对。
		frappe.throw("这条来源有的采购行已被后来的更正取代，有的行内容变了，请人核对后再办")
	actions += [{"op": "vat_allocations", "doctype": VAT, "name": name, "merge": True, "allocations": _references(rows)}
		for name, rows in vat_actions.items()]
	summary = f"办理 {len(lines)} 行采购"
	result = _run(request, actions, summary) if actions else {"status": "already_done", "docs": {}, "cancelled": [], "summary": summary}
	result["docs"].update(known)
	result["name"] = result["docs"].get("line0")
	if candidates:
		result["purchase_receipt_candidates"] = candidates
	if superseded:
		result["superseded"] = superseded
	return result


@frappe.whitelist(methods=["POST"])
def amend_purchase(payload=None):
	request = _request(payload)
	old = _purchase_doc(request, cancelled=True)
	items = [dict(row) for row in request.get("items") or []]
	seen = set()
	for row in items:
		name = row.get("row")
		if not name or name in seen:
			frappe.throw("请填写不重复的采购原单行号")
		seen.add(name)
		if (row.get("qty") is not None and _number(row["qty"]) <= 0
				or row.get("rate") is not None and _number(row["rate"]) < 0):
			frappe.throw("数量要大于 0，单价不能为负")
	items = [{key: row[key] for key in ("row", "qty", "rate") if key in row} for row in items]
	doc = {}
	if request.get("posting_date"):
		posting = _date(request["posting_date"])
		if old.doctype == ORDER:
			doc["transaction_date"] = posting
		else:
			doc.update(posting_date=posting, set_posting_time=1)
	if old.doctype == INVOICE and "bill_date" in request:
		doc["bill_date"] = _date(request["bill_date"]) or None
	if "remarks" in request:
		doc["remarks"] = _text(request["remarks"])
	have = {row.name: row for row in old.items}
	if seen - set(have):
		frappe.throw("有些行不在这张采购单上")
	identity = _identity_of(old.get("bizhub_source_key")) or f"{PREFIX}:amend:{old.name}"
	doc["bizhub_source_key"] = _source_key({"source_key": identity}, f"{PREFIX}:amend",
		{"from": old.name, "items": items, "doc": doc})
	if old.docstatus == 2:
		done = _active_by_key(old.doctype, doc["bizhub_source_key"])
		if not done:
			frappe.throw("这张采购单已经作废，找不到这次修订 " + old.name)
		return _done("purchase", done, f"采购单 {old.name} 已经改过")
	if all(row.get(key) is None or flt(have[row["row"]].get(key), 9) == flt(row[key], 9)
			for row in items for key in ("qty", "rate")) and all(
			str(old.get(key) or "") == str(value or "") for key, value in doc.items()
			if key not in ("bizhub_source_key", "set_posting_time")):
		return _done("purchase", old.name, f"采购单 {old.name} 已经是这样")
	actions = [{"ref": "purchase", "op": "amend", "doctype": old.doctype, "name": old.name, "items": items, "doc": doc}]
	actions += _note(old.doctype, "$purchase", request.get("basis"), "更正采购")
	return _run(request, actions, f"修订采购单 {old.name}", "purchase")


@frappe.whitelist(methods=["POST"])
def price_order(payload=None):
	request = _request(payload)
	order = _purchase_doc({"purchase_order": request.get("purchase_order")})
	posting = _date(request.get("posting_date"))
	have = {row.name: row for row in order.items}
	lines = []
	for item in request.get("items") or []:
		row = have.get(item.get("row"))
		price = item.get("rate") if item.get("rate") is not None else item.get("amount")
		if not row or price is None or _number(price) < 0:
			frappe.throw("定价要写原订单行号和有效的单价或金额")
		rate = flt(_number(price), 9) if item.get("rate") is not None else _rate(_number(price), row.qty)
		lines.append({"po_detail": row.name, "rate": rate})
	if not posting or not lines or len({row["po_detail"] for row in lines}) != len(lines):
		frappe.throw("定价要写日期和不重复的订单行")
	action = _pricing_action(order, lines, posting, _date(request.get("bill_date")), _text(request.get("basis")), "invoice")
	return _run(request, [action], f"给订单 {order.name} 定价开应付单", "invoice")


def _received_actions(doc, received, receipts):
	actions = _receipt_cancels(doc, receipts)
	if not received:
		return actions
	identity = _identity_of(doc.get("bizhub_source_key")) or f"{PREFIX}:receipt:{doc.name}"
	if not receipts:
		return [_receipt_action(doc.doctype, doc.name, [(row.name, row) for row in doc.items], doc, received, identity + "/receipt")]
	for receipt in receipts:
		copy = frappe.copy_doc(receipt).as_dict(no_default_fields=True)
		copy.update(amended_from=receipt.name, set_posting_time=1, posting_date=_date(received.get("date")),
			bizhub_source_key=_source_key({"source_key": identity + "/receipt"}, f"{PREFIX}:receipt",
				{"from": receipt.name, "received": received}))
		for before, after in zip(receipt.items, copy["items"]):
			carry_receipt_row(before, after)   # 批号照原行、单价照连着的原单行（定价后收货单价要和订单一致）
			if received.get("warehouse") and frappe.db.get_value("Item", before.item_code, "is_stock_item"):
				after["warehouse"] = received["warehouse"]
			if received.get("batch_no") and frappe.db.get_value("Item", before.item_code, "has_batch_no"):
				after.update(batch_no=received["batch_no"], use_serial_batch_fields=1, serial_and_batch_bundle=None)
		actions.append({"op": "submit", "doctype": RECEIPT, "doc": copy, "copy_receipt_bundles": True})
	return actions


@frappe.whitelist(methods=["POST"])
def set_received(payload=None):
	request = _request(payload)
	doc = _purchase_doc(request)
	if "received" not in request or (request["received"] is not None and not _date(request["received"].get("date"))):
		frappe.throw("请填写到货日期，撤销到货时填空值")
	receipts = _purchase_receipts(doc.doctype, doc.name)
	orders = {row.get("purchase_order") for row in doc.items} if doc.doctype == INVOICE else set()
	if not receipts and any(orders):
		if len(orders) != 1:
			frappe.throw("这张应付单来自多张采购单，请按原采购订单分别改到货")
		doc = _purchase_doc({"purchase_order": orders.pop()})
		receipts = _purchase_receipts(doc.doctype, doc.name)
	if _receipt_matches(receipts, request["received"]):
		return _done("purchase", doc.name, f"采购单 {doc.name} 的到货已经是这样")
	actions = _received_actions(doc, request["received"], receipts)
	actions += _note(doc.doctype, doc.name, request.get("basis"), "更正到货")
	return _run(request, actions, f"更正采购单 {doc.name} 的到货") | {"name": doc.name}


@frappe.whitelist(methods=["POST"])
def cancel(payload=None):
	request = _request(payload)
	doctype, name = request.get("doctype"), _text(request.get("name"))
	if doctype == PAYMENT:
		doc = _supplier_payment(name, cancelled=True)
	elif doctype in PURCHASE_RECEIPT_LINKS:
		doc = _purchase_doc({"purchase_invoice" if doctype == INVOICE else "purchase_order": name}, cancelled=True)
	else:
		frappe.throw("只能作废供应方付款、应付单或采购订单")
	if doc.docstatus == 2:
		return _done("cancelled", name, f"单据 {name} 已作废")
	actions = _receipt_cancels(doc, _purchase_receipts(doctype, name)) if doctype in PURCHASE_RECEIPT_LINKS else []
	if doctype == INVOICE:
		vats = frappe.get_all("VAT Invoice Allocation", filters={"reference_doctype": INVOICE, "reference_name": name,
			"docstatus": 1}, pluck="parent", distinct=True)
		for vat in vats:
			tax_doc = frappe.get_doc(VAT, vat, for_update=True, check_permission="read")
			actions.append({"op": "vat_allocations", "doctype": VAT, "name": vat, "allocations": [
				row.as_dict(no_default_fields=True) for row in tax_doc.allocations
				if row.reference_doctype != INVOICE or row.reference_name != name]})
	actions += _note(doctype, name, request.get("basis"), "作废")
	actions.append({"op": "cancel", "doctype": doctype, "name": name})
	return _run(request, actions, f"作废 {name}")


@frappe.whitelist(methods=["POST"])
def put_vat_invoice(payload=None):
	return _put_vat_invoice(_request(payload), "进项", PREFIX, prepare_party=_masters)


@frappe.whitelist(methods=["POST"])
def set_vat_allocations(payload=None):
	return _set_vat_allocations(_request(payload), "进项")


@frappe.whitelist(methods=["POST"])
def set_vat_face_lines(payload=None):
	return _set_vat_face_lines(_request(payload), "进项")
