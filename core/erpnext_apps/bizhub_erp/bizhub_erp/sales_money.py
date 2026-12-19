"""销售的钱直写口子（T9，总管 11-18 定）：页面、读单、值班台、统一更正写销售的钱都调这里，在 ERPNext 里一次办完。

每个方法收 ``payload``（JSON 文本），都带 ``"preview": true|false``：
- 一句业务话翻成扩展包现成执行器（``ledger_apply.execute``）的一串动作：一次办完、全成或全不成；
  ``preview`` 照常做完再整体回滚；同一来源键已有有效单＝已办过，零写入、返回原单号。
- ``source_key``：咱们的来源身份。读单、值班台由后端给（消息／单据身份）；页面不给，按“页面：经办人＋内容指纹”算，
  同一份内容重交判已办。来源键写成 ``<身份>:<内容摘要>``，和后端 ``identity_of`` 同一认法。
- ``basis``：来源依据（原话、消息号、看原图结论）：销售单、收款单都只写原生 ``remarks``（收款单勾“手写备注”）；依据只留一处（总管 11-18），不写 ``bizhub_basis``；
  改单、改挂、改分配、作废的理由写时间线。``files``：原图附件，写法同 ``ledger_apply``。
- 被拦一律 ``frappe.throw``，只给大白话（不带内部码，页面原样显示）。超额、客户不符、单据状态这类 ERPNext 原生会拦的不重写。
- 返回 ``{"status": "preview"|"applied"|"already_done", "docs": {...}, "summary": "一句大白话"}``。
- 账号：“BizHub 页面写账”（页面）或“BizHub Ledger Writer”（读单、值班台接口）角色；经办人就是调用的 ERPNext 用户。

规矩挂 doc_events（hooks.py），ERPNext 后台原生页面手改也管住：收款查重、增值税发票改分配不超票面。
"""

import frappe
from frappe.utils import flt

from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import cents
from bizhub_erp.ledger_apply import WRITER_ROLE, _linked, invoice_delivery_rates
from bizhub_erp.money_common import (
	_allocations as _money_allocations,
	_bank_side, _by_date, _company, _digest, _distinct_slotted_source, _identity_of, _note, _put_vat_invoice, _request, _run,
	_set_payment_allocations, _set_vat_allocations, _set_vat_face_lines, _source_key as _money_source_key, source_message,
)


def _source_key(request: dict, kind: str, content: dict) -> str:
	return _money_source_key(request, f"bizhub:sales_money:{kind}", content)


def _allocations(rows) -> dict:
	return _money_allocations(rows, "sales_invoice", "销售单")


# ---------------------------------------------------------------- 收款

def _payment_action(request: dict, ref: str, allocations: dict) -> dict:
	from erpnext.accounts.party import get_party_account

	company = _company()
	customer = str(request.get("customer") or "").strip()
	amount = flt(request.get("amount"))
	if not customer or amount <= 0:
		frappe.throw("收款要写客户和大于 0 的金额")
	if cents(sum(allocations.values())) > cents(amount):
		frappe.throw(f"冲销合计 {sum(allocations.values()):,.2f} 超过收款 {amount:,.2f}")
	mode = str(request.get("mode_of_payment") or "").strip() or None
	posting = str(request.get("posting_date") or frappe.utils.today())[:10]
	content = {"customer": customer, "amount": amount, "posting_date": posting, "mode": mode,
		"reference_no": request.get("reference_no"), "allocations": allocations}
	key = _source_key(request, "payment", content)
	basis = str(request.get("basis") or "").strip()
	doc = {"payment_type": "Receive", "company": company, "party_type": "Customer", "party": customer,
		"posting_date": posting, "set_posting_time": 1, "paid_from": get_party_account("Customer", customer, company),
		**_bank_side(company, mode, receive=True, entity=str(request.get("entity") or "").strip()), "paid_amount": amount, "received_amount": amount,
		"reference_no": str(request.get("reference_no") or "").strip() or key.rsplit(":", 1)[0], "reference_date": posting,
		"mode_of_payment": mode, "payer_entity": str(request.get("entity") or "").strip(),
		"bizhub_source_key": key, "bizhub_source_message": source_message(request.get("source_message")),
		"references": [{"reference_doctype": "Sales Invoice", "reference_name": name, "allocated_amount": value}
			for name, value in sorted(allocations.items())]}
	if basis:
		doc.update(custom_remarks=1, remarks=basis)
	return {"ref": ref, "op": "submit", "doctype": "Payment Entry", "doc": doc, "attachments": request.get("attachments")}


