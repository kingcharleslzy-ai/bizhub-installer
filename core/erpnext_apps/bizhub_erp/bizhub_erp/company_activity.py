"""公司动态：某几天里提交、作废、更正的正式单据，一件业务一行（报表 Company Activity 的算法）。

页面和总管读同一份（页面取数合同，所有者 12-12，#4271）：发票和它的发货、收货并成一件，作废后修订的折叠成一件，
库存单按来源合并，补记单独一组；算法只在这里和企业钩子 ``bizhub_company_activity`` 里，网页只显示、求和。
照搬后台 ``native_company_activity.py`` 和 ``company_activity_projection.py`` 正在跑的那条路（业务日口径），
字段和说法逐字不变；后台那份等页面和其它调用方都转过来后再删（#4271 第四步）。

权限按登录人：每类单据先核读权限，没权的整类跳过（不算没读全）；单据都经 ``frappe.get_list`` 读，只回本人能读的单。
企业钩子 ``bizhub_company_activity``（hooks.py 里点名一个函数，返回一份贡献）可以给：库存单怎么认来源和分类、
明细怎么补规格、标题数量怎么说、退货怎么归并、另外的来源（如生长日报、回款）和单据类型的小标签。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, Callable
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import frappe
from erpnext import get_default_company

from bizhub_erp.stock_batch_rules import batch_label

SALES = "erpnext_sales_activity"
PROCUREMENT = "erpnext_procurement_activity"
STOCK = "erpnext_inventory"
# 统一更正入口新建的单据（如盘点更正单）在来源栏写这个值：它更正的是以前记错的账，不是记账那天发生的业务。
# 为什么：12-07 更正搬迁旧账建的贵金属盘点单按记账日进了“今天”，被当成当天真盘点（所有者 12-07：
# “那明明是我们修复 bug 又没真的盘点，你应该记到补记里才对吧”）。据此放进“补记”。
CORRECTION_SOURCE = "unified_correction"
MAX_DAYS = 31

_DOC_FIELDS = (
	"name", "posting_date", "transaction_date", "business_date", "creation", "modified", "owner",
	"modified_by", "docstatus", "amended_from", "bizhub_source", "bizhub_source_key",
	"bizhub_source_message", "remarks", "customer", "customer_name", "supplier", "supplier_name",
	"party", "party_name", "grand_total", "outstanding_amount", "paid_amount", "unallocated_amount",
	"payment_type", "mode_of_payment", "due_date", "payer_entity", "po_no", "lr_no", "lr_date",
	"bill_no", "bill_date", "invoice_no", "direction", "is_return", "update_stock", "per_billed", "per_received",
	"operation", "operator",
)
_PAIR_FIELDS = {
	"Sales Invoice": ("Delivery Note", "delivery_note", "dn_detail", "against_sales_invoice", "si_detail", "customer"),
	"Purchase Invoice": ("Purchase Receipt", "purchase_receipt", "pr_detail", "purchase_invoice", "purchase_invoice_item", "supplier"),
}
_DOCTYPES = {
	SALES: {"Sales Invoice": "posting_date", "Delivery Note": "posting_date", "VAT Invoice": "posting_date"},
	PROCUREMENT: {"Purchase Invoice": "posting_date", "Purchase Receipt": "posting_date",
				  "Purchase Order": "transaction_date", "Payment Entry": "posting_date", "VAT Invoice": "posting_date"},
	STOCK: {"Stock Entry": "posting_date", "Stock Reconciliation": "posting_date",
			"Subcontracting Order": "transaction_date", "Subcontracting Receipt": "posting_date"},
}
_NATIVE_MODULES = {STOCK: "inventory", SALES: "sales", PROCUREMENT: "procurement"}
_TABLE_FIELDS = ("items", "service_items")


@dataclass(frozen=True)
class Window:
	"""要读的那几天（本地时区的起止时刻，止不含）和要单查的一条（``activity_ref``）。

	``by_registration``：按登记日算（这几天登记了什么，不管业务日），大屏“今日 AI 工作量”数的是这个；
	默认按业务日（公司动态页、今日动态）。"""

	first: datetime
	last: datetime
	activity_ref: str | None = None
	by_registration: bool = False


@dataclass
class Hooks:
	"""企业钩子给的：库存单来源、分类、明细补充、数量说法、退货归并。都不给就只按通用说法。"""

	stock_source: Callable[[dict], str] | None = None
	classify: Callable[[str, dict, tuple | None], tuple | None] | None = None
	prepare_line_facts: Callable[[list], Callable | None] | None = None
	child_rows: Callable[[str, dict, list], list] | None = None
	activity_lines: Callable[[list, list], list] | None = None
	quantity_summary: Callable[[list, str], str] | None = None
	screen_label: Callable[[str, str], str] | None = None
	return_case: Callable[[dict], str] | None = None
	return_group: Callable[[dict], str | None] | None = None
	follow_amendments_beyond_window: bool = True


@dataclass
class Contribution:
	native_modules: dict = field(default_factory=dict)
	native: list = field(default_factory=list)
	draft_sources: list = field(default_factory=list)
	sources: list = field(default_factory=list)
	tag_labels: dict = field(default_factory=dict)
	agent_source_kinds: set = field(default_factory=set)


def local_zone():
	return ZoneInfo(frappe.utils.get_system_timezone() or "Asia/Shanghai")


def contribution() -> Contribution:
	merged = Contribution(tag_labels={"sales_payment": "收款", "procurement_batch": "采购单"})
	for path in frappe.get_hooks("bizhub_company_activity"):
		part = frappe.get_attr(path)() or {}
		merged.native_modules.update(part.get("native_modules") or {})
		merged.native.extend(filter(None, [part.get("native")]))
		merged.draft_sources.extend(part.get("draft_sources") or ())
		merged.sources.extend(part.get("sources") or ())
		merged.tag_labels.update(part.get("tag_labels") or {})
		merged.agent_source_kinds.update(part.get("agent_source_kinds") or ())
	return merged


# ---- 读单据（和后台读 ERPNext 接口回来的样子一致：日期、时刻是文字，小数是浮点） ----

def _plain(value):
	if isinstance(value, datetime | date | timedelta):
		return str(value)
	if isinstance(value, Decimal):
		return float(value)
	return value


def _row(row) -> dict:
	return {key: _plain(value) for key, value in dict(row).items()}


def _document(row) -> dict:
	"""整张单的样子和接口读单一致：没填的栏不带。"""
	return {key: _plain(value) for key, value in dict(row).items() if value is not None}


def can_read(doctype) -> bool:
	return bool(frappe.db.exists("DocType", doctype)) and frappe.has_permission(doctype, "read")


def read_list(doctype, *, fields, filters=None, or_filters=None) -> list[dict]:
	"""按单号从小到大读：同一件业务有几张单（如一次入库拆成两张库存单）时，认号小的那张当这件的原单，
	和后台接口读回的先后一致（接口不带排序时数据库按单号给）。"""
	return [_row(row) for row in frappe.get_list(doctype, fields=fields, filters=filters or [], or_filters=or_filters or [],
												 order_by=f"`tab{doctype}`.`name` asc", limit_page_length=0)]


def read_documents(doctype, names) -> dict[str, dict]:
	"""整张单（单头全部栏和明细表）一次批量读：单头一次列表，明细表按单号名单一次读。只回本人能读的单。"""
	names = sorted(set(names))
	if not names:
		return {}
	docs = {row["name"]: _document(row) for row in frappe.get_list(doctype, fields=["*"], filters=[["name", "in", names]],
																	 order_by="name asc", limit_page_length=0)}
	if not docs:
		return docs
	meta = frappe.get_meta(doctype)
	for fieldname in _TABLE_FIELDS:
		table = meta.get_field(fieldname)
		if not table or table.fieldtype != "Table":
			continue
		for doc in docs.values():
			doc[fieldname] = []
		rows = frappe.get_all(table.options, fields=["*"], order_by="idx asc", limit_page_length=0, filters=[
			["parent", "in", list(docs)], ["parenttype", "=", doctype], ["parentfield", "=", fieldname]])
		for row in rows:
			docs[row.parent][fieldname].append(_document(row))
	return docs


# ---- 说法里共用的小件 ----

def plain_number(value):
	try:
		number = Decimal(str(value).replace(",", ""))
	except InvalidOperation:
		return None
	if not number.is_finite():
		return None
	if number == number.to_integral_value():
		return str(number.quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
	return format(number.normalize(), "f")


def registered_by_kind(kind, agent_kinds=frozenset()) -> str:
	"""谁登记的：微信、邮件识别和各自动代理算 AI，manual_*、review*、页面录入算人工，其余算系统。
	大屏字幕的来源标签和“今日 AI 工作量”都只看这一个字段。来源写法：msg=微信消息识别登记，page=页面人工录入，
	mail=邮件识别，alloc/taxinv=系统分摊与税票导入（10-31 线上核过近 10 天全部来源写法）。"""
	kind = str(kind or "").lower()
	if kind.startswith(("manual", "review")) or kind == "page":
		return "human"
	if kind.startswith("wechat") or kind in {"msg", "ocr", "auto"}:
		return "ai_wechat"
	if kind.startswith("mail"):
		return "ai_mail"
	if "agent" in kind or kind in agent_kinds:
		return "ai"
	return "system"


def _iso(value: datetime) -> str:
	stamp = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
	return stamp.astimezone(timezone.utc).isoformat()


def activity_item(*, key, module, action, business_date, recorded_at, source_ref, evidence_refs,
				  doc_type=None, sequence=0, content=None, registered_by=None, agent_kinds=frozenset(), **extra):
	stamp = recorded_at.replace(tzinfo=timezone.utc) if recorded_at.tzinfo is None else recorded_at
	day = date.fromisoformat(str(business_date)[:10]) if business_date else None
	zone = local_zone()
	item = {
		"activity_ref": key, "module": module, "action": action, "sequence": sequence,
		"effect_kind": "actual", "business_date": day.isoformat() if day else None,
		"recorded_at": _iso(stamp), "recorded_date": stamp.astimezone(zone).date().isoformat(),
		"is_late_entry": bool(day and day < stamp.astimezone(zone).date()),
		"source_ref": source_ref, "evidence_refs": evidence_refs,
		"registered_by": registered_by or registered_by_kind(str(source_ref).partition(":")[0], agent_kinds),
		"document_type": doc_type,
		**(content or {"title": "正式登记", "business_summary": "原记录没有可展开业务明细", "details": [], "subjects": [],
					   "content_status": "unavailable"}),
		"view_target": {"route": "/messages", "query": {"activity_ref": key}, "source_ref": source_ref},
	}
	item.update(extra)
	return item


def _stamp(value):
	stamp = datetime.fromisoformat(str(value))
	return stamp if stamp.tzinfo else stamp.replace(tzinfo=local_zone())


def _row_source(document):
	return str(document.get("bizhub_source_key") or "").removesuffix(":invoice").removesuffix(":receipt").removesuffix(":delivery")


# ---- 原生单据：读、配对、折叠、合并、说成一件 ----

def _activity_group(doctype, doc, scope, hooks):
	returning = bool(doc.get("is_return"))
	if doctype in {"Sales Invoice", "Delivery Note"}:
		group = ("sales_return_inbound" if returning else "sales_batch", "销售退货" if returning else "销售", "")
	else:
		group = {
			"VAT Invoice": ("vat_invoice", "开票" if scope == SALES else "收票", ""),
			"Purchase Invoice": ("procurement_batch", "采购退货" if returning else "采购", ""),
			"Purchase Receipt": ("procurement_batch", "采购退货" if returning else "采购到货", ""),
			"Purchase Order": ("purchase_order", "采购下单", ""),
			"Payment Entry": ("purchase_payment", "付供应商", ""),
			"Stock Reconciliation": ("Stock Reconciliation", "库存盘点", ""),
			"Subcontracting Order": ("subcontracting_order", "委外发出", ""),
			"Subcontracting Receipt": ("subcontracting_receipt", "委外回库", ""),
		}.get(doctype)
	return hooks.classify(doctype, doc, group) if hooks.classify else group


def _read_activity_documents(company, scope, doctypes, draft_filters, hooks, window):
	entries = {}
	first, last = window.first, window.last
	day_start, day_end = first.date().isoformat(), (last.date() - timedelta(days=1)).isoformat()
	start, end = (stamp.replace(tzinfo=None).isoformat(sep=" ") for stamp in (first, last))
	target = window.target

	def stamp_range(fieldname):
		return [[fieldname, ">=", start], [fieldname, "<", end]]

	for doctype, day_field in doctypes.items():
		if target and target[0] != doctype:
			continue
		if doctype == "Stock Entry" and not hooks.stock_source:
			continue
		if not can_read(doctype):
			# 本人没有这类单据的读权限：整类不看，不算没读全。
			continue
		filters = [list(item) for item in draft_filters] if draft_filters else [["company", "=", company]]
		if doctype == "VAT Invoice":
			filters.append(["direction", "=", "销项" if scope == SALES else "进项"])
		if doctype == "Payment Entry":
			filters.extend([["party_type", "=", "Supplier"], ["payment_type", "=", "Pay"]])
		if doctype == "Purchase Order":
			filters.append(["is_subcontracted", "=", 0])
		visible = [["docstatus", "=", 0 if draft_filters else 1]]
		if target:
			selections = [filters + [["name", "=", target[1]], ["docstatus", "in", [0, 1, 2] if draft_filters else [1, 2]]]]
		else:
			selections = [filters + visible + stamp_range("creation")]
			statuses = visible if draft_filters else [["docstatus", "in", [1, 2]]]
			for day in ([] if window.by_registration else [day_field, "bill_date"] if doctype == "Purchase Invoice" else [day_field]):
				selections.append(filters + statuses + [[day, "between", [day_start, day_end]]])
			if not draft_filters:
				selections.append(filters + [["docstatus", "=", 2], *stamp_range("modified")])
		fields = ["name", "bizhub_source_key", "bizhub_source"] if doctype == "Stock Entry" else ["name"]
		names = {}
		for selection in selections:
			for row in read_list(doctype, fields=fields, filters=selection):
				if doctype == "Stock Entry" and not _activity_group(doctype, row, scope, hooks):
					continue
				names[row["name"]] = None
		docs = read_documents(doctype, names)
		entries.update({(doctype, name): docs[name] for name in names if name in docs})
	return entries


def _child_values(doc, fieldname):
	return {row[fieldname] for row in doc.get("items") or () if row.get(fieldname)}


def _parents_for_child_links(doctype, links):
	child = f"{doctype} Item"
	criteria = [[child, fieldname, "in", sorted(values)] for fieldname, values in links if values]
	if not criteria or not can_read(doctype):
		return set()
	rows = read_list(doctype, fields=["name"], filters=[["docstatus", "=", 1]], or_filters=criteria)
	return {row["name"] for row in rows}


def _linked_movements(doctype, invoices, movements, return_case):
	"""按 ERPNext 明细上的挂接两头都找；搬迁导入的老单没挂接，就按同一来源认。"""
	movement_type, forward, line_field, reverse, reverse_line, party = _PAIR_FIELDS[doctype]
	active = [doc for doc in invoices if doc["docstatus"] == 1]
	if not active:
		return {}
	needed = set().union(*(_child_values(doc, forward) for doc in active))
	needed.update(_parents_for_child_links(movement_type, (
		(reverse, {doc["name"] for doc in active}),
		(reverse_line, set().union(*(_child_values(doc, "name") for doc in active))),
		("name", set().union(*(_child_values(doc, line_field) for doc in active))),
	)))
	if can_read(movement_type):
		movements.update(read_documents(movement_type, needed - movements.keys()))
	pairs = {}
	for doc in active:
		linked_names, linked_rows = _child_values(doc, forward), _child_values(doc, line_field)
		source = _row_source(doc)
		case = return_case(doc) if return_case else ""
		eligible = [movement for movement in movements.values() if movement["docstatus"] == 1
					and doc.get("company") == movement.get("company")
					and doc.get(party) == movement.get(party)
					and bool(doc.get("is_return")) == bool(movement.get("is_return"))]
		linked = [movement for movement in eligible if movement["name"] in linked_names
				  or linked_rows & _child_values(movement, "name")
				  or doc["name"] in _child_values(movement, reverse)
				  or _child_values(doc, "name") & _child_values(movement, reverse_line)]
		if not linked:
			by_source = [movement for movement in eligible if
						 (source and source == _row_source(movement))
						 or (case and case == return_case(movement))]
			if len(by_source) == 1 or (len(by_source) > 1 and case):
				linked = by_source
		if linked:
			pairs[doc["name"]] = linked
	return pairs


def _invoices_for_movements(doctype, documents):
	"""发货、收货和发票不在同一天时，也把另一头找回来。"""
	movement_type, forward, forward_line, reverse, reverse_line, _ = _PAIR_FIELDS[doctype]
	active = [doc for (dt, _), doc in documents.items() if dt == movement_type and doc["docstatus"] == 1]
	if not active or not can_read(doctype):
		return {}
	needed = set().union(*(_child_values(doc, reverse) for doc in active))
	needed.update(_parents_for_child_links(doctype, (
		(forward, {doc["name"] for doc in active}),
		(forward_line, set().union(*(_child_values(doc, "name") for doc in active))),
		("name", set().union(*(_child_values(doc, reverse_line) for doc in active))),
	)))
	needed = {name for name in needed if (doctype, name) not in documents}
	docs = read_documents(doctype, needed)
	return {(doctype, name): docs[name] for name in sorted(needed) if name in docs}


def _line_facts(row):
	return {"item_name": row.get("item_name") or row.get("item_code") or "",
			"batch": batch_label(row.get("batch_no"), row.get("item_code")),
			"spec": row.get("spec") or "", "qty": row.get("qty"),
			"uom": row.get("uom") or row.get("stock_uom") or "",
			"rate": row.get("rate"), "amount": row.get("amount"), "group": row.get("item_group") or ""}


def _shown_rows(doctype, doc, rows):
	"""一件货在单据里只列一次。

	ERPNext 的“重新包装”（Repack）库存单把同一批货记成一行出（源仓）、一行进（目标仓）：换批次的移库只能这样记。
	两行是同一件货，动态只列进的那一行（变成了什么、去了哪）。为什么：12-07 委外外发每件列了两遍，标题克数也翻倍，
	所有者以为账重复记了两遍；账本身没重复。"""
	if doctype == "Stock Entry" and doc.get("purpose") == "Repack":
		return [row for row in rows if row.get("t_warehouse")]
	return rows


def _is_stocktake_correction(doctype, doc):
	return doctype == "Stock Reconciliation" and doc.get("bizhub_source") == CORRECTION_SOURCE


def _stocktake_change(row):
	return Decimal(str(row.get("current_qty") or 0)), Decimal(str(row.get("qty") or 0))


def _correction_summary(doc, uom_of):
	"""更正入口建的盘点更正单：标题只说账面差额，不说盘后总数；明细逐行写“账面 现在 → 改成”。

	为什么：盘点单每行记的是盘后数量，合计是这些货的全部账面（如贵金属盘点更正单账面总重数千克），
	真正改动的只是差额（如几十克）；把盘后总数当成当天的量会被误看成当天新盘入几千克。"""
	totals = defaultdict(Decimal)
	for row in doc.get("items") or ():
		before, after = _stocktake_change(row)
		totals[uom_of(row)] += after - before
	change = "、".join(f"{'+' if qty > 0 else ''}{plain_number(qty)} {unit}".strip() for unit, qty in totals.items() if qty)
	return f"账面 {change}" if change else "账面不变"


def _quantity_summary(lines):
	totals = defaultdict(Decimal)
	for row in lines:
		if row["uom"]:
			totals[row["uom"]] += abs(Decimal(str(row["qty"] or 0)))
	return "、".join(f"{plain_number(qty)} {unit}" for unit, qty in totals.items() if qty)


def _message_source(doc):
	for fieldname in ("bizhub_source_message", "bizhub_source", "source_detail", "bizhub_source_key"):
		value = unquote(str(doc.get(fieldname) or ""))
		if value.isdecimal():
			return f"opening:wechat_messages:{value}"
		if match := re.search(r"(?:^|:)(msg|message|wechat|wechat_messages|mail|mail_messages):(\d+)(?:$|:)", value):
			origin = "mail_messages" if match[1].startswith("mail") else "wechat_messages"
			return f"opening:{origin}:{match[2]}"
	return ""


def _public_document(doctype, doc, lines):
	fields = {key: doc[key] for key in _DOC_FIELDS if key in doc}
	if source := _message_source(doc):
		fields["bizhub_source_message"] = source
	return {"doctype": doctype, "doc": {**fields, "items": lines}}


def _project_native(scope, module, records, hooks, vat, enhance_line, agent_kinds):
	doctype, doc = records[0]
	kind, label, service = _activity_group(doctype, doc, scope, hooks)
	if kind == "procurement_batch" and {dt for dt, _ in records} >= {"Purchase Invoice", "Purchase Receipt"} and not doc.get("is_return"):
		label = "采购到货"

	def line_facts(row):
		facts = _line_facts(row)
		return enhance_line(row, facts) if enhance_line else facts

	delivery_lines = {
		row["name"]: row for dt, movement in records if dt == "Delivery Note"
		for row in movement.get("items") or () if row.get("name")
	}
	matched_delivery_lines = set()
	lines, sources, refs, related = [], set(), [], []
	for dt, record in records:
		child_rows = record.get("items") or ()
		if dt == "Subcontracting Receipt":
			child_rows = [row for row in child_rows if not row.get("is_scrap_item")]
		child_rows = _shown_rows(dt, record, child_rows)
		if hooks.child_rows:
			child_rows = hooks.child_rows(kind, record, child_rows)
		facts = []
		for row in child_rows:
			line = line_facts(row)
			if _is_stocktake_correction(dt, record):
				before, after = _stocktake_change(row)
				line["spec"] = " ".join(filter(None, (line["spec"], f"账面 {plain_number(before)} → {plain_number(after)}")))
			if dt == "Sales Invoice" and row.get("dn_detail") in delivery_lines:
				movement = line_facts(delivery_lines[row["dn_detail"]])
				matched_delivery_lines.add(row["dn_detail"])
				line["batch"] = line["batch"] or movement["batch"]
				line["spec"] = line["spec"] or movement["spec"]
				line["group"] = line["group"] or movement["group"]
				if movement["uom"] != line["uom"] and movement["uom"] == "克":
					line["weight_g"] = abs(movement["qty"])
			facts.append(line)
		if dt == doctype:
			lines.extend(facts)
		if source := _message_source(record):
			sources.add(source)
		refs.append(f"erpnext:{dt}:{record['name']}")
		related.append(_public_document(dt, record, facts))
	if doctype == "Sales Invoice":
		represented_batches = {line["batch"] for line in lines if line["batch"]}
		for name, row in delivery_lines.items():
			fact = line_facts(row)
			if name not in matched_delivery_lines and fact["batch"] and fact["batch"] not in represented_batches:
				lines.append(fact)
				represented_batches.add(fact["batch"])
	if hooks.activity_lines:
		lines = hooks.activity_lines(records, lines)
	stock_effect = any(dt == "Delivery Note" or (dt == "Sales Invoice" and record.get("update_stock"))
					   for dt, record in records)
	tags = []
	if kind in {"sales_batch", "sales_return_inbound"} and stock_effect:
		tags.append("已回库" if kind == "sales_return_inbound" else "已出库")
	if kind == "sales_return_inbound" and any(dt == "Sales Invoice" for dt, _ in records):
		tags.append("已冲红")
	if kind == "sales_batch" and any(record["name"] in vat for dt, record in records if dt == "Sales Invoice"):
		tags.append("已开票" if all(vat.get(record["name"], 0) >= (record.get("grand_total") or 0) - 0.005
								   for dt, record in records if dt == "Sales Invoice") else "部分开票")
	if kind == "procurement_batch" and {dt for dt, _ in records} >= {"Purchase Invoice", "Purchase Receipt"}:
		tags.extend(("已到货", "已记应付"))
	cancelled = doc["docstatus"] == 2
	action = "cancelled" if cancelled else "amended" if doc.get("amended_from") else "submitted"
	correction = doc.get("bizhub_source") == CORRECTION_SOURCE
	if correction:
		label = "盘点更正" if doctype == "Stock Reconciliation" else "更正旧账"
	quantity = (_correction_summary(doc, lambda row: line_facts(row)["uom"]) if _is_stocktake_correction(doctype, doc)
				else hooks.quantity_summary(lines, service) if hooks.quantity_summary else _quantity_summary(lines))
	screen_label = hooks.screen_label(doctype, label) if hooks.screen_label else label
	screen = " · ".join(filter(None, (screen_label, quantity, *tags)))
	headline = " · ".join(filter(None, (label, quantity)))
	amounts = [record["grand_total"] for dt, record in records
			   if dt == doctype and record.get("grand_total") is not None]
	amount = doc.get("paid_amount") if doctype == "Payment Entry" else sum(amounts) if amounts else None
	recorded_at = _stamp(doc["modified"] if cancelled else doc["creation"])
	if not cancelled:
		recorded_at = max(_stamp(record["creation"]) for _, record in records)
	movement_days = [record["posting_date"] for dt, record in records if dt in {"Delivery Note", "Purchase Receipt"}]
	day = doc.get("posting_date") or doc.get("transaction_date") or doc.get("business_date")
	if movement_days:
		day = min(movement_days)
	elif doctype == "Purchase Invoice" and doc.get("bill_date"):
		day = min(day, doc["bill_date"])
	key = f"{scope}:{doctype}:{doc['name']}"
	source_ref = str(doc.get("bizhub_source") or doc.get("bizhub_source_key") or refs[0])
	return activity_item(
		key=key, module=module, agent_kinds=agent_kinds,
		action=action, business_date=day, recorded_at=recorded_at, source_ref=source_ref,
		evidence_refs=[*refs, *sorted(sources)], doc_type=kind,
		registered_by=registered_by_kind("msg" if any("wechat_messages" in key for key in sources)
										 else "mail" if sources else source_ref.partition(":")[0], agent_kinds),
		headline=headline, screen_text=screen, belt_amount=amount, source_keys=sorted(sources),
		native_document=_public_document(doctype, doc, lines), related_documents=related[1:], activity_tags=tags,
		content={"title": label, "business_summary": headline, "details": [], "subjects": [], "content_status": "expanded"},
		# 更正旧账的单在改账那天进“补记”一组（见 CORRECTION_SOURCE），不算那天的业务。
		**({"correction": True, "is_late_entry": True} if correction else {}),
	)


def _vat_by_sales(names):
	if not names or not can_read("VAT Invoice"):
		return {}
	child = "VAT Invoice Allocation"
	rows = read_list("VAT Invoice", fields=[f"`tab{child}`.reference_name as sale", f"`tab{child}`.allocated_amount as amount"],
					 filters=[["docstatus", "=", 1], ["is_return", "=", 0],
							  [child, "reference_doctype", "=", "Sales Invoice"],
							  [child, "reference_name", "in", sorted(names)]])
	totals = defaultdict(float)
	for row in rows:
		totals[row["sale"]] += float(row["amount"] or 0)
	return totals


def _replaced_documents(documents, *, follow_beyond_window):
	replaced = {(doctype, doc["amended_from"]) for (doctype, _), doc in documents.items()
				if doc["docstatus"] == 1 and doc.get("amended_from")}
	if not follow_beyond_window:
		return replaced
	cancelled = defaultdict(set)
	for (doctype, name), doc in documents.items():
		if doc["docstatus"] == 2:
			cancelled[doctype].add(name)
	for doctype, names in cancelled.items():
		# 后面几天才修订的也算，连着作废几版的一并追。
		predecessors = {name: documents[(doctype, name)].get("amended_from") for name in names}
		pending = {name for name in names if (doctype, name) not in replaced}
		seen = set(pending)
		while pending:
			rows = read_list(doctype, fields=["name", "amended_from", "docstatus"], filters=[
				["amended_from", "in", sorted(pending)], ["docstatus", "in", [1, 2]]])
			pending = set()
			for row in rows:
				if row["docstatus"] == 1:
					replaced.add((doctype, row["amended_from"]))
				elif row["name"] not in seen:
					predecessors[row["name"]] = row["amended_from"]
					seen.add(row["name"])
					pending.add(row["name"])
		for _, name in tuple(key for key in replaced if key[0] == doctype):
			while (previous := predecessors.get(name)) and (doctype, previous) not in replaced:
				replaced.add((doctype, previous))
				name = previous
	return replaced


def _read_native_events(company, scope, module, doctypes, draft_filters, hooks, window, agent_kinds):
	documents = _read_activity_documents(company, scope, doctypes, draft_filters, hooks, window)
	if not window.target:
		replaced = _replaced_documents(documents, follow_beyond_window=hooks.follow_amendments_beyond_window)
		documents = {key: doc for key, doc in documents.items() if key not in replaced}
	groups, hidden = {}, set()
	if scope in (SALES, PROCUREMENT):
		invoice_type = "Sales Invoice" if scope == SALES else "Purchase Invoice"
		movement_type = _PAIR_FIELDS[invoice_type][0]
		extra = _invoices_for_movements(invoice_type, documents)
		invoices = [doc for (dt, _), doc in (documents | extra).items() if dt == invoice_type]
		movements = {name: doc for (dt, name), doc in documents.items() if dt == movement_type}
		claimed_by = {}
		for invoice_name, linked in _linked_movements(invoice_type, invoices, movements, hooks.return_case).items():
			invoice_key = (invoice_type, invoice_name)
			records = [(movement_type, row) for row in linked]
			if not (invoice_key in documents or any((movement_type, row["name"]) in documents for row in linked)):
				continue
			if invoice_key in extra:
				documents[invoice_key] = extra[invoice_key]
			roots = {claimed_by[record[1]["name"]] for record in records if record[1]["name"] in claimed_by}
			if roots:
				parent = next(root for root in groups if root in roots)
				groups[parent].append((invoice_type, documents[invoice_key]))
				groups[parent].extend(record for record in records if record[1]["name"] not in claimed_by)
				hidden.add(invoice_key)
				for root in [key for key in groups if key in roots and key != parent]:
					merged = [(invoice_type, documents[root]), *groups.pop(root)]
					groups[parent].extend(merged)
					claimed_by.update({row["name"]: parent for dt, row in merged if dt == movement_type})
					hidden.add(root)
			else:
				parent = invoice_key
				groups[parent] = records
			claimed_by.update({record[1]["name"]: parent for record in records})
			hidden.update((movement_type, row["name"]) for row in linked)
		if scope == SALES and hooks.return_group:
			# 一次实物退货跨几张原销售单时会开几张红字发票，按同一次退货并成一件。
			cases = {}
			for key, doc in sorted(documents.items(), key=lambda entry: entry[0][0] != invoice_type):
				dt, _ = key
				if key in hidden or dt not in {invoice_type, movement_type} or doc["docstatus"] != 1 or not doc.get("is_return"):
					continue
				case = hooks.return_group(doc)
				if not case:
					continue
				identity = (doc["customer"], doc["posting_date"], case)
				parent = cases.setdefault(identity, key)
				if parent != key:
					groups.setdefault(parent, []).extend([(dt, doc), *groups.pop(key, [])])
					hidden.add(key)
		vat = _vat_by_sales({doc["name"] for doc in invoices if doc["docstatus"] == 1}) if scope == SALES else {}
	else:
		vat = {}
		business_keys = {}
		for key, doc in sorted(documents.items(), key=lambda item: item[0][0] == "Stock Entry"):
			dt, _ = key
			kind, label, _ = _activity_group(dt, doc, scope, hooks)
			source = (hooks.stock_source(doc) if dt == "Stock Entry"
					  else doc.get("bizhub_source") or doc.get("source_detail") or doc.get("bizhub_source_key"))
			if not source or doc["docstatus"] == 2:
				continue
			day = doc.get("posting_date") or doc.get("transaction_date") or doc.get("business_date")
			identity = (kind, label, day, source)
			if identity in business_keys:
				parent = business_keys[identity]
				# 委外原生单据和库存单说的是同一次实物移动。
				if parent[0] == dt:
					groups.setdefault(parent, []).append((dt, doc))
				hidden.add(key)
			else:
				business_keys[identity] = key
	records = [[(key[0], doc), *groups.get(key, [])] for key, doc in documents.items() if key not in hidden]
	enhance_line = hooks.prepare_line_facts(records) if hooks.prepare_line_facts else None
	return [_project_native(scope, module, group, hooks, vat, enhance_line, agent_kinds) for group in records]


def native_source(scope, module, doctypes, draft_filters=()):
	def read(window, hooks, agent_kinds):
		if window.activity_ref:
			prefix, _, ref = window.activity_ref.partition(":")
			doctype, _, name = ref.partition(":")
			if prefix != scope or doctype not in doctypes or not name:
				return []
			window = _Targeted(window, (doctype, name))
		else:
			window = _Targeted(window, None)
		company = get_default_company()
		if not company:
			frappe.throw("没有设默认公司")
		items = _read_native_events(company, scope, module, doctypes, draft_filters, hooks, window, agent_kinds)
		if not window.target and not window.by_registration:
			# 发票和发货、收货可能不在同一天过账。
			first, last = window.first.date().isoformat(), window.last.date().isoformat()
			items = [item for item in items if first <= item["business_date"] < last
					 or (item["business_date"] < first and first <= item["recorded_date"] < last)]
		items.sort(key=lambda row: (row["recorded_at"], row["activity_ref"]), reverse=True)
		return items
	return read


@dataclass(frozen=True)
class _Targeted:
	window: Window
	target: tuple | None

	@property
	def first(self):
		return self.window.first

	@property
	def last(self):
		return self.window.last

	@property
	def by_registration(self):
		return self.window.by_registration


# ---- 汇总：各来源读一遍，按登记时间排，分出补记 ----

def project_calendar(items, *, first, last):
	"""“补记”一组：这几天补录、业务日期在前的单，和这几天用更正入口改旧账的单（``correction``，见
	``CORRECTION_SOURCE``）。更正单的记账日就是改账那天，但它不是那天的业务，不算进当天。"""
	late, regular = [], []
	for item in items:
		bucket = late if (item.get("is_late_entry") and item.get("business_date")
						  and (item["business_date"] < first or item.get("correction"))
						  and first <= item.get("recorded_date", "") <= last) else regular
		bucket.append(item)
	return regular, late


def read_activity(*, from_date: date, to_date: date, activity_ref: str | None = None, by_registration: bool = False):
	"""回 (当天各件, 补记各件, 各来源读没读全)。按编号单查、按登记日算时都放在当天里，不分补记。"""
	if to_date < from_date or (to_date - from_date).days >= MAX_DAYS:
		frappe.throw(f"日期范围要在 {MAX_DAYS} 天以内")
	zone = local_zone()
	window = Window(first=datetime.combine(from_date, time.min, zone),
					last=datetime.combine(to_date + timedelta(days=1), time.min, zone),
					activity_ref=activity_ref or None, by_registration=by_registration)
	part = contribution()
	hooks = Hooks()
	opened = []
	for opener in part.native:
		values = opener()
		opened.append(values)
		for name, value in values.items():
			setattr(hooks, name, value)
	agent_kinds = frozenset(part.agent_source_kinds)
	sources = [*part.sources]
	modules = {**_NATIVE_MODULES, **part.native_modules}
	sources.extend((scope, native_source(scope, modules[scope], _DOCTYPES[scope])) for scope in (STOCK, SALES, PROCUREMENT))
	sources.extend((source["key"], native_source(source["key"], source["module"], source["doctypes"], source.get("draft_filters") or ()))
				   for source in part.draft_sources)
	items, states = [], {}
	for key, read in sources:
		try:
			rows = read(window, hooks, agent_kinds)
		except Exception as exc:  # noqa: BLE001 - 一个来源读不到不拖垮别的，报没读全
			frappe.log_error(title="公司动态来源没读到", message=f"{key}: {frappe.get_traceback()}")
			states[key] = {"status": "unknown", "count": None, "error": type(exc).__name__}
			continue
		items.extend(rows)
		states[key] = {"status": "ok", "count": len(rows), "error": None}
	for item in items:
		item["tag_label"] = part.tag_labels.get(item.get("document_type")) or str(item.get("title") or "") or "业务登记"
	items.sort(key=lambda item: (item["recorded_at"], item["activity_ref"].split(":", 1)[0], item["sequence"], item["action"]), reverse=True)
	if activity_ref or by_registration:
		return items, [], states
	regular, late = project_calendar(items, first=from_date.isoformat(), last=to_date.isoformat())
	return regular, late, states
