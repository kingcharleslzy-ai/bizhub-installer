"""ERPNext 收付款和增值税发票直写共用的动作。"""

import hashlib
from html import escape
import json

import frappe
from frappe.utils import flt

from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import DIRECTIONS, cents, check_void_vat_allocations
from bizhub_erp.ledger_apply import PAGE_WRITER_ROLE, VAT_FACE_FIELDS, WRITER_ROLE, _linked, execute, vat_face_rows


def _request(payload) -> dict:
	if not ({WRITER_ROLE, PAGE_WRITER_ROLE} & set(frappe.get_roles())):
		frappe.throw("这个账号不能写账", frappe.PermissionError)
	return json.loads(payload or "{}") if isinstance(payload, str) else dict(payload or {})


def _digest(content) -> str:
	return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _source_key(request: dict, kind: str, content: dict) -> str:
	"""来源键：后端给了身份就用它；页面没给，按“经办人＋内容”算身份。后面接内容摘要。"""
	identity = str(request.get("source_key") or "").strip()
	if not identity:
		identity = f"{kind}:page:{_digest({'user': frappe.session.user, **content})[:24]}"
	return f"{identity}:{_digest(content)[:12]}"


def _company() -> str:
	return frappe.defaults.get_global_default("company") or frappe.get_all("Company", pluck="name", limit=1)[0]


def _run(request: dict, actions: list, summary: str, docs_key: str | None = None) -> dict:
	result = execute({"preview": bool(request.get("preview")), "actions": actions, "files": request.get("files") or {}})
	docs = result.get("created") or {}
	return {"status": result["status"], "docs": docs, "cancelled": result.get("cancelled") or [], "summary": summary,
		**({"auto_allocated": result["auto_allocated"]} if result.get("auto_allocated") else {}),
		**({"name": docs.get(docs_key)} if docs_key else {})}


# 所有者 11-19：钱以每家总数为准。收付款挂哪张单、税票分到哪张单，调用方看不出（请求里带 ``auto_allocate``、没给挂接）时，
# 按单据记账日期从早到晚挂满，备注写这句；挂不下的才提醒（fixtures/notification.json 那两条）。
AUTO_NOTE = "看不出对应哪笔，按先后自动挂"


def _by_date(request: dict, payment_ref: str) -> list:
	"""收付款按先后自动挂：排在建收付款单后面，执行器用 ERPNext 自带付款对账的“分配”挂（ledger_apply._allocate_by_date）。"""
	return [{"op": "allocate_by_date", "doctype": "Payment Entry", "name": payment_ref, "note": AUTO_NOTE}] \
		if request.get("auto_allocate") else []


def held(party_type: str, party: str) -> bool:
	"""供应方勾了“这家付款先挂着，不按先后挂，也不提醒”（``bizhub_no_unallocated_reminder``，由所有者勾选，付款暂挂后按发票匹配）：按先后挂、提醒都跳过它。读单、决定包、提醒同一个开关。"""
	return party_type == "Supplier" and bool(party) and bool(frappe.db.get_value("Supplier", party, "bizhub_no_unallocated_reminder"))


def _vat_rows_by_date(doc: dict, direction: str, amount: float, *, reserved=None, lock=False) -> list:
	"""同一账本、同一往来方，按未开票余额分配；我方开票主体不限制候选。"""
	_party_type, reference_doctype, party_field = DIRECTIONS[direction]
	filters = {"company": doc["company"], party_field: doc["party"], "docstatus": 1,
		"is_return": 0, "is_opening": ["!=", "Yes"]}
	if frappe.get_meta(reference_doctype).has_field("bizhub_no_vat_invoice"):
		filters["bizhub_no_vat_invoice"] = 0
	targets = frappe.db.get_values(reference_doctype, filters, ["name", "grand_total"], as_dict=True,
		order_by="posting_date asc, name asc", for_update=lock)
	if not targets:
		return []
	used = {}
	for row in frappe.db.get_values("VAT Invoice Allocation", {"reference_doctype": reference_doctype,
			"reference_name": ["in", [row.name for row in targets]], "docstatus": 1},
			["reference_name", "allocated_amount"], as_dict=True, for_update=lock):
		used[row.reference_name] = used.get(row.reference_name, 0) + cents(row.allocated_amount)
	for name, reserved_amount in (reserved or {}).items():
		used[name] = used.get(name, 0) + cents(reserved_amount)
	left, rows = cents(amount), []
	exact = [row for row in targets if cents(row.grand_total) - used.get(row.name, 0) == left]
	if len(exact) == 1:
		return [{"reference_doctype": reference_doctype, "reference_name": exact[0].name, "allocated_amount": left / 100}]
	if direction == "进项" and left < 10000:
		return []
	for row in targets:
		room = cents(row.grand_total) - used.get(row.name, 0)
		if left <= 0:
			break
		if room > 0:
			take = min(room, left)
			rows.append({"reference_doctype": reference_doctype, "reference_name": row.name, "allocated_amount": take / 100})
			left -= take
	return rows