@frappe.whitelist(methods=["POST"])
def receive_payment(payload=None) -> dict:
	"""收款（补收款、读单收款）：一张收款单，冲几张销售单一次交；没冲满的留作预收。
	``{customer, posting_date, amount, mode_of_payment?, reference_no?, entity?, allocations:[{sales_invoice, amount}],
	auto_allocate?, source_key?, source_message?（群消息号）, basis?, files?, attachments?, preview}``
	``auto_allocate``：调用方看不出挂哪张（读单）且没给挂接时，建好后按销售单记账日期从早到晚挂满（ERPNext 自带付款对账），
	备注写明；页面“先不挂、留作预收”不带它。"""
	request = _request(payload)
	allocations = _allocations(request.get("allocations"))
	# 页面手工收款保持现有授权；群消息收款的候选版本只由已核过所有者答复的读单负责方提交。
	group_receipt = bool(source_message(request.get("source_message")) or "receipt_version" in request
		or "receipt_window_days" in request or str(request.get("source_key") or "").startswith("bos:sales_payment:src:msg%3A"))
	if group_receipt and (WRITER_ROLE not in frappe.get_roles() or not request.get("source_key")
			or not source_message(request.get("source_message"))):
		frappe.throw("群消息收款须经读单负责方核对", frappe.PermissionError)
	customer = str(request.get("customer") or "").strip()
	if customer:
		frappe.db.get_value("Customer", customer, "name", for_update=True)
	same = _same_receipt(request)
	old = None
	if same:
		old = frappe.get_doc("Payment Entry", same, for_update=True, check_permission="read")
		same_source = bool(request.get("source_key")) and _identity_of(old.bizhub_source_key) == str(request["source_key"]).strip()
		if not _receipt_changed(old, request, same_source=same_source):
			return {"status": "already_done", "docs": {"payment": same}, "cancelled": [], "name": same,
				"allocated_amount": sum(_linked(old).values()), "summary": f"这笔收款已经记过（{same}）"}
		if not same_source:
			frappe.throw(f"已找到收款 {same}，本次凭证与原单内容不同，请核对后再办")
	if group_receipt:
		if check := _check_group_receipt(request, old):
			return check
	if old:
		# 同一来源身份、内容变了＝更正（值班台改来源、读单重读）：作废原收款，按新内容修订一张（接原单号），
		# 原来挂的销售单照挂回去；这次给了挂接的以这次为准（总管 11-18）。
		if not allocations:
			linked = {target: value for target, value in _linked(old).items() if cents(value) > 0}
			if any(kind != "Sales Invoice" for kind, _name in linked):
				frappe.throw("这笔收款还挂有销售单以外的单据，请核对原挂接后更正")
			allocations = {name: amount for (_kind, name), amount in linked.items()}
		action = _payment_action(request, "payment", allocations)
		action["doc"]["amended_from"] = same
		actions = [{"op": "cancel", "doctype": "Payment Entry", "name": same}, action]
		actions += _note("Payment Entry", "$payment", request.get("basis"), "更正收款")
		if not group_receipt and not allocations:
			actions += _by_date(request, "$payment")
		result = _run(request, actions, f"更正收款 {same}：{request.get('customer')} {flt(request.get('amount')):,.2f}", "payment")
		result["allocated_amount"] = sum(allocations.values()) + sum(flt(row[2]) for row in result.get("auto_allocated") or ())
		return result
	action = _payment_action(request, "payment", allocations)
	return _run(request, [action, *([] if allocations else _by_date(request, "$payment"))], f"给{request.get('customer')}记一笔收款 {flt(request.get('amount')):,.2f}，"
		f"冲 {len(allocations)} 张销售单共 {sum(allocations.values()):,.2f}", "payment")


def _real_receipt_reference(value):
	reference = str(value or "").strip()
	# 迁移账在缺银行凭证号时按原付款或银行记录取内部引用。
	return "" if reference.startswith(("bizhub:", "bos:", "opening:", "bank_transactions:")) else reference