def _note(doctype: str, name: str, basis: str, what: str) -> list:
	"""改单、改挂、改分配、作废的理由记时间线（同样文字已记过就不再记）。"""
	text = f"{what}：{str(basis or '').strip()}" if str(basis or "").strip() else ""
	return [{"op": "comment", "doctype": doctype, "name": name, "note": text}] if text else []


def _bank_account(company: str, mode: str | None, *, receive: bool = False, entity: str | None = None) -> str:
	"""承兑收款须核定企业的应收票据科目，付款方式上已配的默认科目须与它一致。"""
	default_account = frappe.db.get_value("Mode of Payment Account",
		{"parent": mode, "company": company}, "default_account") if mode else None
	if receive and mode == "承兑":
		spec = (frappe.conf.get("bizhub_profile_pack") or {}).get("acceptanceReceivableAccount") or {}
		if isinstance(spec, dict) and spec.get("account_number") and spec.get("account_name"):
			accounts = frappe.get_all("Account", filters={"company": company, "account_number": spec["account_number"],
				"account_name": spec["account_name"], "root_type": "Asset", "disabled": 0, "is_group": 0},
				fields=["name", "account_type"], limit=2)
			if len(accounts) == 1 and accounts[0].account_type not in {"Bank", "Cash", "Receivable"}:
				if default_account and default_account != accounts[0].name:
					frappe.throw("承兑付款方式的默认科目与本公司登记的应收票据科目不同，请核对后再收款")
				return accounts[0].name
		frappe.throw("承兑收款找不到本公司的应收票据明细科目，请核对付款方式默认科目和企业结算参数")
	if not (default_account and frappe.get_cached_value("Account", default_account, "account_type") == "Cash"):
		# 转账按付款主体专属银行户记账：多付款主体共用账套核算时，若主体通过会计维度过滤绑定了唯一银行户则入该户
		# （避免误落默认基本户，#3924）；现金收付款照付款方式默认科目记。
		if bank := _entity_bank_account(company, entity):
			return frappe.db.get_value("Bank Account", bank, "account")
	return default_account or frappe.get_cached_value("Company", company, "default_bank_account")


def _entity_bank_account(company: str, entity: str | None) -> str | None:
	"""付款主体自己的本公司银行户（Bank Account 单号），读 ERPNext 自带的会计维度过滤：哪个本公司在用银行户的科目
	“只允许”这个付款主体，就是它的户。不唯一或没配就是没有，照旧按付款方式。主体和户的对应只记在这份配置里，
	同一份配置还替 ERPNext 拦住别的主体记进这个户（防线）。"""
	from erpnext.accounts.doctype.accounting_dimension_filter.accounting_dimension_filter import get_dimension_filter_map

	if not entity:
		return None
	fieldname = frappe.db.get_value("Accounting Dimension", {"document_type": "Payer Entity"}, "fieldname")
	accounts = [account for (dimension, account), rule in get_dimension_filter_map().items()
		if dimension == fieldname and rule["allow_or_restrict"] == "Allow" and entity in rule["allowed_dimensions"]]
	banks = frappe.get_all("Bank Account", filters={"company": company, "is_company_account": 1, "disabled": 0,
		"account": ["in", accounts]}, pluck="name", limit=2) if accounts else []
	return banks[0] if len(banks) == 1 else None


def _bank_side(company: str, mode: str | None, *, receive: bool = False, entity: str | None = None) -> dict:
	"""收付款单银行侧的栏：收款 ``paid_to``、付款 ``paid_from`` 记哪个科目；用的是主体银行户时一并填原生“公司银行账户”栏
	（``bank_account``，ERPNext 据此带出开户行和账号）。收付款写口和一次办完写口都从这里取，账户只在这一处定。"""
	account = _bank_account(company, mode, receive=receive, entity=entity)
	side = {"paid_to" if receive else "paid_from": account}
	bank = _entity_bank_account(company, entity)
	if bank and frappe.db.get_value("Bank Account", bank, "account") == account:
		side["bank_account"] = bank
	return side


def source_message(value) -> str:
	"""来源消息：只存群消息号（``消息号`` 或 ``消息号:票号`` 都取冒号前那段）；没有就是空。"""
	text = str(value or "").strip().split(":", 1)[0]
	return text if text.isdigit() else ""


def _distinct_slotted_source(identity: str, other_identity: str) -> bool:
	"""同一条消息拆出多笔无流水号收付款时，按显式槽位区分不同笔，不经消息号回查互相撞单（#4126）。"""
	if not identity or not other_identity or identity == other_identity:
		return False
	return any(
		marker in value
		for value in (identity, other_identity)
		for marker in (":slot:", "%3Aslot%3A", ":item:", "%3Aitem%3A", ":obs:", "%3Aobs%3A")
	)