def _check_group_receipt(request, old):
	"""客户行已锁定。现场候选在同一事务内重读，原答复只对核过的这一组有效。"""
	days = request.get("receipt_window_days")
	if type(days) is not int or days < 0 or not request.get("posting_date"):
		frappe.throw("群消息收款缺少核对日期或查重窗口，请重新读取")
	date = frappe.utils.getdate(request["posting_date"])
	real = _real_receipt_reference(request.get("reference_no"))
	rows = {}
	if not old:
		filters = {"docstatus": 1, "payment_type": "Receive", "party_type": "Customer", "company": _company(),
			"party": request["customer"], "paid_amount": flt(request["amount"])}
		selectors = [{"posting_date": ["between", [frappe.utils.add_days(date, -days), frappe.utils.add_days(date, days)]]}]
		related = {source_message(value) for value in request.get("receipt_source_messages") or ()}
		related -= {"", source_message(request.get("source_message"))}
		if related:
			selectors.append({"bizhub_source_message": ["in", sorted(related)]})
		for selection in selectors:
			for row in frappe.db.get_values("Payment Entry", {**filters, **selection}, ["name", "reference_no", "modified"],
					as_dict=True, for_update=True, order_by="name"):
				other = _real_receipt_reference(row.reference_no)
				if not (real and other and real != other):
					rows[row.name] = str(row.modified)
	version = _digest({"source": request["source_key"], "customer": request["customer"], "amount": cents(request["amount"]),
		"date": str(date), "reference": real, "original": [old.name, str(old.modified)] if old else None, "candidates": rows})
	if request.get("receipt_version") != version:
		return {"status": "receipt_check", "receipt_version": version, "candidate_ids": sorted(rows)}
	return None


def _receipt_changed(old, request: dict, *, same_source: bool) -> bool:
	"""收款本身（客户、金额、日期、付款方式、真实流水号）跟这次的说法不一样。"""
	reference = _real_receipt_reference(request.get("reference_no"))
	old_reference = _real_receipt_reference(old.reference_no)
	return (str(old.party) != str(request.get("customer") or "").strip()
		or cents(old.paid_amount) != cents(request.get("amount"))
		or str(old.posting_date)[:10] != str(request.get("posting_date") or old.posting_date)[:10]
		or (bool(request.get("mode_of_payment")) and str(request["mode_of_payment"]) != str(old.mode_of_payment or ""))
		or bool(reference and reference != old_reference and (same_source or old_reference)))


def _same_receipt(request: dict) -> str | None:
	"""先认正式来源身份，再认同客户同额的流水号；历史上下文只作查重候选。"""
	filters = {"docstatus": 1, "company": _company(), "payment_type": "Receive", "party_type": "Customer"}
	identity = str(request.get("source_key") or "").strip()
	if identity:
		for row in frappe.db.get_values("Payment Entry", {**filters, "bizhub_source_key": ["like", f"{identity}:%"]},
				["name", "bizhub_source_key"], as_dict=True, for_update=True):
			if _identity_of(row.bizhub_source_key) == identity:
				return row.name
	real = _real_receipt_reference(request.get("reference_no"))
	filters["party"] = str(request.get("customer") or "").strip()
	if real:
		same = frappe.db.get_value("Payment Entry", {**filters, "reference_no": real,
			"paid_amount": flt(request.get("amount"))}, "name", for_update=True)
		if same:
			return same
	message = source_message(request.get("source_message"))
	if message:
		rows = frappe.db.get_values("Payment Entry", {**filters, "bizhub_source_message": message},
			["name", "reference_no", "paid_amount", "bizhub_source_key"], as_dict=True, for_update=True)
		matches = [row for row in rows
			if not (real and (other := _real_receipt_reference(row.reference_no)) and other != real)
			and not _distinct_slotted_source(identity, _identity_of(row.get("bizhub_source_key")))]
		if len(matches) > 1:
			same_amount = [row for row in matches if cents(row.paid_amount) == cents(request.get("amount"))]
			matches = same_amount or matches
		names = [row.name for row in matches]
		if len(names) > 1:
			frappe.throw("同一来源有多张有效收款单，请核对原收款：" + "、".join(sorted(names)))
		if names:
			return names[0]
	return None


@frappe.whitelist(methods=["POST"])
def set_payment_allocations(payload=None) -> dict:
	"""整份改挂、撤挂：这笔收款改后的整份挂接，没列的撤下留作预收，``[]`` 全撤。和现状算差，撤销挂接＋付款对账一次办完。
	``{payment_entry, allocations:[{sales_invoice, amount}], basis?, preview}``"""
	request = _request(payload)
	name = str(request.get("payment_entry") or "").strip()
	if not name or frappe.db.get_value("Payment Entry", name, "docstatus") != 1:
		frappe.throw("这笔收款不是有效的收款单 " + name)
	wanted = _allocations(request.get("allocations"))
	return _set_payment_allocations(request, name, wanted, "Sales Invoice", "收款")


# ---------------------------------------------------------------- 销售单

def _customer_of_lines(lines: list) -> str:
	for line in lines:
		for field, child, parent_type in (("dn_detail", "Delivery Note Item", "Delivery Note"),
				("so_detail", "Sales Order Item", "Sales Order")):
			value = line.get(field)
			if value and not str(value).startswith("$"):
				parent = frappe.db.get_value(child, value, "parent")
				if parent:
					return frappe.db.get_value(parent_type, parent, "customer")
	return ""


def _from_lines(request: dict, head: dict) -> tuple[str, dict]:
	"""从来源行开销售单的那一条动作（开票确认方式由销售单规矩核）：返回（客户, 动作）。"""
	lines = list(request["lines"])
	customer = _customer_of_lines(lines) or str(request.get("customer") or "")
	content = {"lines": lines, "posting_date": head["posting_date"]}
	return customer, {"ref": "invoice", "op": "invoice_from", "lines": lines,
		"doc": dict(head, bizhub_source_key=_source_key(request, "invoice", content)),
		"attachments": request.get("attachments")}


@frappe.whitelist(methods=["POST"])
def create_sales_invoice(payload=None) -> dict:
	"""开销售单。两种：
	- 从来源行开（已确认的发货或销售订单行）：``{lines:[{dn_detail|so_detail, qty, rate?}], posting_date?, entity?, estimated?,
	  before?:[ledger_apply 动作…], cash_payment?:{mode_of_payment, reference_no?}, source_key, basis, preview}``
	  发货单行走自带“从发货单生成”、订单行走“从订单生成”，货品、单位就是来源行上的库存货品；``before`` 里放同一请求要先建的
	  发货单（T2），来源行写 ``"$dn1.items.0"``：发货单、销售单、现结收款一起成、一起不成。
	- 不出货收费项：``{customer, posting_date, items:[{item_code, qty, rate}], entity?, source_key?, basis?, preview}``
	  只收不进库存、能卖的货品；库存货品拦“这是实物出货，请从发货单开”。"""
	request = _request(payload)
	basis = str(request.get("basis") or "").strip()
	posting = str(request.get("posting_date") or frappe.utils.today())[:10]
	head = {"posting_date": posting, "set_posting_time": 1, "payer_entity": str(request.get("entity") or "").strip(),
		"bizhub_estimated": 1 if request.get("estimated") else 0, **({"remarks": basis} if basis else {})}
	before = list(request.get("before") or [])
	if request.get("lines"):
		customer, action = _from_lines(request, head)
	else:
		customer = str(request.get("customer") or "").strip()
		items = list(request.get("items") or [])
		if not customer or not items:
			frappe.throw("补销售单要写客户和收什么钱")
		rows = []
		for item in items:
			code = str(item.get("item_code") or "").strip()
			flags = frappe.db.get_value("Item", code, ["is_stock_item", "is_sales_item", "disabled"], as_dict=True)
			if not flags:
				frappe.throw(f"货品“{code}”在 ERPNext 里没有")
			if flags.is_stock_item:
				frappe.throw(f"“{code}”是库存货品，这是实物出货，请从发货单开（库存跟着扣）")
			if not flags.is_sales_item or flags.disabled:
				frappe.throw(f"“{code}”不是能卖的收费项")
			qty, rate = flt(item.get("qty") or 1), flt(item.get("rate"))
			if qty <= 0 or rate <= 0:
				frappe.throw("数量、单价都要大于 0")
			rows.append({"item_code": code, "qty": qty, "rate": rate, "price_list_rate": rate})
		content = {"customer": customer, "posting_date": posting, "items": rows}
		action = {"ref": "invoice", "op": "submit", "doctype": "Sales Invoice", "attachments": request.get("attachments"),
			"doc": dict(head, customer=customer, company=_company(), update_stock=0, ignore_pricing_rule=1, items=rows,
				bizhub_source_key=_source_key(request, "service", content))}
	actions = before + [action]
	if request.get("cash_payment"):
		cash = dict(request["cash_payment"])
		if not customer:
			frappe.throw("现结要认得出客户")
		actions.append(_cash_action(cash, customer, posting, basis, action))
	return _run(request, actions, "开一张销售单" + ("，现结同时记收款" if request.get("cash_payment") else ""), "invoice")