def _identity_of(key: str) -> str:
	"""来源键去掉内容摘要（和 ``~n``）＝ 单子的身份（和后端 ``identity_of`` 同一认法）。"""
	return str(key or "").split("~", 1)[0].rsplit(":", 1)[0]


def _allocations(rows, field: str, label: str, *, number=flt) -> dict:
	out = {}
	for row in rows or []:
		name, amount = str(row.get(field) or "").strip(), number(row.get("amount"))
		if not name or amount <= 0:
			frappe.throw(f"挂接每行要写{label}号和大于 0 的金额（不挂的那张就别列）")
		if name in out:
			frappe.throw(f"同一张{label}列了两次：{name}")
		out[name] = amount
	return out


def _set_payment_allocations(request, name, wanted, reference_doctype, label):
	current = {invoice: amount for (doctype, invoice), amount in _linked(frappe.get_doc("Payment Entry", name)).items()
		if doctype == reference_doctype and cents(amount) > 0}
	drop = [invoice for invoice, amount in current.items() if cents(wanted.get(invoice, 0)) != cents(amount)]
	add = {invoice: amount for invoice, amount in wanted.items() if cents(current.get(invoice, 0)) != cents(amount)}
	actions = []
	if drop:
		actions.append({"op": "unreconcile", "doctype": "Payment Entry", "name": name,
			"references": [{"reference_doctype": reference_doctype, "reference_name": invoice} for invoice in drop]})
	if add:
		actions.append({"op": "reconcile", "doctype": "Payment Entry", "name": name,
			"allocations": [{"reference_doctype": reference_doctype, "reference_name": invoice, "allocated_amount": amount}
				for invoice, amount in sorted(add.items())]})
	if not actions:
		return {"status": "already_done", "docs": {"payment": name}, "cancelled": [], "summary": "挂接已经是这样，没有要改的"}
	actions += _note("Payment Entry", name, request.get("basis"), "改挂接")
	parts = [f"撤下 {invoice}" for invoice in drop] + [f"挂 {invoice} {amount:,.2f}" for invoice, amount in sorted(add.items())]
	return _run(request, actions, f"{label} {name}：" + "；".join(parts))


def _vat_target(direction):
	return ("sales_invoice", "销售单") if direction == "销项" else ("purchase_invoice", "应付单")


def _vat_amounts(rows, direction):
	return _allocations([{**row, "amount": abs(flt(row.get("amount")))} for row in rows or []], *_vat_target(direction))


def _set_vat_allocations(request, direction):
	name = str(request.get("vat_invoice") or "").strip()
	vat = frappe.db.get_value("VAT Invoice", name, ["docstatus", "grand_total", "direction"], as_dict=True)
	if not vat or vat.docstatus != 1 or vat.direction != direction:
		frappe.throw("这张增值税发票不是有效单 " + name)
	if direction == "进项":
		vat = frappe.get_doc("VAT Invoice", name, check_permission="read", for_update=True)
	sign = 1 if flt(vat.grand_total) > 0 else -1
	wanted = _vat_amounts(request.get("allocations"), direction)
	rows = [{"reference_doctype": DIRECTIONS[direction][1], "reference_name": invoice, "allocated_amount": sign * amount}
		for invoice, amount in sorted(wanted.items())]
	if direction == "进项":
		check_void_vat_allocations(vat.invoice_status, rows, vat.allocations)
	actions = [{"op": "vat_allocations", "doctype": "VAT Invoice", "name": name, "allocations": rows}]
	actions += _note("VAT Invoice", name, request.get("basis"), "改分配")
	return _run(request, actions, f"增值税发票 {name} 分到 {len(rows)} 张{_vat_target(direction)[1]}，共 {sum(wanted.values()):,.2f}")


VAT_FIELDS = ("invoice_no", "payer_entity", "posting_date", "party", "party_name", "party_tax_id", "invoice_type",
	"invoice_status", "net_total", "tax_amount", "grand_total")
# 票面上提交后可改的两栏（VAT Invoice 里 allow_on_submit）：只改它们时原地改，不作废修订
LABEL_FIELDS = ("invoice_type", "invoice_status")
# 同一张票（开票主体＋方向＋票号）的要紧事实：开票日、往来方、三个金额。已记的票和后到的说法在这几项上对不上时，
# 谁先到认谁：不作废重开，留原票，在原票上开一条待办问所有者；所有者要按后到的改，走更正入口（请求带 correction）。
# 老系统同一条规矩（11-18 搬 ERPNext 时丢了，总管 11-30 定改回）。
VAT_KEY_FACTS = {"posting_date": "开票日", "party": "往来方", "net_total": "金额", "tax_amount": "税额",
	"grand_total": "价税合计"}


GRAM_UNITS = {"", "g", "克", "gram", "grams"}
KILO_UNITS = {"kg", "千克", "公斤"}