def _cash_action(cash: dict, customer: str, posting: str, basis: str, invoice_action: dict) -> dict:
	"""现结：同一请求再建一张收款，金额等于这张销售单，挂上它（金额在请求里给，和销售单合计不符 ERPNext 原生拦超额）。"""
	amount = flt(cash.get("amount"))
	if amount <= 0:
		frappe.throw("现结要写收了多少")
	identity = invoice_action["doc"]["bizhub_source_key"].rsplit(":", 1)[0]
	action = _payment_action({"customer": customer, "posting_date": posting, "amount": amount, "basis": basis,
		"mode_of_payment": cash.get("mode_of_payment"), "reference_no": cash.get("reference_no"),
		"source_key": f"{identity}:cash"}, "cash", {})
	action["doc"]["references"] = [{"reference_doctype": "Sales Invoice", "reference_name": "$invoice",
		"allocated_amount": amount}]
	return action


@frappe.whitelist(methods=["POST"])
def amend_sales_invoice(payload=None) -> dict:
	"""改价、改单（作废＋修订）：逐行改数量（按合格数量记）、单价，估价／正式价；不收接受率（总管 11-18）。
	原单挂着的收款、增值税发票分配同一请求里改指新单。挂着的发货单行单价和销售单（改后）不一样的，结果里两边的价都列出来
	（``delivery_rates``）；带 ``align_delivery_rates`` 才把发货单一起作废＋修订成销售单的价，不带不动发货单。
	新单沿用原单的来源身份（后端按身份认单），换内容摘要。开不开票（``no_vat_invoice``）提交后可改：在原单和它挂的
	发货单行上直接改，不作废；只改它时不修订。
	``{sales_invoice, items:[{sales_invoice_item, qty?, rate?}], estimated?, posting_date?, no_vat_invoice?,
	align_delivery_rates?, basis?, preview}``"""
	request = _request(payload)
	name = str(request.get("sales_invoice") or "").strip()
	old = frappe.db.get_value("Sales Invoice", name, ["docstatus", "bizhub_source_key"], as_dict=True)
	if not old or old.docstatus not in (1, 2):
		frappe.throw("这张销售单不是有效单 " + name)
	items = [dict(row) for row in request.get("items") or []]
	for row in items:
		if row.get("qty") is not None and flt(row["qty"]) <= 0 or row.get("rate") is not None and flt(row["rate"]) < 0:
			frappe.throw("数量要大于 0，单价不能为负")
	doc = {}
	if request.get("estimated") is not None:
		doc["bizhub_estimated"] = 1 if request["estimated"] else 0
	if request.get("posting_date"):
		doc.update(posting_date=str(request["posting_date"])[:10], set_posting_time=1)
	identity = str(old.bizhub_source_key or "").split("~", 1)[0].rsplit(":", 1)[0] or f"bizhub:sales_money:amend:{name}"
	content = {"from": name, "items": items, "doc": doc, **({"align": True} if request.get("align_delivery_rates") else {})}
	doc["bizhub_source_key"] = f"{identity}:{_digest(content)[:12]}"
	if old.docstatus == 2:
		# 原单已作废：这次修订已经办过（同一来源键已有有效单）就认作已办；没有就是原单早被别处作废了，不能再修订
		done = frappe.db.get_value("Sales Invoice", {"bizhub_source_key": doc["bizhub_source_key"], "docstatus": 1}, "name")
		if not done:
			frappe.throw("这张销售单已经作废了，不能再改 " + name)
		return {"status": "already_done", "docs": {"invoice": done}, "cancelled": [], "summary": f"销售单 {name} 已经改过了",
			"name": done}
	vat_mode = [] if request.get("no_vat_invoice") is None else [{"op": "vat_mode", "doctype": "Sales Invoice", "name": name,
		"no_vat_invoice": bool(request["no_vat_invoice"]), "basis": request.get("basis")}]
	mode_text = "改成" + ("不开票" if request.get("no_vat_invoice") else "要开票") if vat_mode else ""
	align = bool(request.get("align_delivery_rates"))
	invoice = frappe.get_doc("Sales Invoice", name)
	delivery_rates = invoice_delivery_rates(invoice,
		{row["sales_invoice_item"]: row for row in items if row.get("sales_invoice_item")})
	listed = {"delivery_rates": delivery_rates} if delivery_rates else {}
	if vat_mode:
		# 开不开票连着改的发货单（预览里列给改的人看）
		listed["delivery_notes"] = sorted({row.delivery_note for row in invoice.items if row.get("delivery_note")})
	if vat_mode and not items and len(doc) == 1 and not (align and delivery_rates):
		# 只改开不开票：原单和它挂的发货单行上改，不作废、不修订
		actions = vat_mode + _note("Sales Invoice", name, request.get("basis"), "改开不开票")
		return {**_run(request, actions, f"销售单 {name} {mode_text}"), "name": name, **listed}
	actions = vat_mode + [{"ref": "invoice", "op": "amend", "doctype": "Sales Invoice", "name": name, "items": items, "doc": doc,
		**({"align_delivery_rates": True} if align else {})}]
	actions += _note("Sales Invoice", "$invoice", request.get("basis"), "改单")
	return {**_run(request, actions, f"销售单 {name} 作废＋修订：改 {len(items)} 行" + (f"，{mode_text}" if mode_text else "")
		+ ("，发货单单价跟着改" if align and delivery_rates else ""), "invoice"), **listed}