def _vat_face_lines(request, party, sign):
	"""票面货品行：调用方给读单读出的票面 ``face_lines:[{name, quantity, unit, amount, tax_amount, item_code?}]``。
	票面原文（品名、未税、税额）每行都存；货品和克重是另一层对照，两样都认得出才填。
	货品：调用方给了货品编码就用；专门对账的客户按企业参数里的品种对照（和整库搬迁同一份
	``salesMonthlyReconciliation.products``）；别的客户按品名找唯一一个货品。克重：票面单位是克或千克才算得出。
	认不出的那行只留原文、不挂货品（不猜），返回原因写进时间线。没给票面返回 (None, "")：改票时照原票带。
	为什么原文和对照分开（C229a，#3760）：原先一行认不出整张票存成零行，认得出的行和全部票面原文一起丢了；
	对账报表只按挂了货品的行算克重，没挂货品的行不进克重，和原来对那一行的效果一样。"""
	printed = request.get("face_lines")
	if not printed:
		return None, ""
	profile = (frappe.conf.get("bizhub_profile_pack") or {}).get("salesMonthlyReconciliation") or {}
	products = (profile.get("products") or {}) if party and party == profile.get("customer") else {}
	archive = bool(request.get("archive_import"))
	rows, missing = [], []
	for index, line in enumerate(printed, 1):
		name = str(line.get("name") or line.get("printed_item_name") or "").strip()
		code = str(line.get("item_code") or "").strip()
		if not code and products:
			matches = [label for label in products if label.upper() in name.upper()]
			code = products[matches[0]][0] if len(matches) == 1 and products[matches[0]] else ""
		elif not code:
			found = frappe.get_all("Item", filters={"item_name": name, "disabled": 0}, pluck="name", limit=2)
			code = found[0] if len(found) == 1 else ""
		unit = str(line.get("unit") or "").strip().casefold()
		quantity = line.get("quantity")
		weight = (flt(quantity) * (1000 if unit in KILO_UNITS else 1)
			if quantity not in (None, "") and unit in GRAM_UNITS | KILO_UNITS else None)
		net, tax = flt(line.get("amount")), flt(line.get("tax_amount"))
		row = {"printed_item_name": name, "line_net_amount": net if archive else sign * abs(net),
			"line_tax_amount": tax if archive else sign * abs(tax)}
		if code and weight is not None:
			row.update(item_code=code, weight_g=weight if archive else sign * abs(weight))
		else:
			missing.append(f"第 {index} 行“{name}”认不出{'货品' if not code else '克重'}")
		rows.append(row)
	if archive and sign < 0:
		for field in ("weight_g", "line_net_amount", "line_tax_amount"):
			if sum(row.get(field, 0) for row in rows) > 0:
				for row in rows:
					if field in row:
						row[field] = -row[field]
	return rows, (f"票面{'；'.join(missing)}，这几行只记了票面原文、没挂货品" if missing else "")


def _carry_face_mapping(rows, old_rows):
	"""改票时这次认不出的行，原票同一行（品名、未税、税额都一样）已挂了货品和克重的照带过来：对照是票面原文之外的另一层，
	不因这次没认出就丢掉原来认好的。返回还没挂上货品的行数。"""
	recorded = {}
	for old in old_rows or []:
		if old.get("item_code"):
			key = (str(old.get("printed_item_name") or ""), cents(old.get("line_net_amount")), cents(old.get("line_tax_amount")))
			recorded.setdefault(key, []).append(old)
	left = 0
	for row in rows:
		if row.get("item_code"):
			continue
		key = (row["printed_item_name"], cents(row["line_net_amount"]), cents(row["line_tax_amount"]))
		if recorded.get(key):
			old = recorded[key].pop(0)
			row.update({field: old.get(field) for field in ("item_code", "weight_g", "receipt_no", "rt_line")
				if old.get(field) not in (None, "")})
		else:
			left += 1
	return left


def _set_vat_face_lines(request, direction):
	"""一张增值税发票的整份票面货品行，直接改行（提交后可改，同分配行，不作废重开）。
	``{vat_invoice, face_lines:[{name, quantity, unit, amount, tax_amount, item_code?}], basis?, preview}``"""
	name = str(request.get("vat_invoice") or "").strip()
	vat = frappe.db.get_value("VAT Invoice", name, ["docstatus", "grand_total", "direction", "party"], as_dict=True)
	if not vat or vat.docstatus != 1 or vat.direction != direction:
		frappe.throw("这张增值税发票不是有效单 " + name)
	if direction == "进项":
		frappe.get_doc("VAT Invoice", name).check_permission("read")
	rows, note = _vat_face_lines(request, vat.party, 1 if flt(vat.grand_total) > 0 else -1)
	if not rows:
		frappe.throw("要给这张票的票面行")
	if note and not _carry_face_mapping(rows, frappe.get_all("VAT Invoice Face Line",
			filters={"parenttype": "VAT Invoice", "parent": name}, fields=list(VAT_FACE_FIELDS), order_by="idx asc")):
		note = ""
	actions = [{"op": "vat_face_lines", "doctype": "VAT Invoice", "name": name, "face_lines": rows}]
	actions += _note("VAT Invoice", name, request.get("basis"), "补票面行")
	if note:
		actions.append({"op": "comment", "doctype": "VAT Invoice", "name": name, "note": note})
	total = sum(row["line_net_amount"] + row["line_tax_amount"] for row in rows)
	return _run(request, actions, f"增值税发票 {name} 票面行 {len(rows)} 行，价税合计 {total:,.2f}")