@frappe.whitelist(methods=["POST"])
def cancel(payload=None) -> dict:
	"""作废收款单或销售单（少用，多半在后台办）。销售单作废时挂着的收款 ERPNext 自己摘下留作预收。
	``{doctype: "Payment Entry"|"Sales Invoice", name, basis?, preview}``"""
	request = _request(payload)
	doctype, name = request.get("doctype"), str(request.get("name") or "").strip()
	if doctype not in ("Payment Entry", "Sales Invoice"):
		frappe.throw("只能作废收款单或销售单")
	actions = _note(doctype, name, request.get("basis"), "作废") + [{"op": "cancel", "doctype": doctype, "name": name}]
	return _run(request, actions, f"作废 {name}")


# ---------------------------------------------------------------- 增值税发票分配

@frappe.whitelist(methods=["POST"])
def set_vat_allocations(payload=None) -> dict:
	"""一张增值税发票的整份分配（分到哪几张销售单、各多少），直接改分配行（提交后可改，不再作废重提整张票）；
	不超票面、同客户同公司由单据自己核（``VAT Invoice.before_update_after_submit``）。“起算日前已分”是定值，不动。
	``{vat_invoice, allocations:[{sales_invoice, amount}], basis?, preview}``"""
	request = _request(payload)
	return _set_vat_allocations(request, "销项")


@frappe.whitelist(methods=["POST"])
def set_vat_face_lines(payload=None) -> dict:
	"""一张销项增值税发票的整份票面货品行（提交后可改，同分配行，不作废重开）。
	``{vat_invoice, face_lines:[{name, quantity, unit, amount, tax_amount, item_code?}], basis?, preview}``"""
	return _set_vat_face_lines(_request(payload), "销项")


# ---------------------------------------------------------------- 规矩（doc_events）


@frappe.whitelist(methods=["POST"])
def put_vat_invoice(payload=None) -> dict:
	"""按票号归档销项税票票面、明细和原件。"""
	return _put_vat_invoice(_request(payload), "销项", "bizhub:sales_money")