def _archive_party(doc):
	kind = DIRECTIONS[doc["direction"]][0]
	tax_id, name = doc.get("party_tax_id"), doc.get("party_name")
	if tax_id:
		by_tax = frappe.get_all(kind, filters={"tax_id": tax_id, "disabled": 0}, pluck="name", limit=2)
		if by_tax:
			return by_tax[0] if len(by_tax) == 1 else ""
	if not name:
		return ""
	aliases = frappe.get_all("BizHub Alias", filters={"parenttype": kind, "parentfield": "bizhub_aliases",
		"alias": name}, pluck="parent")
	matches = frappe.get_all(kind, filters={"disabled": 0}, or_filters={f"{kind.lower()}_name": name,
		"name": ["in", [name, *aliases]]}, fields=["name", "tax_id"])
	if len(matches) == 1 and (not tax_id or not matches[0].tax_id or tax_id == matches[0].tax_id):
		return matches[0].name
	return ""


def _supplement_archived_vat(request, direction, old, doc):
	# An external archive is a second source for this existing invoice. It may fill blank labels
	# and supply its PDF. It never amends the invoice or recalculates existing allocations.
	facts = [key for key in ("posting_date", "net_total", "tax_amount", "grand_total")
		if (str(old.get(key)) != str(doc.get(key)) if key == "posting_date" else cents(old.get(key)) != cents(doc.get(key)))]
	if old.party and doc.get("party") and old.party != doc["party"]:
		facts.append("party")
	if old.party_tax_id and doc.get("party_tax_id") and old.party_tax_id != doc["party_tax_id"]:
		facts.append("party_tax_id")
	elif str(old.party_name or "").strip() != str(doc.get("party_name") or "").strip() and not (
		old.party and old.party == doc.get("party") or old.party_tax_id and old.party_tax_id == doc.get("party_tax_id")
	):
		facts.append("party_name")
	if facts:
		return _keep_recorded_vat(request, direction, old, doc, facts)
	actions = []
	labels = {key: doc[key] for key in LABEL_FIELDS if not old.get(key) and doc.get(key)}
	if labels:
		actions.append({"op": "set", "doctype": "VAT Invoice", "name": old.name, "values": labels})
	if request.get("attachments") and not frappe.db.exists("File", {"attached_to_doctype": "VAT Invoice",
		"attached_to_name": old.name, "is_private": 1, "file_name": ["like", f"%{old.invoice_no}%.pdf"],
		"_user_tags": "发票回单"}):
		actions.append({"op": "attach", "doctype": "VAT Invoice", "name": old.name, "attachments": request["attachments"]})
	if actions:
		return _run(request, actions, f"补齐增值税发票 {old.invoice_no} 的原件或标签") | {"name": old.name}
	return {"status": "already_done", "name": old.name}


def _allocation_receipt(name=None, doc=None) -> dict:
	"""回执里这张票分了多少、还剩多少：读提交后票上 ERPNext 校验算好的已分配、未分配（``allocated_total``、
	``unallocated_amount``）；只预览时库已整体回滚，按要提交的分配行和起算日前已分，用单据校验同一算法算。
	为什么（C229b，#3760）：回执原先按请求里有没有给分配行说“已分／未分”，自动分配或沿用原票分配时票已分完仍报“未分配”。"""
	if doc is None:
		doc = frappe.db.get_value("VAT Invoice", name, ["allocated_total", "unallocated_amount"], as_dict=True) or {}
		return {"allocated_total": flt(doc.get("allocated_total"), 2), "unallocated_amount": flt(doc.get("unallocated_amount"), 2)}
	total = sum(flt(row.get("allocated_amount")) for row in doc.get("allocations") or []) + flt(doc.get("allocated_before_cutover"))
	return {"allocated_total": flt(total, 2), "unallocated_amount": flt(flt(doc.get("grand_total")) - total, 2)}


def _put_vat_invoice(request, direction, kind, *, prepare_party=None):
	number = str(request.get("invoice_no") or "").strip()
	entity = str(request.get("payer_entity") or "").strip()
	if not number or not entity or not flt(request.get("grand_total")):
		frappe.throw("增值税发票要写票号、开票主体和价税合计")
	sign = 1 if flt(request.get("grand_total")) > 0 else -1
	# Both entities can share targets whose payer entity is blank. Serialize archive imports on one row.
	if request.get("archive_import") is True:
		frappe.db.get_value("Payer Entity", {}, "name", order_by="name asc", for_update=True)
	doc = {field: request.get(field) for field in VAT_FIELDS if request.get(field) not in (None, "")}
	doc.update(invoice_no=number, payer_entity=entity, direction=direction, company=_company(), party_type=DIRECTIONS[direction][0],
		posting_date=str(request.get("posting_date") or frappe.utils.today())[:10], is_return=1 if sign < 0 else 0)
	archive_import = request.get("archive_import") is True
	if archive_import:
		if not frappe.db.exists("Payer Entity", entity):
			frappe.throw("票夹的我方主体未登记")
	if archive_import or not doc.get("party"):
		doc["party"] = _archive_party(doc)
	if not doc.get("party_name") and doc.get("party"):
		# 票面往来方名称（必填）没给就照往来方主数据的名称带上
		party_type = DIRECTIONS[direction][0]
		doc["party_name"] = frappe.db.get_value(party_type, doc["party"], f"{party_type.lower()}_name") or doc["party"]
	if archive_import and sign < 0 and request.get("archive_blue_invoice_no"):
		doc["return_against"] = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction,
			"docstatus": 1, "is_return": 0, "party_name": doc["party_name"], "invoice_no": request["archive_blue_invoice_no"]}, "name")
	if request.get("return_against"):
		original = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction, "docstatus": 1,
			"invoice_no": str(request["return_against"]).strip()}, "name")
		if not original:
			frappe.throw(f"红字票指的原票 {request['return_against']} 不是有效增值税发票")
		doc["return_against"] = original
	faces, face_note = _vat_face_lines(request, doc.get("party"), sign)
	actions = []
	rows = []
	current = frappe.db.get_value("VAT Invoice", {"payer_entity": entity, "direction": direction, "invoice_no": number,
		"docstatus": 1}, ["name", "allocated_before_cutover"], as_dict=True, for_update=archive_import)
	amends = str(request.get("amends") or "").strip()
	if amends and not archive_import:
		# 更正指明了原票（C211a，#3760）：票号读错改正时按新票号查不到原票。就修订这张原票——同一次里作废它、按新内容
		# 重开并带上原分配；不能另开一张，让错号票和它的分配仍有效。原票由更正入口按单号指定，不按消息或内容猜。
		original = frappe.db.get_value("VAT Invoice", {"name": amends, "direction": direction, "docstatus": 1},
			["name", "allocated_before_cutover"], as_dict=True, for_update=True)
		# 指明的原票后来又作废重开过（读单更正指的是当时写成的那张）：顺修订链找到现在有效的那张，只认修订关系。
		revision, hops = amends, 0
		while not original and hops < 20:
			revision = frappe.db.get_value("VAT Invoice", {"amended_from": revision, "direction": direction}, "name")
			if not revision:
				break
			original = frappe.db.get_value("VAT Invoice", {"name": revision, "docstatus": 1},
				["name", "allocated_before_cutover"], as_dict=True, for_update=True)
			hops += 1
		if not original:
			frappe.throw(f"要更正的增值税发票 {amends} 已不是有效单，请重新打开再改")
		if current and current.name != original.name:
			frappe.throw(f"票号 {number} 已记在 {current.name}，不能把 {amends} 改成这个票号")
		current = original
	if current:
		old = frappe.get_doc("VAT Invoice", current.name, for_update=archive_import or direction == "进项")
		if archive_import:
			old.check_permission("read")
			return _supplement_archived_vat(request, direction, old, doc) | {"archive_verified": True, "existing": True}
		if faces is None:
			# 没给票面行：照原票的票面行带过去，不因改别的把它丢了
			faces = [{field: row.get(field) for field in VAT_FACE_FIELDS} for row in old.face_lines]
		elif face_note and not _carry_face_mapping(faces, old.face_lines):
			face_note = ""
		if direction == "进项":
			old.check_permission("read")
			doc["company"] = old.company
		rows = [{"reference_doctype": row.reference_doctype, "reference_name": row.reference_name,
			"allocated_amount": row.allocated_amount, "bizhub_line_key": row.bizhub_line_key} for row in old.allocations]
		if direction == "进项":
			if old.get("invoice_status"):
				doc.setdefault("invoice_status", old.invoice_status)
			status = "已作废" if old.get("invoice_status") == "已作废" else doc.get("invoice_status")
			check_void_vat_allocations(status, rows, old.allocations)
		changed = [key for key, value in doc.items() if key != "company" and (
			str(old.get(key) or "") != str(value or "") if key not in ("net_total", "tax_amount", "grand_total")
			else cents(old.get(key)) != cents(value))]
		facts = [key for key in VAT_KEY_FACTS if key in changed]
		if facts and not request.get("correction"):
			return _keep_recorded_vat(request, direction, old, doc, facts)
		faces_same = vat_face_rows(faces) == vat_face_rows(old.face_lines)
		if not changed and faces_same:
			return {"status": "already_done", "docs": {"vat_invoice": current.name}, "cancelled": [], "name": current.name,
				"summary": f"增值税发票 {number} 已经是这样", **_allocation_receipt(current.name)}
		if faces_same and set(changed) <= set(LABEL_FIELDS):
			# 只改票种、票状态（提交后可改的两栏，票状态本来会变：正常→红冲→作废）：原地改、记时间线，
			# 不为一个标签作废修订（总管 11-18）
			labels = {key: doc.get(key) for key in changed}
			return _run(request, [{"op": "set", "doctype": "VAT Invoice", "name": current.name, "values": labels},
				*_note("VAT Invoice", current.name, request.get("basis"), "改票种／票状态")],
				f"改增值税发票 {number} 的票种／票状态", None) | {"name": current.name, **_allocation_receipt(current.name)}
		doc.update(amended_from=current.name, allocated_before_cutover=current.allocated_before_cutover or 0)
		actions.append({"op": "cancel", "doctype": "VAT Invoice", "name": current.name})
	auto = []
	archive_exempt = False
	if not current:
		if request.get("allocations") is not None:
			rows = [{"reference_doctype": DIRECTIONS[direction][1], "reference_name": name,
				"allocated_amount": sign * amount}
				for name, amount in sorted(_vat_amounts(request["allocations"], direction).items())]
		if archive_import:
			monthly = (frappe.conf.get("bizhub_profile_pack") or {}).get("salesMonthlyReconciliation") or {}
			party = doc.get("party")
			archive_exempt = (sign < 0 or doc.get("invoice_status") != "正常"
				or not party or held(doc["party_type"], party)
				or direction == "销项" and party == monthly.get("customer")
				or frappe.db.exists("Payer Entity", doc.get("party_name"))
				or bool(doc.get("party_tax_id") and frappe.db.exists("Payer Entity", {"tax_id": doc["party_tax_id"]})))
			if request.get("auto_allocate") and not archive_exempt and request.get("allocations") is None:
				preview = bool(request.get("preview"))
				auto = _vat_rows_by_date(doc, direction, doc["grand_total"],
					reserved=request.get("preview_reserved") if preview else None, lock=not preview)
				rows = auto
			expected = [[r["reference_doctype"], r["reference_name"], cents(r["allocated_amount"])] for r in auto]
			if not request.get("preview") and request.get("expected_allocations") != expected:
				frappe.throw("预览后可分配余额有变化，请重新预览")
	doc["allocations"] = rows
	doc["face_lines"] = faces or []
	content = {key: doc.get(key) for key in (*VAT_FIELDS, "return_against")}
	if faces:
		content["face_lines"] = vat_face_rows(faces)
	# 来源身份：调用方没给就用这张票自己的身份（方向＋开票／收票主体＋票号，和切换前迁入的老票同一写法），
	# 不落成“页面＋内容指纹”——读单、值班台、页面记同一张票都认成同一个身份
	identity = {**request, "source_key": request.get("source_key")
		or f"bizhub:vat_invoice:{'received' if direction == '进项' else direction}-{entity}-{number}"}
	doc["bizhub_source_key"] = _source_key(identity, f"{kind}:vat", {**content, "allocations": doc["allocations"]})
	if prepare_party is not None:
		actions += prepare_party(doc.get("party"), entity)
	actions.append({"ref": "vat", "op": "submit", "doctype": "VAT Invoice", "doc": doc,
		"attachments": request.get("attachments")})
	actions += _note("VAT Invoice", "$vat", request.get("basis"), "记票")
	if auto:
		actions += _note("VAT Invoice", "$vat", AUTO_NOTE, "；".join(
			f'{r["reference_name"]} {r["allocated_amount"]:,.2f}' for r in auto))
	if face_note and archive_import:
		face_note = escape(face_note) + "。原票明细：" + "；".join(
			" ".join(escape(str(line.get(k) or "")) for k in ("name", "spec", "quantity", "unit"))
			+ f"（未税 {escape(str(line.get('amount') or '0'))}，税额 {escape(str(line.get('tax_amount') or '0'))}）"
			for line in request.get("face_lines") or [])
	if face_note:
		actions.append({"op": "comment", "doctype": "VAT Invoice", "name": "$vat", "note": face_note})
	what = "改" if current else "记"
	result = _run(request, actions, f"{what}增值税发票 {number}（{flt(doc['grand_total']):,.2f}）", "vat")
	result.update(_allocation_receipt(doc=doc) if result["status"] == "preview" or not result.get("name")
		else _allocation_receipt(result["name"]))
	if auto:
		result["auto_allocated"] = [[r["reference_doctype"], r["reference_name"], r["allocated_amount"]] for r in auto]
	if archive_import:
		result.update(archive_verified=True, existing=False, resolved_party=doc.get("party"), archive_exempt=bool(archive_exempt))
	return result


def _keep_recorded_vat(request, direction, old, doc, facts):
	"""已记的票和后到的说法要紧事实对不上：原票不动；用现成的“按编号同步待办”开一条待审（进所有者工作台“要你处理”，
	规则登记在后端采购／销售的关注清单里），时间线记两边各是什么。同样的对不上（同一组说法）只开一条；所有者关掉
	（按原票不改）以后同样的说法再来不重开，换了说法才另开一条。"""
	from html import escape

	from bizhub_erp.attention_keys import VAT_SOURCE_CONFLICT, fingerprint, todo_key
	from bizhub_erp.native_attention import settings_for

	def shown(key, value):
		return f"{flt(value):,.2f}" if key in ("net_total", "tax_amount", "grand_total") else str(value or "空")

	fact_labels = {**VAT_KEY_FACTS, "party_name": "票面往来方", "party_tax_id": "往来方税号"}
	diff = "；".join(f"{fact_labels[key]} 已记 {shown(key, old.get(key))}、这次 {shown(key, doc.get(key))}" for key in facts)
	scope = "procurement" if direction == "进项" else "sales"
	key = todo_key(scope, VAT_SOURCE_CONFLICT, f"{old.name}:{fingerprint(*(f'{k}={doc.get(k)}' for k in facts))[:8]}")
	lines = (("对象", f"{direction}票 {old.invoice_no}（{old.party_name or old.party}）"), ("异常类型", VAT_SOURCE_CONFLICT),
		("类别", "待审"), ("业务时间", str(old.posting_date or "")),
		("原因", f"同一张发票两边对不上：{diff}。原票没动；要按这次的改，在更正入口改这张票；按原票不改，关掉这条。"))
	basis = str(request.get("basis") or "").strip()
	note = f"后到的说法和已记的对不上，没改票：{diff}" + (f"（这次的依据：{basis}）" if basis else "")
	actions = [{"op": "sync_todos", "scope": scope, "roles": settings_for(scope).get("roles") or [], "keys": [key],
		"items": [{"key": key, "description": "<br>".join(f"{escape(label)}：{escape(value)}" for label, value in lines),
			"reference_doctype": "VAT Invoice", "reference_name": old.name}], "reopen_closed": False},
		{"op": "comment", "doctype": "VAT Invoice", "name": old.name, "note": note}]
	return _run(request, actions, f"增值税发票 {old.invoice_no} 两边对不上，原票没动、交你定") | {
		"name": old.name, "kept_recorded": facts, **_allocation_receipt(old.name)}


def check_duplicate_payment(doc, method=None):
	"""收付款保存时拦重复：同一流水号，或同账户同往来方前后一天同金额，已记过的不再记。

	核对新收付款事实；一笔收付款可以拆分核销多张单据。
	"""
	from bizhub_erp.ledger_apply import _is_frozen_migration
	from bizhub_erp.sales_money import _real_receipt_reference

	if doc.payment_type not in ("Pay", "Receive") or doc.docstatus == 2 or _is_frozen_migration(doc):
		return
	account_field = "paid_from" if doc.payment_type == "Pay" else "paid_to"
	account = doc.get(account_field)
	if not (doc.company and account and doc.party_type and doc.party):
		return
	# 已入账凭证只调整核销行时，没有录入第二笔钱。
	identity = ("company", "payment_type", account_field, "party_type", "party", "reference_no",
		"posting_date", "paid_amount", "mode_of_payment")
	if doc.name:
		old = frappe.db.get_value("Payment Entry", {"name": doc.name, "docstatus": 1}, list(identity), as_dict=True)
		if old and all(old.get(key) == doc.get(key) for key in identity):
			return
	scope = {"company": doc.company, "payment_type": doc.payment_type, "party_type": doc.party_type,
		"party": doc.party, account_field: account, "docstatus": 1}
	if doc.name:
		scope["name"] = ["!=", doc.name]
	# 串行同账户录入。更正可能已锁原单，交叉占锁时立即退出，让整笔事务回滚。
	frappe.db.get_value("Account", account, "name", for_update=True, wait=False)
	reference = _real_receipt_reference(doc.reference_no)
	if reference:
		same = frappe.db.get_value("Payment Entry", {**scope, "reference_no": reference}, "name", for_update=True)
		if same:
			frappe.throw(f"这笔流水已记在 {same}，请在原收付款单上办理核销")
	day = frappe.utils.getdate(doc.posting_date)
	dates = ["between", [frappe.utils.add_days(day, -1), frappe.utils.add_days(day, 1)]]
	for name, previous, posting, mode in frappe.db.get_values("Payment Entry",
			{**scope, "posting_date": dates, "paid_amount": doc.paid_amount},
			["name", "reference_no", "posting_date", "mode_of_payment"], for_update=True):
		if (posting == day and not (reference and _real_receipt_reference(previous))
				or not reference and not doc.get("bizhub_source_key") and mode == doc.mode_of_payment):
			frappe.throw(f"{doc.party} 已有同账户同金额的收付款单 {name}，若确为两笔请填不同流水号")
