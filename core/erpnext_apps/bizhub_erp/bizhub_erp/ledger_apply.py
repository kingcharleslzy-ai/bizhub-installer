"""“一次办完”的批量写入口：一次请求在 ERPNext 里把一串动作做完，要么全成、要么全不成。

原来是站点上的服务端脚本 ``bizhub_ledger_apply``（在服务器部署目录里，不在版本库），11-17 搬进扩展包，
做成白名单方法 ``bizhub_erp.ledger_apply.apply``，跟镜像走。行为和原脚本（指纹 3de06be52c9f）一致，只多一种行引用写法（见下）。
站点上的旧脚本等正式站点换上带本文件的镜像、后端改调新路径后停用。

入参 ``payload``（JSON 文本）：
	{"preview": false,
	 "actions": [
	   {"ref": "pi1", "op": "submit", "doctype": "Purchase Invoice", "doc": {...}},     # 建并提交（doc 里带 bizhub_source_key）
	   {"op": "cancel", "doctype": "Payment Entry", "name": "ACC-PAY-..."},            # 作废
	   {"op": "set", "doctype": "Purchase Invoice", "name": "...", "values": {...}},    # 改提交后还能改的字段（或主数据）
	   {"op": "ensure", "doctype": "Supplier", "name": "...", "doc": {...}},             # 主数据缺了就建（不提交）
	   {"op": "order_items", "doctype": "Sales Order" | "Purchase Order", "name": "...", "items": [{"docname": "行ID", "qty": 950, "rate": 10}, ...]},
	   {"op": "close_order" | "reopen_order", "doctype": "Sales Order" | "Delivery Note" | "Purchase Order" | "Purchase Receipt" | "Subcontracting Order" | "Material Request", "name": "..."},  # 自带的关闭／重新打开
	   {"op": "attach", "doctype": "Sales Invoice", "name": "...", "attachments": ["f1"]},   # 给已有单补挂原图
	   {"op": "reconcile", "doctype": "Payment Entry", "name": "ACC-PAY-...",                 # 付款对账：把收付款挂到单上
	    "allocations": [{"reference_doctype": "Sales Invoice", "reference_name": "...", "allocated_amount": 100}]},
	   {"op": "unreconcile", "doctype": "Payment Entry", "name": "ACC-PAY-...",               # 撤销挂接：从这几张单上撤下来
	    "references": [{"reference_doctype": "Sales Invoice", "reference_name": "..."}]},
	   {"op": "allocate_by_date", "doctype": "Payment Entry"|"VAT Invoice", "name": "$payment"|"...", "note": "…"},  # 按先后挂满，备注记时间线
	   {"op": "remind", "doctype": "VAT Invoice", "name": "...|$<ref>", "user": "<账号>", "key": "范围:规则:对象",  # 记待办、记备注（通用）
	    "description": "新票种原文：xxx，请补对照", "note": "时间线上留的一句原文"},
	   {"op": "sync_todos", "scope": "logistics", "role": "Stock Manager", "items": [{"key": "logistics:…", "description": "…"}]},  # 按编号同步待办（可带 reference_doctype、reference_name）
	   {"op": "master_allocate" | "master_insert" | "master_rows" | "master_rename", ...},  # 全量历史站主档写口，见 master_apply.py
	 ],
	 "files": {"f1": {"file_name": "群图片 2026-11-16 16:10 第1张.jpg", "content": "<base64>"}}}
原图附件（A2）：“建并提交”的动作可带 ``"attachments": [文件引用]``，引用指向请求里的 ``files``（同一张图被几张单
用到只传一次）。单据提交后在同一个事务里建成 Frappe 自带的私有附件（File，``is_private=1``，挂在这张单上）：
点开要登录、对这张单有读权限；同样内容 Frappe 只在磁盘上存一份。这张单已挂过同样内容的就跳过；改单时 Frappe
自己把旧单的附件带到修订单上。只预览时不建附件（预览会整体回滚，磁盘上的文件回滚不掉）。
``attach`` 可另外带 ``source_key`` 和 ``expected_content_hash``，把单个私有日常原档按来源键补挂或更新。
首次补挂的原指纹为空；替换前核对原指纹，同样内容重交不写。
``files`` 里一项也可以不带内容、只给站点原件目录（``/private/files/legacy/``）里的地址：``{"file_name": ..., "file_url": ...}``，
建出的附件只记这个地址、不复制原件（群消息原图就在这个只读挂载目录里，一张原图只留一份）。
doc 里的字符串值：
- ``"$<ref>"`` 换成同一请求里前面那张新单的单号（付款挂刚建的应付单）；
- ``"$<ref>.<明细表>.<第几行>"`` 换成那张新单那一行的行号（收货单行连刚建的应付单行 ``purchase_invoice_item``，
  发票行连刚建的发货单行 ``dn_detail``）。这种写法只在这里一份，各写账口共用。
挂接（T9）：收付款单挂到哪张单、挂多少，用它自带的付款对账（Payment Reconciliation）和撤销挂接（Unreconcile Payment），
收付款单本身不作废重开；改挂金额＝先撤这一对再按新数挂。作废应收单时它按会计设置“作废发票时摘掉付款”自己把挂着的收款摘下来。
记待办、记备注（通用，各条提醒都走它）：在这张单上记一条 ERPNext 原生待办（ToDo，派给启用的 ``user``），
并在单据时间线留一条备注（``note``，不给就不留）。同一张单同样文字的待办、备注已有就不再记，所以重放不会重复。
重放：按来源键、作废状态、字段和挂接金额逐项核对，只做还没办的动作。全都办过就零写入，仍返回各个建单引用对应的单号。
只预览：执行还没办的动作，算出结果后整体回滚（库里什么都不留）。
权限：只有带“BizHub Ledger Writer”角色的账号（值班台／读单那把接口钥匙）能调；单据本身的权限照 ERPNext 的。
"""

import base64
import hashlib
import json
import mimetypes
import os
import re
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal
from functools import partial
from html import escape, unescape
from math import isfinite
from pathlib import Path
from urllib.parse import quote

import frappe
from frappe.core.doctype.file.utils import get_content_hash
from frappe.utils import cint, flt, get_datetime, get_time, getdate, now_datetime, nowdate, sanitize_html

from bizhub_erp import master_apply
from bizhub_erp.attention_keys import (
	ALLOCATION_WATCH_SCOPES, DELIVERY_OVERDUE, NOTIFICATION_TODO_RULES, SALES_DELIVERY_NOTIFICATION,
	SALES_WATCH, fingerprint, todo_key,
)
from bizhub_erp.business_rule_errors import BusinessRuleRejected
from bizhub_erp.office_records import sync_office_record

WRITER_ROLE = "BizHub Ledger Writer"
# 新前端写入页点得动按钮的角色（先只给所有者）：页面直接调直写方法，方法按它或接口账号放行。
PAGE_WRITER_ROLE = "BizHub 页面写账"
_SALES_DELIVERY_TODO = "销售订单 % 第 % 行：%还差 %，交期 %"
ORDER_OPS = ("order_items", "close_order", "reopen_order")
LINK_OPS = ("reconcile", "unreconcile")
_replacing_vat_invoice = ContextVar("_replacing_vat_invoice", default=None)


@contextmanager
def _allowing_vat_invoice_replacement(doctype: str, name: str):
	token = _replacing_vat_invoice.set((doctype, name))
	try:
		yield
	finally:
		_replacing_vat_invoice.reset(token)


def guard_invoice_cancel_vat_allocations(doc, method=None):
	"""销售单、采购应付单作废前硬防线（所有者 2026-12-10 拍板，#4127）：
	若仍存在指向本单且所属增值税发票为提交态（docstatus=1）的核销分配行，且不在同事务修订/替换重开上下文内，
	直接拦下要求先在增值税发票解绑核销后再作废，防止留下指向已作废单据的悬空税票分配。"""
	if _is_frozen_migration(doc):
		return
	if _replacing_vat_invoice.get() == (doc.doctype, doc.name):
		return
	if _invoice_allocations(doc.doctype, doc.name):
		frappe.throw("该单据仍关联已提交的增值税发票核销，请先在增值税发票解绑核销后再作废")
# 销售和采购的钱直写用同一个执行器：
# - invoice_from：从来源行开销售单 {"ref","op":"invoice_from","lines":[{"dn_detail"|"so_detail": 行号或"$引用.items.N","qty","rate"?}],"doc":{来源键、日期、备注…}}
#   发货单行用自带“从发货单生成”、订单行用自带“从订单生成”，拼成一张提交；行上来源栏原生带，开超原生量就拦。
# - amend：作废＋修订 {"ref","op":"amend","doctype":"Sales Invoice","name","items":[{"sales_invoice_item","qty"?,"rate"?}],"doc":{来源键…}}
#   原单挂着的收款、增值税发票分配在同一事务里改指新单（不再另发请求）。带 ``align_delivery_rates`` 时，
#   挂着的发货单行单价和销售单（改后）不一样的，发货单同一事务作废＋修订成同一单价（ERPNext 改已提交发货单单价就是这么办），
#   新销售单挂新发货单；不带就不动发货单（两边本来可以不同，由改的人挑）。
# - vat_mode：销售单开不开票（提交后可改）{"op","doctype":"Sales Invoice","name","no_vat_invoice","basis"?}，它挂的发货单行一起改，不作废
# - vat_allocations：改一张增值税发票的整份分配行（提交后可改）{"op","doctype":"VAT Invoice","name","allocations":[…]}
# - vat_face_lines：改一张增值税发票的整份票面货品行（提交后可改，同分配行）{"op","doctype":"VAT Invoice","name","face_lines":[…]}
# - comment：时间线记一句（改单、改挂、作废的理由）{"op","doctype","name"|"$引用","note"}；同样文字记过就不再记
# - delivery_deduction：开票前确认不计费量，按来源保存在原发货行，数量用库存单位。
# - link_order_lines：已提交（含已开销售单）的发货行补挂原订单行 {"op","doctype":"Delivery Note","name","customer",
#   "lines":{发货行: 订单行}}；只补关联、不动库存和金额，挂完按原生办法重算订单已发、已开票和状态。
INVOICE_OPS = ("invoice_from", "amend")
PAYMENT_ORDER_DOCTYPES = ("Sales Order", "Purchase Order")
PAYMENT_REFERENCE_DOCTYPES = ("Sales Invoice", "Purchase Invoice", *PAYMENT_ORDER_DOCTYPES)


@frappe.whitelist(methods=["POST"])
def apply(payload: str | None = None) -> dict:
	request = json.loads(payload or "{}")
	roles = set(frappe.get_roles())
	if WRITER_ROLE not in roles and not (PAGE_WRITER_ROLE in roles and _only_todo_decisions(request)):
		frappe.throw("这个口子只给值班台／读单的接口账号用", frappe.PermissionError)
	return execute(request)


def _only_todo_decisions(request: dict) -> bool:
	"""整批只有结待办（结案、转关注、转异常），不带附件。

	为什么页面写账角色也能办这一种：工作台上所有者自己给待办结案、转关注是页面办事（同收付款直写认这个角色，
	见 sales_money），以前只认接口写账账号，通用站老板（只有页面写账角色）点了结案被拒（12-12 首日真机）。
	只放行这一种：每条照旧要本人读得到这件待办（_resolve_todo），别的写账动作仍只认接口写账账号。"""
	actions = request.get("actions")
	return (isinstance(actions, list) and bool(actions) and not request.get("files")
		and all(isinstance(action, dict) and action.get("op") == "resolve_todo" for action in actions))


@frappe.whitelist(methods=["POST"])
def page_amend(payload: str | None = None) -> dict:
	"""Lock the previewed voucher and amend it within Frappe's request transaction."""
	if not ({WRITER_ROLE, PAGE_WRITER_ROLE} & set(frappe.get_roles())):
		frappe.throw("当前账号不可办理单据修订", frappe.PermissionError)
	request = json.loads(payload or "{}")
	doctype, name, doc = request.get("doctype"), request.get("name"), request.get("doc")
	if not doctype or not name or not isinstance(doc, dict):
		frappe.throw("缺少原单或修订内容，请重新打开并预览")
	original = frappe.get_doc(doctype, name, for_update=True)
	for ptype in ("cancel", "create", "submit", "amend"):
		if not frappe.has_permission(doctype, ptype, doc=original):
			frappe.throw("当前账号缺少作废或提交修订版的权限", frappe.PermissionError)
	if not original.meta.is_submittable or original.docstatus != 1 or request.get("expected_modified") != str(original.modified):
		frappe.throw("原单已变化，请重新打开并预览")

	items = doc.get("items") or []
	original_items = original.get("items") or []
	# Native stock reconciliation queues cancellation and submission beyond this size.
	if doctype == "Stock Reconciliation" and max(len(original_items), len(items)) > 100:
		frappe.throw("这张盘点单明细过多，请到原生盘点单页面办理")
	for copy in request.get("bundles") or ():
		row, key = copy.get("row"), copy.get("key")
		if (key not in ("serial_and_batch_bundle", "rejected_serial_and_batch_bundle")
				or type(row) is not int or not 0 <= row < min(len(items), len(original_items))
				or not original_items[row].get(key) or items[row].get(key) != original_items[row].get(key)):
			frappe.throw("修订版批次包与原单明细不一致，请重新打开并预览")
		bundle = frappe.get_doc(dict(copy["data"], doctype="Serial and Batch Bundle", docstatus=0,
			voucher_type=doctype, voucher_no=None, voucher_detail_no=None, is_cancelled=0))
		bundle.insert()
		items[row][key] = bundle.name

	cancelled = [original.name]
	new_doc = _amend_in_place(original, doc, cancelled=cancelled)
	if reason := str(request.get("reason") or "").strip():
		for voucher in (original, new_doc):
			_timeline_note(doctype, voucher.name, escape(reason, quote=False), execute=True)
	return {"name": new_doc.name, "cancelled": original.name}


def _snapshot_payment_references(original, after_doc: dict | None = None) -> list:
	"""作废原单前先取挂在原单上的已提交收付款明细；有日记账核销或带着收付款改往来方/币种时直接拦。

	为什么拦日记账核销：开启作废自动解绑收付款（unlink_payment_on_cancellation_of_invoice=1）后，ERPNext 原生作废会调
	remove_ref_doc_link_from_jv 把关联日记账分录的 reference_name 静默清空；而日记账核销多为多方代收、互抵货款或期初结清等
	双向分录，不能按普通单张收付款自动拆改重挂，故在作废前显式拦下并提示先处理核销或走调整凭证，防静默解绑冲抵。"""
	doctype = original.doctype
	if doctype not in PAYMENT_REFERENCE_DOCTYPES:
		return []
	if frappe.db.exists("Journal Entry Account", {
		"reference_type": doctype, "reference_name": original.name, "docstatus": 1,
	}):
		frappe.throw(f"{original.name} 挂有日记账核销，请先撤挂核销后再办理作废修订", BusinessRuleRejected)
	payments = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": doctype, "reference_name": original.name, "docstatus": 1},
		fields=["parent", "allocated_amount", "account"],
		order_by="creation asc, idx asc",
	)
	if payments and isinstance(after_doc, dict):
		party_field = "customer" if doctype in ("Sales Invoice", "Sales Order") else "supplier"
		if after_doc.get(party_field) and after_doc.get(party_field) != original.get(party_field):
			frappe.throw(f"{original.name} 已挂有收付款，修改往来方前请先撤挂收付款", BusinessRuleRejected)
		if after_doc.get("currency") and after_doc.get("currency") != original.get("currency"):
			frappe.throw(f"{original.name} 已挂有收付款，修改币种前请先撤挂收付款", BusinessRuleRejected)
	return payments


def _check_payment_references_restored(doc, expected_by_parent: dict[str, float]) -> list[str]:
	"""回读核对新单上重挂的收付款核销金额与原单快照一致，缺漏或少挂一律报错回滚。"""
	if not expected_by_parent:
		return []
	rows = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": doc.doctype, "reference_name": doc.name, "docstatus": 1},
		fields=["parent", "allocated_amount"],
	)
	actual_by_parent = defaultdict(float)
	for row in rows:
		actual_by_parent[row.parent] += flt(row.allocated_amount)
	problems = []
	for parent, expected_amt in expected_by_parent.items():
		actual_amt = flt(actual_by_parent.get(parent, 0.0))
		if abs(actual_amt - flt(expected_amt)) >= 0.005:
			problems.append(f"收付款 {parent} 核销金额应为 {flt(expected_amt, 2)}，实为 {flt(actual_amt, 2)}")
	if doc.doctype in PAYMENT_ORDER_DOCTYPES:
		expected_total = flt(sum(expected_by_parent.values()))
		if flt(doc.get("advance_paid")) + 0.005 < expected_total:
			problems.append(f"订单已收付预款栏应不少于 {flt(expected_total, 2)}，实为 {flt(doc.get('advance_paid'), 2)}")
	return problems


def _reconcile_order_advance(payment, doctype: str, order_doc, amount: float) -> None:
	"""用 ERPNext 自带对账入口把收付款重新挂回修订后的销售/采购订单，并同步预收预付台账与订单已付额。

	为什么要有：开启作废订单解绑预付款（unlink_advance_payment_on_cancelation_of_order=1）后，原单作废会摘掉预收预付引用；
	自带 Payment Reconciliation 单据只面向发票、原 _amend 曾跳过订单收付款导致修订后预付款脱落，故直调官方底层
	reconcile_against_document 与独立预收预付科目下的 repost_advance_payment_ledger + set_total_advance_paid 完整重挂。"""
	from erpnext.accounts.utils import reconcile_against_document, repost_advance_payment_ledger

	party_account = payment.paid_from if payment.payment_type == "Receive" else payment.paid_to
	unallocated = flt(payment.unallocated_amount)
	if unallocated + 0.005 < amount:
		frappe.throw(f"收付款单 {payment.name} 可挂余额不足，无法重挂到 {order_doc.name}", BusinessRuleRejected)
	alloc = min(amount, unallocated) if abs(amount - unallocated) < 0.005 else amount
	dr_or_cr = "credit_in_account_currency" if payment.payment_type == "Receive" else "debit_in_account_currency"
	entry = frappe._dict(
		voucher_type="Payment Entry",
		voucher_no=payment.name,
		voucher_detail_no=None,
		against_voucher_type=doctype,
		against_voucher=order_doc.name,
		account=party_account,
		party_type=payment.party_type,
		party=payment.party,
		dr_or_cr=dr_or_cr,
		unreconciled_amount=unallocated,
		unadjusted_amount=unallocated,
		allocated_amount=alloc,
		exchange_rate=payment.get_exchange_rate(),
		difference_amount=0,
		difference_posting_date=payment.posting_date,
		difference_account=frappe.get_cached_value("Company", payment.company, "exchange_gain_loss_account"),
	)
	reconcile_against_document([entry])
	if payment.book_advance_payments_in_separate_party_account:
		repost_advance_payment_ledger(frappe.get_doc("Payment Entry", payment.name))
		order_doc.reload()
		order_doc.set_total_advance_paid()


def _restore_payment_references(new_doc, payments: list, *, strict_full: bool = True) -> dict[str, float]:
	"""新单提交后在同一事务里把原单收付款重挂回新单；超额挂不下或回读少挂时抛错回滚整笔事务。"""
	if not payments:
		return {}
	doctype = new_doc.doctype
	total_wanted = flt(sum(flt(row.allocated_amount) for row in payments))
	if doctype in PAYMENT_ORDER_DOCTYPES:
		order_total = flt(new_doc.get("rounded_total") or new_doc.get("grand_total"))
		capacity = max(0.0, order_total - flt(new_doc.get("advance_paid")))
	else:
		capacity = flt(new_doc.get("outstanding_amount"))
	if strict_full and total_wanted > capacity + 0.005:
		frappe.throw(
			f"修订后的单据可核销金额 {flt(capacity, 2)} 小于原单已核销收付款金额 {flt(total_wanted, 2)}，请先撤挂或调整收付款后再修订",
			BusinessRuleRejected,
		)
	left = capacity
	expected_by_parent: dict[str, float] = {}
	for row in payments:
		wanted = flt(row.allocated_amount)
		amount = wanted if strict_full else min(wanted, left)
		if amount > 0.005:
			payment = frappe.get_doc("Payment Entry", row.parent)
			if doctype in PAYMENT_ORDER_DOCTYPES:
				_reconcile_order_advance(payment, doctype, new_doc, amount)
			else:
				_reconcile_one(payment, doctype, new_doc.name, amount)
			expected_by_parent[row.parent] = flt(expected_by_parent.get(row.parent, 0.0) + amount)
			left -= amount
	new_doc.reload()
	problems = _check_payment_references_restored(new_doc, expected_by_parent)
	if problems:
		frappe.throw("收付款重挂回读对不上，整笔撤回：" + "；".join(problems), BusinessRuleRejected)
	new_doc.flags.expected_payment_allocations = dict(expected_by_parent)
	return expected_by_parent


_BUNDLE_FIELDS = ("serial_and_batch_bundle", "rejected_serial_and_batch_bundle")


def _snapshot_revision_bundles(original, doc: dict) -> list[tuple[dict, str, object, dict]]:
	"""作废原单前，把修订单仍引用原单批次包的行记下来；改了批号/序列号的摘掉旧包改走批号栏，其余留待作废后同事务克隆。"""
	orig_bundles = {}
	for table in original.meta.get_table_fields():
		for row in original.get(table.fieldname) or ():
			for field in _BUNDLE_FIELDS:
				if bundle_name := row.get(field):
					orig_bundles[bundle_name] = row
	if not orig_bundles:
		return []
	queued = []
	for table in original.meta.get_table_fields():
		for new_row in doc.get(table.fieldname) or ():
			if not isinstance(new_row, dict):
				continue
			for field in _BUNDLE_FIELDS:
				old_name = new_row.get(field)
				if not old_name or old_name not in orig_bundles:
					continue
				orig_row = orig_bundles[old_name]
				batch_changed = bool(new_row.get("batch_no")) and new_row.get("batch_no") != orig_row.get("batch_no")
				serial_changed = bool(new_row.get("serial_no")) and new_row.get("serial_no") != orig_row.get("serial_no")
				if field == "serial_and_batch_bundle" and (batch_changed or serial_changed):
					new_row.pop(field, None)
					new_row["use_serial_batch_fields"] = 1
					continue
				orig_bundle = frappe.get_doc("Serial and Batch Bundle", old_name)
				if orig_bundle.docstatus != 1:
					continue
				snap = {
					"name": orig_bundle.name,
					"company": orig_bundle.company,
					"item_code": orig_bundle.item_code,
					"warehouse": orig_bundle.warehouse,
					"type_of_transaction": orig_bundle.type_of_transaction,
					"has_serial_no": orig_bundle.has_serial_no,
					"has_batch_no": orig_bundle.has_batch_no,
					"entries": [
						{
							"batch_no": entry.batch_no,
							"serial_no": entry.serial_no,
							"qty": entry.qty,
							"warehouse": entry.warehouse,
							"incoming_rate": entry.incoming_rate,
						}
						for entry in (orig_bundle.entries or ())
					],
				}
				queued.append((new_row, field, orig_row, snap))
	return queued


def _clone_revision_bundles(doctype: str, doc: dict, queued: list[tuple[dict, str, object, dict]]) -> None:
	"""在原单作废释放库存后、修订单提交前，同事务克隆新草稿批次包并挂到修订单对应行。"""
	for new_row, field, orig_row, snap in queued:
		if field == "rejected_serial_and_batch_bundle":
			wh = new_row.get("rejected_warehouse") or snap["warehouse"]
			old_qty = flt(orig_row.get("rejected_qty"))
			new_qty = flt(new_row.get("rejected_qty"))
		elif snap["type_of_transaction"] == "Outward":
			wh = new_row.get("s_warehouse") or new_row.get("warehouse") or snap["warehouse"]
			old_qty = flt(orig_row.get("qty"))
			new_qty = flt(new_row.get("qty"))
		else:
			wh = new_row.get("t_warehouse") or new_row.get("warehouse") or snap["warehouse"]
			old_qty = flt(orig_row.get("qty"))
			new_qty = flt(new_row.get("qty"))
		old_cf = flt(orig_row.get("conversion_factor") or 1)
		new_cf = flt(new_row.get("conversion_factor") or old_cf or 1)
		old_stock_qty = abs(old_qty * old_cf)
		new_stock_qty = abs(new_qty * new_cf)
		entries = [dict(entry, warehouse=wh or entry.get("warehouse")) for entry in snap["entries"]]
		if abs(new_stock_qty - old_stock_qty) > 1e-6:
			if len(entries) != 1:
				frappe.throw(
					f"明细行批次包 {snap['name']} 含多条分录，改数量时无法自动拆分，请先核对各批数量",
					BusinessRuleRejected,
				)
			entries[0]["qty"] = -new_stock_qty if snap["type_of_transaction"] == "Outward" else new_stock_qty
		bundle = frappe.get_doc({
			"doctype": "Serial and Batch Bundle",
			"docstatus": 0,
			"company": doc.get("company") or snap["company"],
			"item_code": new_row.get("item_code") or snap["item_code"],
			"warehouse": wh,
			"type_of_transaction": snap["type_of_transaction"],
			"has_serial_no": snap["has_serial_no"],
			"has_batch_no": snap["has_batch_no"],
			"voucher_type": doctype,
			"voucher_no": None,
			"voucher_detail_no": None,
			"is_cancelled": 0,
			"entries": entries,
		})
		bundle.insert()
		new_row[field] = bundle.name
		if field == "serial_and_batch_bundle":
			new_row["use_serial_batch_fields"] = 0


def _amend_in_place(original, doc: dict, *, cancelled: list | None = None):
	"""已锁定的已提交原单原生作废，按 ``doc``（改好的整份单据）修订再提交；页面修订和通用更正（``revise``）共用这一份。
	来源键被作废原单占着时接 ``~n``；原单挂着的收付款核销与采购收货单在同一事务里快照并重挂回新单，入库腿负库存延后到新单提交后再核。"""
	doctype = original.doctype
	doc = dict(doc)
	doc.update(doctype=doctype, amended_from=original.name, docstatus=0)
	doc.pop("name", None)
	queued_bundles = _snapshot_revision_bundles(original, doc)
	payments = _snapshot_payment_references(original, doc)
	receipts = _purchase_receipts(doctype, original.name) if doctype in PURCHASE_RECEIPT_LINKS else []
	receipt_copies = []
	if receipts:
		after_items = doc.get("items") or []
		if len(after_items) != len(original.items):
			frappe.throw(f"{original.name} 已关联采购收货单，增删明细行前请先处理关联收货单", BusinessRuleRejected)
		changes = {
			old_row.name: new_row
			for old_row, new_row in zip(original.items, after_items)
			if isinstance(new_row, dict)
		}
		receipt_copies = [_copy_purchase_receipt(receipt, original, changes) for receipt in receipts]
		for receipt in receipts:
			receipt.cancel()
			if cancelled is not None and receipt.name not in cancelled:
				cancelled.append(receipt.name)
		original.reload()
	checks = _stock_revision_checks(original, {"op": "submit", "doctype": doctype, "doc": doc})
	if doctype in ("Sales Invoice", "Purchase Invoice"):
		with _allowing_vat_invoice_replacement(doctype, original.name):
			_cancel_for_revision(original, checks)
	else:
		_cancel_for_revision(original, checks)
	if queued_bundles:
		_clone_revision_bundles(doctype, doc, queued_bundles)
	doc.pop("bizhub_source_key", None)
	if source_key := original.get("bizhub_source_key"):
		doc["bizhub_source_key"] = _fresh_key(doctype, source_key)
	if payments:
		doc.pop("advances", None)
		doc.pop("outstanding_amount", None)
		if doctype in PAYMENT_ORDER_DOCTYPES:
			doc["advance_paid"] = 0
	if receipts:
		doc["per_received"] = original.get("per_received") or 0
		for old_row, new_row in zip(original.items, doc.get("items") or []):
			if isinstance(new_row, dict):
				for field in ("received_qty", "received_stock_qty"):
					if field in new_row:
						new_row[field] = old_row.get(field) or 0
	new_doc = frappe.get_doc(doc)
	_submit_revision(new_doc)
	if checks:
		_validate_stock_revision(checks)
	expected_payments = _restore_payment_references(new_doc, payments, strict_full=True)
	for copy in receipt_copies:
		_restore_purchase_receipt(copy, original, new_doc)
	if receipt_copies:
		new_doc.reload()
		if expected_payments:
			new_doc.flags.expected_payment_allocations = expected_payments
	return new_doc


# 通用更正（所有者 12-07：「为什么不把这种权限全部放开给值班台？？ 非要碰到事情一点一点补吗？」「好的 就这样做」）：
# 值班台对任意单据改栏位、作废重做、作废，不再按单据类型逐个登记写口。只守三条底线：改前整份备份成私有附件（``attach``）、
# 改完在同一事务里回读并核总账借贷（``verify``，对不上整个请求回滚，库里什么都不留）、原单和新单时间线各留一句（``comment``）。
# - revise：已提交的单原生作废＋修订 {"ref","op":"revise","doctype","name","expected_modified","doc":{改好的整份单据}}
# - edit：没提交的单（不能提交的单、草稿）原单原生保存；已提交的单只改“提交后允许修改”的栏时原生提交后修改
#   {"op":"edit","doctype","name","expected_modified",
#   "values":{表头栏: 值},"rows":[{"table","row":原单行号,"values":{栏: 值}}]}
# - verify：回读核对 {"op":"verify","doctype","name"|"$引用","fields":{栏: 值},"rows":[{"table","index":第几行(0起),"values":{…}}]}
# - create：新建 {"ref","op":"create","doctype","key":重放键,"doc":{表头栏: 值, 子表栏: [{栏: 值}]}}（所有者 12-08 选
#   “给值班台的改数据入口加上新建”，首个用途是会计维度过滤这类只有管理员后台能建的配置）。Frappe 自带 insert，
#   可提交的单接着 submit（和 /api/resource 新建同一条路，必填、链接、重复等由 ERPNext 自己校验）。新建没有“改前”，
#   留痕靠后面的 comment；同样内容重交按时间线里的重放键认回同一张有效单，不建第二张。
# - rename：改名或合并 {"op":"rename","doctype","name":原名,"new_name":新名,"merge":false}，见 ``_rename_document``。
# 以下四种是 ERPNext 16.61 自带能力的薄壳（#4596，所有者 12-17「全部一起接」）：
# - create 带 "from":{"doctype":来源单据类型,"name":来源单号|"$引用"}：官方“从来源单生成”出底稿，
#   "doc" 改表头，"rows":[{"table","row":来源明细行号,"values"|"delete":true}] 改或去底稿里来自那一行的行，见 ``_mapped_draft``。
# - files：给单挂上站上已有的文件、或把挂着的解绑 {"op":"files","doctype","name","attach":[文件地址],"detach":[文件地址]}。
# - offset：往来对冲 {"op":"offset","voucher_type","voucher_no","invoice_type","invoice_no","amount","key":重放键}。
# - split_batch：拆批次 {"op":"split_batch","batch","warehouse","qty","new_batch_id","key":重放键}。
# 多步：同一请求里各动作带 "step":第几步（``erpnext.document`` 的 steps），开头一次锁住各步原单，见 ``_lock_steps``。


def _revise(action, cancelled: list | None = None):
	original = frappe.get_doc(action["doctype"], action["name"], for_update=True)
	if (not original.meta.is_submittable or original.docstatus != 1
			or str(original.modified) != str(action.get("expected_modified") or "")):
		frappe.throw("原单已变化，请重新预览")
	return original, _amend_in_place(original, action.get("doc") or {}, cancelled=cancelled)


def _edit_rows(doc, rows):
	"""``rows`` 指到的明细行：[(table, 行, 要改的栏)]；行号不在这张单里就拦。"""
	found = []
	for item in rows or ():
		table = item.get("table")
		row = next((line for line in doc.get(table) or () if line.name == item.get("row")), None)
		if row is None:
			frappe.throw(f"{doc.doctype} {doc.name} 里没有明细行 {item.get('row')}")
		found.append((table, row, item.get("values") or {}))
	return found


def _edit_deletes(doc, deletes):
	"""``deletes`` 指到的要删明细行：[(table, 行)]；行号不在这张单里就拦。"""
	found = []
	for item in deletes or ():
		table = item.get("table")
		row = next((line for line in doc.get(table) or () if line.name == item.get("row")), None)
		if row is None:
			frappe.throw(f"{doc.doctype} {doc.name} 里没有明细行 {item.get('row')}")
		found.append((table, row))
	return found


def _edit_same(action) -> bool:
	if action.get("appends") or action.get("deletes"):
		return False
	if not frappe.db.exists(action["doctype"], action["name"]):
		return False
	doc = frappe.get_doc(action["doctype"], action["name"])
	return all(_same_field_value(doc.meta.get_field(key), doc.get(key), value)
		for key, value in (action.get("values") or {}).items()) and all(
		_same_field_value(row.meta.get_field(key), row.get(key), value)
		for _table, row, values in _edit_rows(doc, action.get("rows")) for key, value in values.items())


def _edit(action):
	doc = frappe.get_doc(action["doctype"], action["name"], for_update=True)
	if doc.docstatus not in (0, 1) or str(doc.modified) != str(action.get("expected_modified") or ""):
		frappe.throw("单据刚被改过，请重新预览")
	rows = _edit_rows(doc, action.get("rows"))
	deletes = _edit_deletes(doc, action.get("deletes"))
	appends = list(action.get("appends") or ())
	if doc.docstatus == 1:
		# 已提交的单只改“提交后允许修改”的栏（ERPNext 原生提交后修改，不作废、不重过账）；别的栏走 revise 作废重做。
		locked = [key for key, _ in (action.get("values") or {}).items()
			if not (doc.meta.get_field(key) and doc.meta.get_field(key).allow_on_submit)]
		for table, row, values in rows:
			table_df = doc.meta.get_field(table)
			table_allowed = bool(table_df and table_df.allow_on_submit)
			locked += [key for key in values
				if not (table_allowed or (row.meta.get_field(key) and row.meta.get_field(key).allow_on_submit))]
		for table, _row in deletes:
			table_df = doc.meta.get_field(table)
			if not (table_df and table_df.allow_on_submit):
				locked.append(table)
		for item in appends:
			table = item.get("table")
			table_df = doc.meta.get_field(table)
			if not (table_df and table_df.allow_on_submit):
				locked.append(str(table or ""))
		if locked:
			frappe.throw(f"{doc.doctype} {doc.name} 已提交，{'、'.join(dict.fromkeys(locked))} 提交后不能直接改，请重新预览")
	for key, value in (action.get("values") or {}).items():
		doc.set(key, value)
	for _table, row, values in rows:
		for key, value in values.items():
			row.set(key, value)
	touched_tables = set()
	for table, row in deletes:
		doc.remove(row)
		touched_tables.add(table)
	for item in appends:
		table = item.get("table")
		if not (doc.meta.get_field(table) and doc.meta.get_field(table).fieldtype in ("Table", "Table MultiSelect")):
			frappe.throw(f"{doc.doctype} 没有明细表 {table}")
		doc.append(table, dict(item.get("values") or {}))
		touched_tables.add(table)
	for table in touched_tables:
		for idx, row in enumerate(doc.get(table) or (), 1):
			row.idx = idx
	doc.save()
	return doc


def _submit_draft(action):
	"""将已存在的草稿单（docstatus=0）原生提交入账。"""
	doc = frappe.get_doc(action["doctype"], action["name"], for_update=True)
	if not doc.meta.is_submittable:
		frappe.throw(f"{doc.doctype} 不是可提交单据")
	if doc.docstatus == 1:
		return doc
	if doc.docstatus != 0 or str(doc.modified) != str(action.get("expected_modified") or ""):
		frappe.throw("草稿单已变化，请重新预览")
	doc.submit()
	return doc


def _created_by_key(action):
	"""同一份新建已经办过：时间线里记着这个重放键、还有效（没作废）的那张。"""
	key = str(action.get("key") or "").strip()
	if not key:
		frappe.throw("通用新建要带重放键")
	names = frappe.get_all("Comment", filters={"reference_doctype": action["doctype"], "comment_type": "Comment",
		"content": ["like", f"%{key}%"]}, pluck="reference_name")
	for name in dict.fromkeys(names):
		status = frappe.db.get_value(action["doctype"], name, "docstatus")
		if status is not None and cint(status) != 2:
			return name
	return None


def _create(action, created=None, created_docs=None):
	if not action.get("from"):
		doc = frappe.get_doc(dict(action.get("doc") or {}, doctype=action["doctype"]))
	else:
		doc, source_name = _mapped_draft(action, created or {}, created_docs)
	doc.insert()
	if doc.meta.is_submittable and action.get("submit", True):
		doc.submit()
	if action.get("from"):
		_check_mapped(doc, source_name, action.get("rows"))
	return doc


# 来源单据类型＋目标单据类型 → ERPNext 16.61 自带的“从来源单生成”（页面上“创建 → …”按钮调的同一个方法）。
# 为什么（#4596，盘点 A.3 第 11 项）：值班台手搭整张单常漏 so_detail / dn_detail / return_against 这类关联，
# 官方映射一次带全。调用方只给两种单据类型和来源单号，不收方法名、不按传入路径反射，表外的一律拒。
_MAPPERS = {
	("Quotation", "Sales Order"): "erpnext.selling.doctype.quotation.quotation.make_sales_order",
	("Sales Order", "Delivery Note"): "erpnext.selling.doctype.sales_order.sales_order.make_delivery_note",
	("Sales Order", "Sales Invoice"): "erpnext.selling.doctype.sales_order.sales_order.make_sales_invoice",
	("Delivery Note", "Sales Invoice"): "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice",
	("Delivery Note", "Delivery Note"): "erpnext.stock.doctype.delivery_note.delivery_note.make_sales_return",
	("Sales Invoice", "Delivery Note"): "erpnext.accounts.doctype.sales_invoice.sales_invoice.make_delivery_note",
	("Sales Invoice", "Sales Invoice"): "erpnext.accounts.doctype.sales_invoice.sales_invoice.make_sales_return",
	("Material Request", "Purchase Order"): "erpnext.stock.doctype.material_request.material_request.make_purchase_order",
	("Material Request", "Stock Entry"): "erpnext.stock.doctype.material_request.material_request.make_stock_entry",
	("Purchase Order", "Purchase Receipt"): "erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_receipt",
	("Purchase Order", "Purchase Invoice"): "erpnext.buying.doctype.purchase_order.purchase_order.make_purchase_invoice",
	("Purchase Receipt", "Purchase Invoice"): "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_purchase_invoice",
	("Purchase Receipt", "Purchase Receipt"): "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_purchase_return",
	("Purchase Receipt", "Stock Entry"): "erpnext.stock.doctype.purchase_receipt.purchase_receipt.make_stock_entry",
	("Purchase Invoice", "Purchase Invoice"): "erpnext.accounts.doctype.purchase_invoice.purchase_invoice.make_debit_note",
}
# 收付款单按官方 get_payment_entry 从这几种单生成（带好往来方、科目和核销行）。
_PAYMENT_SOURCES = ("Sales Order", "Sales Invoice", "Purchase Order", "Purchase Invoice")


def _source_line(doc, table, line):
	"""官方底稿（或生成好的单）里来自来源明细行 ``line`` 的那一行：映射把来源行号写进 so_detail、dn_detail 这类栏，按值认；
	认出不止一行就拒（不猜改哪行）。"""
	rows = [row for row in doc.get(table) or () if line in row.as_dict().values()]
	if len(rows) > 1:
		frappe.throw(f"{table} 里有 {len(rows)} 行都带着 {line}，认不出是哪一行")
	return rows[0] if rows else None


def _mapped_draft(action, created, created_docs):
	source = action.get("from") or {}
	source_doctype, target = source.get("doctype"), action["doctype"]
	source_name = _resolve(source.get("name"), created, created_docs)
	if (source_doctype, target) not in _MAPPERS and not (target == "Payment Entry" and source_doctype in _PAYMENT_SOURCES):
		frappe.throw(f"不支持从 {source_doctype} 生成 {target}：只认 ERPNext 自带的“从来源单生成”")
	if frappe.db.get_value(source_doctype, source_name, "docstatus") != 1:
		frappe.throw(f"来源单 {source_doctype} {source_name} 不是已提交的有效单")
	if target == "Payment Entry":
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		doc = get_payment_entry(source_doctype, source_name)
	else:
		doc = frappe.get_attr(_MAPPERS[(source_doctype, target)])(source_name)
	for key, value in (action.get("doc") or {}).items():
		doc.set(key, value)
	for item in action.get("rows") or ():
		row = _source_line(doc, item.get("table"), item.get("row"))
		if row is None:
			frappe.throw(f"官方底稿 {item.get('table')} 里没有来自来源明细行 {item.get('row')} 的行（已发完、已开完的行官方不带出）")
		if item.get("delete"):
			doc.remove(row)
		else:
			row.update(item.get("values") or {})
	for table in {item.get("table") for item in action.get("rows") or ()}:
		for idx, row in enumerate(doc.get(table) or (), 1):
			row.idx = idx
	return doc, source_name


def _check_mapped(doc, source_name, rows):
	"""生成后同一事务回读：确实挂着来源单（明细或表头里有来源单号），改过的行存成要的值、去掉的行不在。"""
	doc.reload()
	wrong = [] if any(source_name in row.as_dict().values() for row in (doc, *doc.get_all_children())) else [
		f"新单没挂上来源单 {source_name}"]
	for item in rows or ():
		row = _source_line(doc, item.get("table"), item.get("row"))
		if item.get("delete"):
			if row is not None:
				wrong.append(f"来源行 {item.get('row')} 应去掉")
		elif row is None:
			wrong.append(f"来源行 {item.get('row')} 不见了")
		else:
			wrong += [f"来源行 {item.get('row')} 的 {key} 要 {value}，存成 {row.get(key)}"
				for key, value in (item.get("values") or {}).items()
				if not _same_field_value(row.meta.get_field(key), row.get(key), value)]
	if wrong:
		frappe.throw("生成回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def _done_by_key(doctype: str, name: str, key: str) -> bool:
	"""对冲、拆批这类不建单据的动作：这张单的时间线里记着这个重放键，就是已经办过。"""
	return bool(key) and bool(frappe.db.exists("Comment", {"reference_doctype": doctype, "reference_name": name,
		"comment_type": "Comment", "content": ["like", f"%{key}%"]}))


def _attached_urls(doctype: str, name: str) -> set:
	return set(frappe.get_all("File", filters={"attached_to_doctype": doctype, "attached_to_name": name}, pluck="file_url"))


def _files_same(action) -> bool:
	attached = _attached_urls(action["doctype"], action["name"])
	return set(action.get("attach") or ()) <= attached and not set(action.get("detach") or ()) & attached


def _link_files(action):
	"""给单挂上站上已有的文件、把挂着的解绑（#4596，盘点 A.3 第 19 项）。

	挂：用 Frappe 自带 ``File.create_attachment_copy`` 按原文件地址再建一条挂接记录，原件和它原来挂的单都不动。
	解绑：只清这条挂接记录的 ``attached_to_doctype / attached_to_name``，不删记录、不删磁盘上的原件（删 File 时
	Frappe 会在没有别的记录指着时删原件，所以这里永远不删）；单据栏位里的图和官方“受保护附件”（已提交单）照原生拦。
	通用改单仍不开放 File（Core 模块），只经这一个动作改挂接。
	"""
	doctype, name = action["doctype"], action["name"]
	if not frappe.db.exists(doctype, name):
		frappe.throw(f"要挂附件的单不存在 {doctype} {name}")
	for url in action.get("detach") or ():
		for file_name in frappe.get_all("File", filters={"attached_to_doctype": doctype, "attached_to_name": name,
				"file_url": url}, pluck="name"):
			file = frappe.get_doc("File", file_name)
			if file.attached_to_field:
				frappe.throw(f"{file.file_name} 是单据栏位 {file.attached_to_field} 里的图，改那一栏，不在这里解绑")
			file.validate_protected_file()
			file.attached_to_doctype = file.attached_to_name = None
			file.flags.ignore_permissions = True  # 写账角色已在入口核过，同 _insert_attachment
			file.save()
	for url in action.get("attach") or ():
		if url in _attached_urls(doctype, name):
			continue
		source = frappe.get_all("File", filters={"file_url": url, "is_folder": 0}, pluck="name", limit=1)
		if not source:
			frappe.throw(f"站上没有这份文件 {url}，只能挂已有的文件")
		frappe.get_doc("File", source[0]).create_attachment_copy(doctype, name, ignore_permissions=True)
	if not _files_same(action):
		frappe.throw("附件回读对不上，整笔撤回、什么都没改")
	gone = [url for url in action.get("detach") or () if not frappe.db.exists("File", {"file_url": url})]
	if gone:
		frappe.throw("解绑后文件记录不见了，整笔撤回：" + "、".join(gone))


# 能拿来冲发票的单：收付款单、日记账、红字票（退货发票）。
_OFFSET_VOUCHERS = ("Payment Entry", "Journal Entry", "Sales Invoice", "Purchase Invoice")


def _outstanding(voucher_type: str, voucher_no: str, party_type: str, party: str) -> float:
	"""这张单在付款台账（Payment Ledger Entry）上还没结的数（发票为正、没挂完的收付款和红字票为负）。"""
	return flt(frappe.db.sql("""select coalesce(sum(amount_in_account_currency), 0) from `tabPayment Ledger Entry`
		where against_voucher_type = %s and against_voucher_no = %s and party_type = %s and party = %s and delinked = 0""",
		(voucher_type, voucher_no, party_type, party))[0][0], 2)


def _party_balance(party_type: str, party: str, company: str) -> float:
	return flt(frappe.db.sql("""select coalesce(sum(amount_in_account_currency), 0) from `tabPayment Ledger Entry`
		where party_type = %s and party = %s and company = %s and delinked = 0""", (party_type, party, company))[0][0], 2)


def _offset(action):
	"""往来对冲（#4596，盘点 A.3 第 13 项）：把一张收付款单、日记账或红字票按指定金额冲到一张发票上。

	用 ERPNext 自带付款对账（Payment Reconciliation）的 ``reconcile_allocations``：收付款、日记账走
	``reconcile_against_document``，红字票走 ``reconcile_dr_cr_note``（官方生成一张冲账日记账）。单例表本身不当单据开放。
	同一事务回读：发票未结少了正好这个数、冲账那张未结多了这个数、这家往来在公司里的总余额不变；对不上整笔撤回。
	"""
	voucher_type, voucher_no = action.get("voucher_type"), action.get("voucher_no")
	invoice_type, invoice_no = action.get("invoice_type"), action.get("invoice_no")
	amount = flt(action.get("amount"), 2)
	if voucher_type not in _OFFSET_VOUCHERS or invoice_type not in ("Sales Invoice", "Purchase Invoice") or amount <= 0:
		frappe.throw("对冲要写明冲账单（收付款单、日记账或红字票）、被冲的发票和正的金额")
	invoice = frappe.get_doc(invoice_type, invoice_no)
	if invoice.docstatus != 1 or cint(invoice.get("is_return")):
		frappe.throw(f"被冲的 {invoice_no} 要是已提交的正常发票")
	if frappe.db.get_value(voucher_type, voucher_no, "docstatus") != 1:
		frappe.throw(f"冲账单 {voucher_no} 要是已提交的有效单")
	if voucher_type == invoice_type and not cint(frappe.db.get_value(voucher_type, voucher_no, "is_return")):
		frappe.throw(f"{voucher_no} 不是红字票，不能拿来冲发票")
	if invoice.get("currency") and invoice.currency != frappe.get_cached_value("Company", invoice.company, "default_currency"):
		frappe.throw(f"{invoice_no} 是外币发票，对冲有汇差要记汇兑损益，请在 ERPNext 付款对账页办")
	# 锁住被冲的发票再查一次重放键：两个进程同时交同一笔对冲，后一个等前一个提交后认出已办过（#4596 审查）。
	frappe.db.get_value(invoice_type, invoice_no, "name", for_update=True)
	if _done_by_key(invoice_type, invoice_no, action.get("key")):
		return
	party_type = "Customer" if invoice_type == "Sales Invoice" else "Supplier"
	party = invoice.customer if party_type == "Customer" else invoice.supplier
	account = invoice.debit_to if party_type == "Customer" else invoice.credit_to
	if voucher_type == "Payment Entry":
		recon = _reconciliation(frappe.get_doc(voucher_type, voucher_no), account)
		if recon.party_type != party_type or recon.party != party:
			frappe.throw(f"{voucher_no} 和 {invoice_no} 不是同一家往来")
	else:
		recon = frappe.new_doc("Payment Reconciliation")
		recon.update({"company": invoice.company, "party_type": party_type, "party": party,
			"receivable_payable_account": account, "payment_name": voucher_no})
	before = (_outstanding(invoice_type, invoice_no, party_type, party),
		_outstanding(voucher_type, voucher_no, party_type, party), _party_balance(party_type, party, invoice.company))
	_reconcile_pair(recon, voucher_type, voucher_no, invoice_type, invoice_no, amount, free_only=True)
	after = (_outstanding(invoice_type, invoice_no, party_type, party),
		_outstanding(voucher_type, voucher_no, party_type, party), _party_balance(party_type, party, invoice.company))
	wrong = []
	if abs(before[0] - after[0] - amount) > 0.005:
		wrong.append(f"发票未结应少 {amount}，实少 {flt(before[0] - after[0], 2)}")
	if abs(after[1] - before[1] - amount) > 0.005:
		wrong.append(f"冲账单未结应多 {amount}，实多 {flt(after[1] - before[1], 2)}")
	if abs(after[2] - before[2]) > 0.005:
		wrong.append(f"往来总余额变了 {flt(after[2] - before[2], 2)}")
	if wrong:
		frappe.throw("对冲回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def _split_batch(action):
	"""拆批次（#4596，盘点 A.3 第 22 项）：ERPNext 自带 ``split_batch``，按原批、仓库、数量生成新批次和一张官方重新包装单。

	防线同批次改名（``stock_batch_rules.guard_batch_rename``）：库存流水上还有老式纯文字批号写着原批的不拆
	（新单据走批次包，老式那几条会和拆出的数对不上）；新批号已存在不拆（官方会接着往已有批次里记）。
	同一事务回读：原批＋新批在这个仓的结存之和等于拆前、新批正好是拆出的数，这个仓这种货的数量和金额都不变。
	"""
	from erpnext.stock.doctype.batch.batch import get_batch_qty, split_batch

	batch, warehouse, new_batch = action.get("batch"), action.get("warehouse"), action.get("new_batch_id")
	qty = flt(action.get("qty"))
	item = frappe.db.get_value("Batch", batch, "item")
	if not item or not warehouse or not new_batch or qty <= 0:
		frappe.throw("拆批次要写明原批次、仓库、新批号和正的数量")
	frappe.db.get_value("Batch", batch, "name", for_update=True)
	if _done_by_key("Batch", batch, action.get("key")):
		return
	if frappe.db.exists("Batch", new_batch):
		frappe.throw(f"新批号 {new_batch} 已经有了，换一个")
	if frappe.db.exists("Stock Ledger Entry", {"batch_no": batch}):
		frappe.throw(f"批次 {batch} 还有老式库存流水直接写着批号，不能拆")
	before = flt(get_batch_qty(batch_no=batch, warehouse=warehouse))
	if qty > before + 1e-9:
		frappe.throw(f"批次 {batch} 在 {warehouse} 只有 {before}，拆不出 {qty}")
	stock = frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, ["actual_qty", "stock_value"])
	made = split_batch(batch, item, warehouse, qty, new_batch)
	kept, moved = flt(get_batch_qty(batch_no=batch, warehouse=warehouse)), flt(get_batch_qty(batch_no=made, warehouse=warehouse))
	stock_after = frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, ["actual_qty", "stock_value"])
	wrong = []
	if made != new_batch:
		wrong.append(f"新批号成了 {made}")
	if abs(moved - qty) > 1e-6 or abs(kept + moved - before) > 1e-6:
		wrong.append(f"拆前 {before}，拆后原批 {kept}、新批 {moved}")
	if abs(flt(stock_after[0]) - flt(stock[0])) > 1e-6 or abs(flt(stock_after[1]) - flt(stock[1])) > 0.01:
		wrong.append("这个仓这种货的结存数量或金额变了")
	if wrong:
		frappe.throw("拆批回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def _lock_steps(actions):
	"""多步同一事务（#4596，盘点 A.3 第 18 项）：开头一次锁住各步要改的原单（for update）并核没被别人动过；
	之后每步按本事务里的现状办——前一步联动改了后一步的单（如作废发货单会改订单的已发数）是本请求自己改的，
	不再按规划时的修改时间拦。"""
	for action in actions:
		if action.get("expected_modified") and str(frappe.db.get_value(
				action["doctype"], action["name"], "modified", for_update=True)) != str(action["expected_modified"]):
			frappe.throw(f"第 {action.get('step')} 步的 {action['doctype']} {action['name']} 已被改过，请重新预览")


def _stored(doctype: str, name: str) -> bool:
	"""库里有一张名字一字不差（含大小写）就是它的单（库按不分大小写比，大小写纠错时原名新名会互相查到）。"""
	return frappe.db.get_value(doctype, name, "name") == name


def _renamed_already(action) -> bool:
	"""改名已办过：原名没了、新名在，而且新单时间线上有 ERPNext 改名（合并）时自己记的那句“从原名改来”。
	原名去了别处、新名本来就有的不算（不然会把原单的快照和理由挂到一张不相干的单上）。"""
	doctype, old, new = action.get("doctype"), action.get("name"), action.get("new_name")
	return bool(doctype and old and new) and not _stored(doctype, old) and _stored(doctype, new) and bool(
		frappe.db.exists("Comment", {"reference_doctype": doctype, "reference_name": new, "comment_type": "Edit",
			"content": ["like", f"%{old}%"]}))


def _stale_link_refs(doctype: str, name: str) -> list[str]:
	"""还有哪些地方指着这个名字：Frappe 改名自己用的链接栏和动态链接清单，单例按单例值看。"""
	from frappe.model.dynamic_links import get_dynamic_link_map
	from frappe.model.rename_doc import get_link_fields

	stale = []
	for field in get_link_fields(doctype):
		parent, fieldname = field["parent"], field["fieldname"]
		if field.get("issingle"):
			found = frappe.db.get_singles_dict(parent).get(fieldname) == name
		else:
			found = frappe.db.exists(parent, {fieldname: name})
		if found:
			stale.append(f"{parent}.{fieldname}")
	for df in get_dynamic_link_map().get(doctype, []):
		meta = frappe.get_meta(df.parent)
		if meta.is_virtual:
			continue
		if meta.issingle:
			values = frappe.db.get_singles_dict(df.parent)
			found = values.get(df.options) == doctype and values.get(df.fieldname) == name
		else:
			found = frappe.db.exists(df.parent, {df.options: doctype, df.fieldname: name})
		if found:
			stale.append(f"{df.parent}.{df.fieldname}")
	return stale


def _rename_document(action):
	"""ERPNext 自带的改名、合并（``frappe.rename_doc``），全站指向它的链接栏（含已提交单据的明细、批次包明细）一次改掉。

	为什么（#4590、#4589）：已出库开单的批号写错，原来只能撤销售单、改发货单和入库单再重开，
	负库存、已提交销售单都会拦下，还要重排应收和挂接；改名只换名字，数量、金额、凭证都不动。
	不传 force：单据自己的 ``allow_rename`` 不开就不改，重名、原单不在、写权限都由 ERPNext 自己核。
	批次的两道防线（老式流水还写着原批号、批次合并）放在批次改名钩子里，页面上原生改名也走它
	（``stock_batch_rules.guard_batch_rename``）；货品不在这里合并（合并要后台重算库存，ERPNext 自己提示要等几小时）。
	改完同一事务回读：新名在、原名没了、哪里都不再指着原名；批次另核批次包明细条数和结存没变。对不上整笔撤回。
	"""
	from frappe.model.rename_doc import rename_doc

	doctype, old, new = action.get("doctype"), action.get("name"), action.get("new_name")
	merge = bool(action.get("merge"))
	if not doctype or not old or not new or old == new:
		frappe.throw("改名要写明单据类型、原名和新名，且新名和原名不同")
	if merge and doctype == "Item":
		frappe.throw("货品不在这里合并：合并要后台重算库存，请在 ERPNext 货品页办")
	batch = doctype == "Batch"
	if batch:
		entries = frappe.db.count("Serial and Batch Entry", {"batch_no": old})
		qty = flt(frappe.db.get_value("Batch", old, "batch_qty"))
	rename_doc(doctype, old, new, merge=merge, rebuild_search=False, show_alert=False)
	wrong = []
	if not _stored(doctype, new):
		wrong.append(f"新名 {new} 不在")
	if old.lower() != new.lower():  # 只改大小写的，库里按不分大小写比，原名查得到新单，不再核原名
		if frappe.db.exists(doctype, old):
			wrong.append(f"原名 {old} 还在")
		if stale := _stale_link_refs(doctype, old):
			wrong.append("还有地方指着原名：" + "、".join(stale[:10]))
	if batch:
		if (moved := frappe.db.count("Serial and Batch Entry", {"batch_no": new})) != entries:
			wrong.append(f"批次包明细应有 {entries} 条指向新名，实为 {moved} 条")
		if abs(flt(frappe.db.get_value("Batch", new, "batch_qty")) - qty) > 1e-9:
			wrong.append("批次结存变了")
	if wrong:
		frappe.throw("改名回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def _verify(action, created, created_docs):
	"""改完回读：同一事务里重读这张单，逐栏核对要写的值（ERPNext 保存时会自己重算的栏，写进去的不是要的值），
	已提交的单再核本单总账借贷平；对不上就抛错，整个请求回滚。只预览时一样跑，预览就能看到对不上。"""
	name = _resolve(action["name"], created, created_docs)
	doc = frappe.get_doc(action["doctype"], name)
	wrong = []

	def check(row, key, value, where=""):
		current = row.get(key)
		if not _same_field_value(row.meta.get_field(key), current, value):
			field = row.meta.get_field(key)
			label = (field.label if field else "") or key
			wrong.append(f"{where}{label}要 {value}，存成 {'' if current is None else current}")

	for key, value in (action.get("fields") or {}).items():
		check(doc, key, value)
	if (status_not := action.get("status_not")) and doc.get("status") == status_not:
		wrong.append(f"单据状态仍为 {status_not}，未退出关闭/停止态")
	for table, expected_count in (action.get("table_counts") or {}).items():
		actual_count = len(doc.get(table) or ())
		if actual_count != cint(expected_count):
			wrong.append(f"{table} 应有 {cint(expected_count)} 行，实为 {actual_count} 行")
	for item in action.get("rows") or ():
		rows = doc.get(item.get("table")) or []
		index = cint(item.get("index"))
		if not 0 <= index < len(rows):
			wrong.append(f"{item.get('table')} 第 {index + 1} 行不见了")
			continue
		for key, value in (item.get("values") or {}).items():
			check(rows[index], key, value, f"第 {index + 1} 行")
	if (expected_refs := action.get("payment_references")) is not None and doc.doctype == "Payment Entry":
		actual_by_pair = defaultdict(float)
		for row in doc.get("references") or ():
			actual_by_pair[(row.reference_doctype, row.reference_name)] += flt(row.allocated_amount)
		wanted_by_pair = defaultdict(float)
		for row in expected_refs:
			wanted_by_pair[(row["reference_doctype"], row["reference_name"])] += flt(row["allocated_amount"])
		for pair in sorted(set(actual_by_pair) | set(wanted_by_pair)):
			if abs(flt(actual_by_pair.get(pair, 0.0)) - flt(wanted_by_pair.get(pair, 0.0))) >= 0.005:
				wrong.append(
					f"核销 {pair[0]} {pair[1]} 应为 {flt(wanted_by_pair.get(pair, 0.0), 2)}，"
					f"实为 {flt(actual_by_pair.get(pair, 0.0), 2)}"
				)
	if doc.meta.is_submittable and doc.docstatus == 1:
		gap = frappe.db.sql("""select coalesce(sum(debit), 0) - coalesce(sum(credit), 0) from `tabGL Entry`
			where voucher_type = %s and voucher_no = %s and is_cancelled = 0""", (doc.doctype, doc.name))[0][0]
		if abs(flt(gap)) > 0.01:
			wrong.append(f"总账借贷差 {flt(gap, 2)}")
		source_doc = next(
			(item for item in created_docs.values() if item.doctype == doc.doctype and item.name == doc.name),
			None,
		)
		if source_doc is not None and (expected_payments := getattr(source_doc.flags, "expected_payment_allocations", None)):
			wrong.extend(_check_payment_references_restored(doc, expected_payments))
	if wrong:
		frappe.throw("改完回读对不上，整笔撤回、什么都没改：" + "；".join(wrong))


def execute(request: dict) -> dict:
	"""执行器（权限由调用方核）：一串动作一次办完；``preview`` 做完整体回滚；全部已是目标样子就零写入。"""
	actions = request.get("actions") or []
	preview = bool(request.get("preview"))
	if not actions:
		frappe.throw("没有动作")

	files = _decoded_files(request.get("files") or {})
	actions, existing = _pending_actions(actions, files)
	created = {ref: name for ref, (_, name) in existing.items()}
	if not actions:
		return {"status": "already_done", "created": created, "cancelled": [], "set": []}

	created_docs = {ref: frappe.get_doc(doctype, name) for ref, (doctype, name) in existing.items() if name}
	cancelled, changed, suppliers, attached, by_date = [], [], set(), [], []
	deferred_stock_checks = ()
	replaced_invoices = {}
	cancelled_deliveries = set()
	amended_invoices = []
	steps = any(action.get("step") for action in actions)
	if steps:
		_lock_steps(actions)
	for index, action in enumerate(actions):
		op = action.get("op")
		if steps and action.get("expected_modified"):
			action["expected_modified"] = str(frappe.db.get_value(action["doctype"], action["name"], "modified"))
		if op == "office_sync":
			name, new_files, _ = sync_office_record(action, files, write=True, preview=preview)
			created[action["ref"]] = name
			attached += new_files
		elif op == "sync_communication":
			name, new_files, _ = _sync_communication(action, files, write=True, preview=preview)
			created[action["ref"]] = name
			attached += new_files
		elif op == "sync_return_case":
			name, _ = _sync_return_case(action, write=True, preview=preview)
			created[action["key"]] = name
		elif op == "submit":
			values = _resolve(dict(action["doc"], doctype=action["doctype"]), created, created_docs)
			if values.get("doctype") == "Payment Entry" and values.get("paid_amount") is None:
				refs = [row for row in (values.get("references") or []) if flt(row.get("allocated_amount")) > 0]
				total = flt(sum(flt(row["allocated_amount"]) for row in refs), 2)
				if total <= 0:
					continue
				values["references"] = refs
				values["paid_amount"] = values["received_amount"] = total
			bank_side = {"Receive": "paid_to", "Pay": "paid_from"}.get(values.get("payment_type"))
			if values.get("doctype") == "Payment Entry" and bank_side and not values.get(bank_side):
				# 没给银行侧账户（如出货现结）：按付款方式、付款主体取账户，和收付款写口同一处认法（#3924：现金曾被写死记进银行）。
				# ERPNext 服务端不按付款方式补这个账户（只在网页表单脚本里补），所以在这里补。
				from bizhub_erp.money_common import _bank_side
				values.update(_bank_side(values.get("company"), values.get("mode_of_payment"),
					receive=values.get("payment_type") == "Receive", entity=values.get("payer_entity")))
			doc = frappe.get_doc(values)
			doc.bizhub_source_key = _fresh_key(doc.doctype, doc.get("bizhub_source_key"))
			repack = action.get("repack_output_grams")
			if repack is not None:
				finished = _manual_repack_outputs(doc, repack)
			if doc.doctype == "Purchase Receipt" and action.get("copy_receipt_bundles"):
				_copy_receipt_bundles(doc)
			if doc.doctype == "Delivery Note" and doc.get("is_return") and doc.get("return_against"):
				frappe.db.get_value("Delivery Note", doc.return_against, "name", for_update=True)
			_prepare_voucher(doc)
			doc.insert()
			if repack is not None:
				loss_value = _allocate_repack_cost(doc, finished, repack)
			if preview and doc.doctype == "Stock Reconciliation" and len(doc.items) > 100:
				# Native background submission locks the document outside the DB transaction.
				doc.check_permission("submit")
			else:
				doc.submit()
			if deferred_stock_checks:
				_validate_stock_revision(deferred_stock_checks)
				deferred_stock_checks = ()
			if repack is not None:
				_verify_repack_cost(doc, loss_value)
			ref = action.get("ref") or doc.bizhub_source_key
			created[ref] = doc.name
			created_docs[ref] = doc
			suppliers.add(doc.get("supplier") or doc.get("party") or "")
			if not preview:
				attached += _attach(doc.doctype, doc.name, action.get("attachments"), files)
		elif op == "cancel":
			expected = action.get("expected_modified")
			doc = frappe.get_doc(action["doctype"], action["name"], for_update=True)
			# 草稿单据尚未提交，不能走作废并假报成功（所有者 2026-12-10 拍板，#4127）。
			if int(doc.docstatus or 0) == 0:
				frappe.throw("草稿单据尚未提交，不能执行作废")
			if action.get("require_active") and doc.docstatus != 1:
				frappe.throw("原单已不再有效，请重新预览")
			if doc.docstatus == 1:
				if expected and str(doc.modified) != str(expected):
					frappe.throw("单据已变化，请重新预览")
				next_action = actions[index + 1] if index + 1 < len(actions) else {}
				replacing_sales_invoice = doc.doctype == "Sales Invoice" and "replacement_invoice_ref" in action
				if replacing_sales_invoice:
					replaced_invoices[doc.name] = action["replacement_invoice_ref"]
				if doc.doctype == "Delivery Note":
					cancelled_deliveries.add(doc.name)
				deferred_stock_checks = _stock_revision_checks(doc, next_action)
				if replacing_sales_invoice:
					with _allowing_vat_invoice_replacement(doc.doctype, doc.name):
						_cancel_for_revision(doc, deferred_stock_checks)
				else:
					_cancel_for_revision(doc, deferred_stock_checks)
			cancelled.append(doc.name)
			suppliers.add(doc.get("supplier") or doc.get("party") or "")
		elif op == "fill_waybill":
			if _fill_waybill(action):
				changed.append(action["name"])
		elif op == "set":
			stock_remarks = action["doctype"] == "Stock Entry" and set(action["values"]) == {"bizhub_correction_remarks"}
			item_price = action["doctype"] == "Item Price"
			expected = action.get("expected_modified") if stock_remarks or item_price or action["doctype"] == "Workstation" else None
			doc = frappe.get_doc(action["doctype"], action["name"], for_update=True) if expected else (
				frappe.get_doc(action["doctype"], action["name"]))
			if stock_remarks and doc.docstatus != 1:
				frappe.throw("库存凭证已变化，请重新预览")
			if expected:
				if doc.doctype == "Workstation" and doc.get("disabled"):
					frappe.throw("工作站已停用，请重新预览")
				if all(_same_field_value(doc.meta.get_field(key), doc.get(key), value)
						for key, value in action["values"].items()):
					continue
				if str(doc.modified) != str(expected):
					frappe.throw("工作站已变化，请重新预览" if doc.doctype == "Workstation" else "单据已变化，请重新预览")
			for key, value in action["values"].items():
				doc.set(key, value)
			doc.save()
			changed.append(doc.name)
		elif op == "ensure":
			doctype = action["doctype"]
			if doctype == "Item Price":
				# 同一价目表的创建串行，等前一笔提交后再按原生身份查一次。
				frappe.db.get_value("Price List", action["doc"]["price_list"], "name", for_update=True)
				found = frappe.db.get_value(doctype, action["name"], "name", for_update=True)
			else:
				found = frappe.db.exists(doctype, action["name"])
			if not found:
				master_apply.guard_unnumbered_ensure(action)
				frappe.get_doc(dict(action["doc"], doctype=action["doctype"])).insert()
		elif op in master_apply.MASTER_OPS:
			master_apply.run(action, created, created_docs)
		elif op in ORDER_OPS:
			_sales_order_action(action, created, execute=True)
			changed.append(_resolve(action["name"], created, created_docs))
		elif op == "remind":
			_remind(action, created, created_docs, execute=True)
		elif op == "sync_todos":
			_sync_todos(action, execute=True)
		elif op == "resolve_todo":
			_resolve_todo(action, execute=True)
		elif op == "attach":
			if not frappe.db.exists(action["doctype"], action["name"]):
				frappe.throw("要补挂附件的单不存在 " + str(action["name"]))
			if "source_key" in action:
				if not preview and (file_name := _attach_by_source(action, files, execute=True)):
					attached.append(file_name)
			elif not preview:
				attached += _attach(action["doctype"], action["name"], action.get("attachments"), files,
					frozen_source=action.get("frozen_file_source"))
		elif op in LINK_OPS:
			_link_action(action, created, created_docs, execute=True)
			changed.append(_resolve(action["name"], created, created_docs))
		elif op == "allocate_by_date":
			by_date += _allocate_by_date(action, created, created_docs, execute=True)
		elif op == "invoice_from":
			doc = _invoice_from(action, created, created_docs)
			created[action.get("ref") or doc.bizhub_source_key] = doc.name
			created_docs[action.get("ref") or doc.bizhub_source_key] = doc
			if not preview:
				attached += _attach(doc.doctype, doc.name, action.get("attachments"), files)
		elif op == "vat_allocations":
			_vat_allocations(_resolve(action, created, created_docs), execute=True)
			changed.append(action["name"])
		elif op == "vat_face_lines":
			_vat_face_lines(_resolve(action, created, created_docs), execute=True)
			changed.append(action["name"])
		elif op == "vat_mode":
			_vat_mode(_resolve(action, created, created_docs), execute=True)
			changed.append(action["name"])
		elif op == "comment":
			_comment(action, created, created_docs, execute=True)
		elif op == "confirm_separate_delivery":
			from bizhub_erp.stock_attention import submit_separate_delivery

			if submit_separate_delivery(action):
				changed.append(action["name"])
		elif op == "delivery_deduction":
			if not _delivery_deduction(action, execute=True):
				changed.append(action["name"])
		elif op == "link_order_lines":
			if not _link_order_lines(action, execute=True):
				changed.append(action["name"])
		elif op == "revise":
			original, doc = _revise(action, cancelled=cancelled)
			cancelled.append(original.name)
			created[action.get("ref") or "amended"] = doc.name
			created_docs[action.get("ref") or "amended"] = doc
		elif op == "edit":
			changed.append(_edit(action).name)
		elif op == "submit_draft":
			changed.append(_submit_draft(action).name)
		elif op == "create":
			doc = _create(action, created, created_docs)
			created[action.get("ref") or "created"] = doc.name
			created_docs[action.get("ref") or "created"] = doc
		elif op == "rename":
			_rename_document(action)
			changed.append(action["new_name"])
		elif op == "files":
			_link_files(action)
			changed.append(action["name"])
		elif op == "offset":
			_offset(action)
			changed += [action["voucher_no"], action["invoice_no"]]
		elif op == "split_batch":
			_split_batch(action)
			created[action.get("ref") or "split"] = action["new_batch_id"]
		elif op == "verify":
			_verify(action, created, created_docs)
		elif op == "amend":
			doc = _amend(action, created, created_docs, cancelled)
			if doc.doctype in ("Purchase Invoice", "Sales Invoice"):
				amended_invoices.append(doc)
			ref = action.get("ref") or doc.bizhub_source_key
			created[ref] = doc.name
			created_docs[ref] = doc
			if not preview and doc.doctype in PURCHASE_RECEIPT_LINKS:
				attached += _attach(doc.doctype, doc.name, action.get("attachments"), files)

	for old_name, ref in replaced_invoices.items():
		_move_invoice_allocations("Sales Invoice", old_name, created_docs.get(ref), cancelled_deliveries)
	for doc in amended_invoices:
		_check_invoice_capacity(doc)

	result = {"status": "preview" if preview else "applied", "created": created, "cancelled": cancelled,
		"set": changed, "attached": attached, "payable": _supplier_payable(suppliers),
		**({"auto_allocated": by_date} if by_date else {})}
	if preview:
		# 只预览：全做一遍算出结果，然后整体回滚，库里什么都不留
		frappe.db.rollback()
	return result


def _prepare_voucher(doc):
	if doc.doctype == "Sales Invoice" and cint(doc.get("is_return")) and not cint(doc.get("update_stock")):
		# A physical return delivery has its own billing progress.
		deliveries = {row.delivery_note for row in doc.items if row.get("delivery_note")}
		if not deliveries or not frappe.db.exists("Delivery Note", {"name": ["in", sorted(deliveries)], "is_return": 1}):
			doc.update_billed_amount_in_delivery_note = 0
			for row in doc.items:
				if row.get("dn_detail") and not row.get("sales_invoice_item"):
					matches = frappe.get_all("Sales Invoice Item", filters={"parent": doc.return_against,
						"dn_detail": row.dn_detail}, pluck="name", limit=2) if doc.return_against else []
					if len(matches) != 1:
						frappe.throw("请在原销售单中选定商业扣重对应的销售行")
					row.sales_invoice_item = matches[0]
				row.delivery_note = row.dn_detail = None


def _submit_revision(doc):
	_insert_amended(doc)
	doc.submit()
	if doc.doctype not in ("Sales Invoice", "Purchase Invoice"):
		return
	_move_invoice_allocations(doc.doctype, doc.amended_from, doc)


def _invoice_allocations(doctype, name):
	return frappe.db.get_values("VAT Invoice Allocation", {"parenttype": "VAT Invoice",
		"parentfield": "allocations", "docstatus": 1, "reference_doctype": doctype,
		"reference_name": name}, ["parent", "allocated_amount"], for_update=True)


def _check_invoice_capacity(doc, transferring=()):
	amounts = (*transferring, *_invoice_allocations(doc.doctype, doc.name))
	if flt(abs(sum(flt(value) for _, value in amounts)), 2) > flt(abs(doc.grand_total), 2):
		frappe.throw("增值税发票匹配金额超过新单金额，请先在对应税票调整分配")


def _move_invoice_allocations(doctype, old_name, target, cancelled_deliveries=None):
	from bizhub_erp.bizhub_erp.doctype.vat_invoice.vat_invoice import invoice_replacement

	rows = _invoice_allocations(doctype, old_name)
	if not rows:
		return
	if cancelled_deliveries is not None:
		old_sources = set(frappe.db.get_values("Sales Invoice Item", {"parent": old_name},
			"delivery_note", pluck=True, for_update=True))
		if not old_sources or not old_sources.issubset(cancelled_deliveries):
			target = None
	if not target or target.doctype != doctype or target.docstatus != 1 or target.get("bizhub_no_vat_invoice"):
		frappe.throw(f"{old_name} 已有增值税发票匹配记录，请先在对应税票调整分配后再办理拆单更正")
	_check_invoice_capacity(target, rows)
	for name in sorted({parent for parent, _ in rows}):
		vat = frappe.get_doc("VAT Invoice", name, for_update=True)
		for row in vat.allocations:
			if row.reference_doctype == doctype and row.reference_name == old_name:
				row.reference_name = target.name
		token = invoice_replacement.set((doctype, old_name, target.name))
		try:
			vat.save()
		finally:
			invoice_replacement.reset(token)


def _cancel_for_revision(doc, checks):
	if not checks:
		doc.cancel()
		return
	# Only the original voucher's reversal can cross the temporary stock gap.
	post_stock = doc.update_stock_ledger
	doc.update_stock_ledger = partial(post_stock, allow_negative_stock=True)
	try:
		doc.cancel()
	finally:
		doc.update_stock_ledger = post_stock


def _repack_input_keys(rows):
	from erpnext.stock.utils import get_serial_nos_data

	keys = set()
	for row in rows:
		item, source = row.get("item_code"), row.get("s_warehouse")
		if bundle := row.get("serial_and_batch_bundle"):
			entries = frappe.get_all("Serial and Batch Entry", filters={"parent": bundle}, fields=["batch_no", "serial_no"])
			if not entries:
				return None
			keys.update((item, source, entry.batch_no or "", entry.serial_no or "") for entry in entries)
		else:
			keys.update((item, source, row.get("batch_no") or "", serial)
				for serial in get_serial_nos_data(row.get("serial_no")) or [""])
	return keys


def _stock_revision_checks(original, action):
	"""Defer only the receiving legs of one in-place, untracked stock amendment."""
	if (original.doctype != "Stock Entry" or original.purpose not in ("Material Receipt", "Material Transfer", "Repack")
			or action.get("op") != "submit" or action.get("doctype") != original.doctype):
		return ()
	replacement = action["doc"]
	if (replacement.get("amended_from") != original.name or not replacement.get("set_posting_time")
			or not replacement.get("posting_date") or not replacement.get("posting_time")
			or replacement.get("company") != original.company
			or replacement.get("stock_entry_type") != original.stock_entry_type
			or (replacement.get("purpose") or original.purpose) != original.purpose):
		return ()

	from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
	from erpnext.stock.stock_ledger import is_negative_stock_allowed
	from erpnext.stock.utils import get_combine_datetime

	posting = get_combine_datetime(original.posting_date, original.posting_time)
	if posting != get_combine_datetime(replacement.get("posting_date"), replacement.get("posting_time")):
		return ()

	before = original.items
	after = replacement.get("items") or ()
	if any(not (row.get("item_code") and (row.get("s_warehouse") or row.get("t_warehouse")))
			for row in (*before, *after)) or any(
			not (0 < flt(row.get("qty")) and 0 < flt(row.get("conversion_factor") or 1)) for row in after):
		return ()
	if original.purpose == "Repack":
		if (any(row.get("s_warehouse") and row.get("t_warehouse") for row in (*before, *after))
				or any(not 0 < flt(row.get("transfer_qty")) for row in before)):
			return ()
		before_inputs = _repack_input_keys(row for row in before if row.get("s_warehouse"))
		if before_inputs is None or before_inputs != _repack_input_keys(row for row in after if row.get("s_warehouse")):
			return ()
		before = [row for row in before if row.get("t_warehouse")]
		after = [row for row in after if row.get("t_warehouse")]

	def routes(rows):
		return {(row.get("item_code"), row.get("s_warehouse") or "", row.get("t_warehouse")) for row in rows}

	before_routes = routes(before)
	if not before_routes or before_routes != routes(after) or any(not target for _, _, target in before_routes):
		return ()
	if any(dimension.validate_negative_stock for dimension in get_inventory_dimensions()):
		return ()
	for item in {item for item, _, _ in before_routes}:
		tracking = frappe.get_cached_value("Item", item, ["has_serial_no", "has_batch_no"])
		if not tracking or any(tracking) or is_negative_stock_allowed(item_code=item):
			return ()
	receipts = defaultdict(float)
	for row in before:
		receipts[row.get("item_code"), row.get("t_warehouse")] += flt(row.get("transfer_qty"))
	return tuple(frappe._dict(item_code=item, warehouse=target, voucher_type=original.doctype,
		voucher_no=original.name, posting_datetime=posting, actual_qty=-qty, is_cancelled=1)
		for (item, target), qty in receipts.items())


def _validate_stock_revision(checks):
	# Submitting the replacement checks its outgoing legs. ERPNext does not scan
	# later balances for an incoming leg, so replay the cancelled receipt checks now.
	from erpnext.stock.stock_ledger import validate_negative_qty_in_future_sle

	for args in checks:
		args.reserved_stock = frappe.db.get_value("Bin", {"item_code": args.item_code, "warehouse": args.warehouse},
			"reserved_stock")
		validate_negative_qty_in_future_sle(args)


def _frozen_source_key(key) -> bool:
	# 历史整库导入只写本次搬迁计划里的单据：opening: 开头的，或搬迁命令登记进本次计划的其他来源键。
	key = str(key or "")
	planned = getattr(getattr(frappe, "flags", None), "bizhub_frozen_planned_keys", None) or ()
	return key.startswith("opening:") or key in planned


def validate_stock_entry_opening(doc, method=None):
	"""耗材库存单提交前核对：耗材要已开账，登记时间要晚于开账起点。

	Consumables vouchers post after the site's stock opening (the native stock ledger start).
	"""
	if _is_frozen_migration(doc):
		# The incoming vouchers are themselves the history preceding the cutover.
		return
	profile = frappe.conf.get("bizhub_profile_pack") or {}
	config = profile.get("consumables") or {}
	if doc.stock_entry_type not in config.get("stockEntryTypes", ()):
		return
	# 账本按期初开账：起点是站点库存设置里的“原生库存账起点”（整库搬迁按它写了期初），不再另认一张起算盘点单。
	opening = master_apply.native_history_from()
	if not opening:
		frappe.throw("耗材尚未开账，本次登记不进新账。", BusinessRuleRejected)
	if get_datetime(f"{getdate(doc.posting_date)} {get_time(doc.posting_time)}") <= get_datetime(opening):
		frappe.throw("登记时间早于或等于耗材起算时刻，本次登记不进新账。", BusinessRuleRejected)


def _is_frozen_migration(doc=None):
	flags = getattr(frappe, "flags", None)
	if not (getattr(flags, "in_import", False) and getattr(flags, "bizhub_frozen_migration", False)):
		return False
	return doc is None or _frozen_source_key(getattr(doc, "bizhub_source_key", ""))


def _require_frozen_migration():
	# Never accepts an import flag or a draft insert from the HTTP payload.
	if not _is_frozen_migration():
		frappe.throw("历史整库导入只允许本机测试站的搬迁命令", frappe.PermissionError)


def _manual_repack_outputs(doc, grams):
	finished = [row for row in doc.items if row.t_warehouse and not row.s_warehouse and row.is_finished_item]
	if (doc.doctype != "Stock Entry" or doc.stock_entry_type != "Repack"
			or not finished or len(finished) != len(grams)
			or any(not isfinite(flt(weight)) or flt(weight) <= 0 for weight in grams)):
		frappe.throw("按重重装每个成品都需要可用的重量")
	for row in finished:
		# ERPNext validates the manual flag on insert. Rates come from the native draft's
		# outgoing amounts below, before any stock or accounting entries are posted.
		row.set_basic_rate_manually = 1
		row.basic_rate = 0
	return finished


def _allocate_repack_cost(doc, finished, grams):
	"""Spread the native outgoing cost across all grams, including the process loss."""
	weights = [Decimal(str(weight)) for weight in grams]
	loss = Decimal(str(doc.process_loss_qty or 0))
	output_weight = sum(weights)
	places = finished[0].precision("basic_amount")
	outgoing = Decimal(str(flt(doc.total_outgoing_value, places)))
	loss_value = Decimal(str(flt(outgoing * loss / (output_weight + loss), places)))
	output_value = outgoing - loss_value
	weight_so_far = assigned = Decimal(0)
	for row, weight in zip(finished, weights, strict=True):
		weight_so_far += weight
		# Round cumulative shares so the sum of native row amounts stays exact.
		through_row = Decimal(str(flt(output_value * weight_so_far / output_weight, places)))
		row.basic_rate = float((through_row - assigned) / Decimal(str(row.transfer_qty)))
		assigned = through_row
	return loss_value


def _verify_repack_cost(doc, loss_value):
	doc.reload()
	places = doc.precision("value_difference")
	if flt(-doc.value_difference, places) != flt(loss_value, places):
		frappe.throw("按重重装入账价值与工艺损耗金额不一致，请核对投入批次的估价")


def _lock_todo_keys():
	# There is no task row to lock on the first write.
	frappe.db.get_value("DocType", "ToDo", "name", for_update=True)


def _sync_todos(action: dict, *, execute: bool = False) -> bool:
	"""Project one open native task per business key, retaining closed history."""
	from bizhub_erp.api import active_role_recipients

	scope, roles, items = action.get("scope"), action.get("roles", action.get("role")), action.get("items")
	if isinstance(roles, str):
		roles = [roles]
	if not isinstance(scope, str) or not scope.strip() or ":" in scope:
		frappe.throw("待办范围不能为空或包含冒号")
	if not isinstance(roles, list) or any(not isinstance(role, str) or not role.strip() for role in roles) or not isinstance(items, list):
		frappe.throw("同步待办必须明确填写角色和待办列表")
	prefix = f"{scope}:"
	key_prefix = action.get("key_prefix", prefix)
	if not isinstance(key_prefix, str) or not key_prefix.startswith(prefix) or not key_prefix.endswith(":"):
		frappe.throw("待办编号前缀须属于本次范围且以冒号结尾")
	priority = action.get("priority", "Medium")
	if priority not in ("Low", "Medium", "High"):
		frappe.throw("待办优先级须为低、中或高")
	keys = action.get("keys")
	if keys is not None and (not isinstance(keys, list) or not keys or any(
			not isinstance(key, str) or not key.startswith(key_prefix) or key == key_prefix for key in keys)):
		frappe.throw("定向同步须填写本次范围内的待办编号")
	alert_keys = action.get("alert_keys", [])
	if not isinstance(alert_keys, list) or any(not isinstance(key, str) or key not in (keys or []) for key in alert_keys):
		frappe.throw("提醒编号须在本次定向同步范围内")
	reopen_closed = action.get("reopen_closed", True)
	if not isinstance(reopen_closed, bool):
		frappe.throw("是否重开已关闭待办须为是或否")
	entries, cancellations = {}, {}
	for item in items:
		if not isinstance(item, dict):
			frappe.throw("待办条目须包含编号和说明")
		key, description = item.get("key"), item.get("description")
		if not isinstance(key, str) or not key.startswith(key_prefix) or key == key_prefix or key in entries:
			frappe.throw("待办编号必须带本次范围前缀，且不能重复")
		if not isinstance(description, str) or not description.strip():
			frappe.throw("待办必须填写说明")
		reference_type, reference_name = item.get("reference_doctype") or None, item.get("reference_name") or None
		if bool(reference_type) != bool(reference_name):
			frappe.throw("待办关联单据须同时填写类型和单号")
		status = item.get("status", "Open")
		if status not in ("Open", "Closed", "Cancelled"):
			frappe.throw("同步待办状态须为打开、关闭或作废")
		description = sanitize_html(description, linkify=True)
		item_priority = item.get("priority", priority)
		if item_priority not in ("Low", "Medium", "High"):
			frappe.throw("待办优先级须为低、中或高")
		if status == "Cancelled":
			previous = item.get("previous_description")
			if not isinstance(previous, str) or not previous.strip():
				frappe.throw("作废待办须提供确认过的原说明")
			cancellations[key] = (description, sanitize_html(previous, linkify=True))
		entries[key] = {"description": description, "reference_type": reference_type,
			"reference_name": reference_name, "priority": item_priority, "status": status}
		if item.get("date"):
			entries[key]["date"] = getdate(item["date"])
	if keys is not None and entries.keys() - set(keys):
		frappe.throw("待办条目超出本次定向同步范围")
	# 保留原有单据范围限制，空角色、空列表不能被当成整批结案。
	if not roles and (not keys or len(keys) != 1 or len(entries) != 1 or not entries[keys[0]]["reference_type"]):
		frappe.throw("无角色的结案须指定一个编号和关联单据")
	_lock_todo_keys()
	# 空角色不能产生无人接手的新待办，单纯结案不依赖角色仍有成员。
	recipients = active_role_recipients(roles, required=any(v["status"] == "Open" for v in entries.values()))
	pattern = key_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
	fields = ["name", "bizhub_todo_key", "allocated_to", "description", "reference_type", "reference_name", "priority", "status", "modified",
		"creation", "bizhub_attention_since", "bizhub_watch_reason", "date"]
	key_filter = ["in", keys] if keys is not None else ["like", pattern]
	rows = frappe.db.get_values("ToDo", {"bizhub_todo_key": key_filter, "status": "Open"},
		fields, as_dict=True, for_update=True, order_by="creation asc, name asc")
	open_events = {}
	watch_reasons = {}
	assigned = {}
	preferred = action.get("preferred_recipient")
	for row in rows:
		key = row.bizhub_todo_key
		if not row.allocated_to:
			# 历史空归属留给管理员核查，不能自动转派、关闭或另建一份。
			if key in entries:
				frappe.throw("该编号已有未分派的历史待办，请先人工核查")
			continue
		user = row.allocated_to
		# Prefer the owner's existing copy, then the first eligible one, then the oldest.
		if (key not in assigned or (user == preferred and preferred)
				or (assigned[key] not in recipients and user in recipients)):
			assigned[key] = user
		event = row.get("bizhub_attention_since") or row.get("creation")
		if event and (key not in open_events or event < open_events[key]):
			open_events[key] = event
		if row.get("bizhub_watch_reason"):
			watch_reasons[key] = row.bizhub_watch_reason
	default_recipient = preferred if preferred in recipients else next(iter(recipients), None)
	desired = {(key, assigned.get(key, default_recipient)): values for key, values in entries.items()
		if values["status"] != "Cancelled"}
	event_time = now_datetime() if execute else None
	changed = False
	for row in rows:
		if not row.allocated_to or not row.bizhub_todo_key.startswith(key_prefix) or (keys is not None and row.bizhub_todo_key not in keys):
			continue
		if row.bizhub_todo_key in cancellations:
			frappe.throw("待办已打开，请重新预览")
		values = desired.pop((row.bizhub_todo_key, row.allocated_to or None), None)
		if values is None:
			values = {"status": "Closed"}
		else:
			values = {**values, "bizhub_attention_since": open_events.get(row.bizhub_todo_key),
				"bizhub_watch_reason": watch_reasons.get(row.bizhub_todo_key)}
			# 值班台问人和收到答复都沿用这一张，换收件人时不再重建一份。
			if (row.allocated_to or None) not in recipients and values["status"] == "Open":
				values["allocated_to"] = default_recipient
		if all((row.get(field) or None) == value for field, value in values.items()):
			continue
		changed = True
		if execute:
			doc = frappe.get_doc("ToDo", row.name, for_update=True)
			doc.update(values)
			doc.save(ignore_permissions=True)
			if (row.reference_type or None, row.reference_name or None) != (
					doc.reference_type or None, doc.reference_name or None):
				doc.get_doc_before_save().update_in_reference()
	closed_descriptions = {key: values["description"] for key, values in desired.items() if values["status"] == "Closed"}
	history_keys = sorted({key for key, _ in closed_descriptions} | cancellations.keys())
	if history_keys:
		history = frappe.db.get_values("ToDo", {"bizhub_todo_key": ["in", history_keys],
			"status": ["in", ["Closed", "Cancelled"]]},
			fields, as_dict=True, for_update=True)
		for row in history:
			business_key = row.bizhub_todo_key
			if not row.allocated_to:
				if business_key in cancellations:
					frappe.throw("历史未分派待办须先人工核查")
				desired.pop((business_key, default_recipient), None)
				continue
			key = (business_key, row.allocated_to)
			if business_key in cancellations:
				description, previous = cancellations[business_key]
				if row.description not in (description, previous):
					frappe.throw("待办原说明已变化，请重新预览")
				status = "Cancelled"
			elif row.status == "Closed":
				description = closed_descriptions.get(key)
				if description is not None:
					desired.pop(key, None)
				status = "Closed"
			else:
				continue
			if description is None:
				continue
			if row.description != description or row.status != status:
				changed = True
				if execute:
					doc = frappe.get_doc("ToDo", row.name, for_update=True)
					doc.description = description
					doc.status = status
					doc.save(ignore_permissions=True)
	if keys is not None and desired:
		reopen_after = action.get("reopen_after", {})
		closed = frappe.db.get_values("ToDo", {
			"bizhub_todo_key": ["in", sorted({key for key, _ in desired})], "status": "Closed",
		}, fields, as_dict=True, for_update=True, order_by="modified desc, name desc")
		latest_closure = {}
		for row in closed:
			latest_closure.setdefault(row.bizhub_todo_key, row.get("modified"))

		def may_open(key):
			if reopen_closed or key not in latest_closure:
				return True
			event_date, closed_at = reopen_after.get(key), latest_closure[key]
			if not event_date or not closed_at:
				return False
			event_text = str(event_date).strip()
			# #4170：完整时间戳（如收付款单 modified）按微秒比对，避免同日撤回对账后漏重开；
			# 10 位纯日期（posting_date）仍严格按 > 比对，确保同日人工关闭的普通关注不误重开。
			if len(event_text) > 10:
				event_dt, closed_dt = get_datetime(event_text), get_datetime(closed_at)
				if (event_dt.tzinfo is None) != (closed_dt.tzinfo is None):
					event_dt, closed_dt = event_dt.replace(tzinfo=None), closed_dt.replace(tzinfo=None)
				return bool(event_dt > closed_dt)
			return bool(date.fromisoformat(event_text) > getdate(str(closed_at)[:10]))

		for row in closed:
			key = (row.bizhub_todo_key, row.allocated_to or default_recipient)
			values = desired.get(key)
			if not values or values["status"] != "Open":
				continue
			desired.pop(key)
			if not may_open(row.bizhub_todo_key):
				continue
			if not row.allocated_to:
				frappe.throw("该编号已有未分派的历史待办，请先人工核查")
			changed = True
			if execute:
				doc = frappe.get_doc("ToDo", row.name, for_update=True)
				doc.update(values)
				doc.bizhub_attention_since = open_events.get(row.bizhub_todo_key, event_time)
				doc.bizhub_watch_reason = watch_reasons.get(row.bizhub_todo_key)
				doc.save(ignore_permissions=True)
				if row.bizhub_todo_key in alert_keys and row.allocated_to and row.bizhub_todo_key not in watch_reasons:
					_alert_for_todo(row.allocated_to, values)
		# A recipient change must not create another open copy of a closed event.
		if action.get("reopen_after") is not None:
			desired = {key: values for key, values in desired.items()
				if values["status"] != "Open" or may_open(key[0])}
	if any(not user for _, user in desired):
		frappe.throw("新增待办必须有启用的经办人")
	if execute:
		for (key, user), values in desired.items():
			frappe.get_doc(dict(values, doctype="ToDo", bizhub_todo_key=key, allocated_to=user,
				bizhub_attention_since=open_events.get(key, event_time),
				bizhub_watch_reason=watch_reasons.get(key))).insert(ignore_permissions=True)
			if key in alert_keys and user and key not in watch_reasons and values["status"] == "Open":
				_alert_for_todo(user, values)
	return not changed and not desired


_RETURN_CASE_KEY = re.compile(r"sales-return-case:[1-9][0-9]*")
_RETURN_FIELDS = {"bizhub_return_" + key for key in (
	"case_no", "customer_name", "po_number", "shipment_num", "waybill_no", "lifecycle_status",
	"physical_return_mode", "inventory_status", "financial_status", "claimed_weight_g",
	"actual_received_weight_g", "original_shipped_weight_g", "items",
)}
_RETURN_ITEM_FIELDS = {
	"item_index", "crystal_id", "item_name", "spec", "original_delivery", "original_delivery_item",
	"original_line_key", "original_weight_g", "claimed_weight_g", "actual_weight_g", "source_key",
}


def _sync_return_case(action, *, write=False, preview=False):
	"""Save one numbered case and its timeline entry in the same transaction."""
	from bizhub_erp.master_apply import native_history_from

	if not native_history_from():
		frappe.throw("退货待办写入口仅用于全量历史站")
	key, values = action["key"], action["doc"]
	receipt = action.get("receipt") or ""
	note = action.get("note") or ""
	if (not _RETURN_CASE_KEY.fullmatch(key) or not values.keys() <= _RETURN_FIELDS | {"bizhub_source_key"}
			or not re.fullmatch(r"[a-f0-9]{64}", receipt) or not note
			or not values.get("bizhub_return_case_no")):
		frappe.throw("退货待办编号、退货栏或处理记录不完整")
	_lock_todo_keys()
	names = frappe.db.get_values("ToDo", {"bizhub_todo_key": key}, "name", for_update=True)
	if len(names) > 1:
		frappe.throw("退货待办编号重复，请先核对")
	name = names[0][0] if names else None
	if name and frappe.db.exists("Comment", {
		"reference_doctype": "ToDo", "reference_name": name, "comment_type": "Comment",
		"content": ["like", f"%BizHubReturnReceipt:{receipt}%"],
	}):
		return name, True
	doc = frappe.get_doc("ToDo", name, for_update=True) if name else frappe.new_doc("ToDo")
	expected = action.get("expected_modified")
	if bool(name) != bool(expected) or (name and get_datetime(expected) != get_datetime(doc.modified)):
		frappe.throw("退货案已变化，请重新预览")
	for related_key, version in (action.get("related_versions") or {}).items():
		if related_key == key or not _RETURN_CASE_KEY.fullmatch(related_key) or not version:
			frappe.throw("重复退货案须关联另一张退货待办")
		related = frappe.db.get_values("ToDo", {"bizhub_todo_key": related_key}, "modified", for_update=True)
		if len(related) != 1 or get_datetime(related[0][0]) != get_datetime(version):
			frappe.throw("关联退货案已变化，请重新预览")
	if values.get("bizhub_return_lifecycle_status") not in (
		"reported", "accepted", "in_transit", "received_pending_weigh", "weighed", "closed",
	):
		frappe.throw("退货案状态无效")
	source_markers = action.get("source_markers") or []
	for marker in source_markers:
		if not re.fullmatch(r"[a-f0-9]{64}", marker):
			frappe.throw("退货来源标记无效")
		if frappe.db.exists("Comment", {
			"reference_doctype": "ToDo", "reference_name": ["!=", name or ""],
			"comment_type": "Comment", "content": ["like", f"%BizHubReturnSource:{marker}%"],
		}):
			frappe.throw("这条来源已经挂到另一张退货待办")
	rows = values.get("bizhub_return_items") or []
	indexes = set()
	for row in rows:
		if not row.keys() <= _RETURN_ITEM_FIELDS or row["item_index"] in indexes:
			frappe.throw("退货明细序号或字段无效")
		indexes.add(row["item_index"])
		delivery, line = row.get("original_delivery"), row.get("original_delivery_item")
		origin = {"name": line, "parent": delivery, "parenttype": "Delivery Note"}
		if row.get("original_line_key"):
			origin["bizhub_line_key"] = row["original_line_key"]
		if bool(delivery) != bool(line) or (delivery and not frappe.db.exists("Delivery Note Item", origin)):
			frappe.throw("退货明细的原发货行不属于登记的发货单")
	if not name or values["bizhub_return_lifecycle_status"] != "closed":
		from bizhub_erp.api import active_role_recipients

		if name and not doc.allocated_to:
			frappe.throw("历史未分派退货案须先人工核查")
		if not name or doc.status != "Open":
			# 和销售退货待办共用销售经理角色，重开优先保留原经办人。
			recipients = active_role_recipients(["Sales Manager"])
			if not name or doc.allocated_to not in recipients:
				doc.allocated_to = recipients[0]
	if not write or preview:
		return name, False
	from .native_attention import write_todo_kind
	from .return_claims import follow_up, task_links

	case = frappe._dict({k.removeprefix("bizhub_return_"): v for k, v in values.items()})
	current = [frappe._dict(row) for row in rows]
	doc.bizhub_todo_key = key
	doc.bizhub_source_key = values.get("bizhub_source_key")
	doc.status = "Closed" if case.lifecycle_status == "closed" else "Open"
	def grams(value):
		return f"{value} 克" if value not in (None, "") else "未记"

	quantities = action.get("quantities") or {}
	counted = [quantities[str(row.item_index)] for row in current if str(row.item_index) in quantities]
	kind, reason = follow_up(case.lifecycle_status, case.physical_return_mode, case.inventory_status,
	                         case.financial_status, case.actual_received_weight_g)
	description = "<br>".join(escape(line) for line in (
		f"退货案 {case.case_no}　{case.customer_name or ''}",
		f"退货 {'、'.join(counted)}。" if counted and len(counted) == len(current) else
		f"申报 {grams(case.claimed_weight_g)}，复称 {grams(case.actual_received_weight_g)}。",
		*(f"{row.crystal_id or row.item_name or row.source_key}：退货 {quantities[str(row.item_index)]}。"
		  if str(row.item_index) in quantities else
		  f"{row.crystal_id or row.source_key}：申报 {grams(row.claimed_weight_g)}，复称 {grams(row.actual_weight_g)}。"
		  for row in current),
		*([f"待办事项：{reason}"] if reason else []),
	))
	links = task_links(doc, current, case.waybill_no, action.get("reference"))
	if name and doc.description and doc.description != description + links:
		doc.add_comment("Comment", doc.description)
	doc.description = description + links
	if not name:
		doc.date = action.get("date") or nowdate()
	doc.save(ignore_permissions=True)
	if doc.status == "Open" and not doc.bizhub_watch_reason:
		write_todo_kind(doc, kind)
	markers = "".join(f"<br>BizHubReturnSource:{marker}" for marker in source_markers)
	doc.add_comment("Comment", note + f"<br>BizHubReturnReceipt:{receipt}" + markers)
	return doc.name, False


def _resolve_todo(action, *, execute=False):
	"""Record one decision on every open allocation, under the same ToDo lock.

	调用方只看得到分给自己的那几份副本（ToDo 自带权限按人分），``expected`` 只核对它看到的那几份没变；
	同一来源键下其余人的副本一起处理，不要求调用方列全。

	``watch`` 转为关注（原因记在 ``bizhub_watch_reason``）；``restore`` 清掉关注原因、回到异常（分类标签写“异常”，
	原因有字就记一条评论）——天生默认就是关注的待办也是走它升成异常；但规则本身是“待审”的只清原因、标签仍是“待审”，值班台到期复核走这条路时不会把暂挂的待审改成异常；``close`` 结案。"""
	from bizhub_erp.native_attention import todo_kind, todo_kind_tag, write_todo_kind

	key, outcome = action.get("key"), action.get("outcome")
	note = str(action.get("note") or "").strip()
	expected = action.get("expected")
	if (not isinstance(key, str) or ":" not in key or not isinstance(expected, dict) or not expected
			or outcome not in ("watch", "restore", "close") or (outcome != "restore" and not note)):
		frappe.throw("需要待办编号、原记录版本和处理原因")
	rows = frappe.db.get_values("ToDo", {"bizhub_todo_key": key, "status": "Open"},
		["name", "modified", "bizhub_watch_reason", "_user_tags"], as_dict=True, for_update=True, order_by="name")
	if outcome == "close" and not rows:
		if action.get("require_open"):
			closed = frappe.db.get_values("ToDo", {"bizhub_todo_key": key, "status": "Closed"},
				["name", "description"], as_dict=True, for_update=True)
			closed_by_source = {row.name for row in closed
				if unescape(frappe.utils.strip_html_tags(row.description or "")).rstrip().endswith(f"关闭原因：{note}")}
			if not set(expected) <= closed_by_source:
				frappe.throw("待办已变化，请重新预览")
		return True
	current = {row.name: row.modified for row in rows}
	if not set(expected) <= set(current) or any(
			get_datetime(seen).replace(tzinfo=None) != get_datetime(current[name]).replace(tzinfo=None)
			for name, seen in expected.items()):
		frappe.throw("待办已变化，请重新预览")
	# 整组处理只给看得到这件事的人：列的副本里至少一份是当前账号按自带权限能读的，才连同同一来源键的其余副本一起办。
	if not any(frappe.has_permission("ToDo", "read", doc=name) for name in expected):
		frappe.throw("当前账号看不到这件待办，不能处理")
	watch_reason = note if outcome == "watch" else None

	def decided_kind(row):
		if outcome == "watch":
			return "关注"
		if outcome != "restore":
			return None
		# 规则本身是“待审”的（暂挂时标签可能已被改成“关注”，所以不看当前标签，只看规则默认）恢复成“待审”；其余一律回“异常”。
		return "待审" if todo_kind(key) == "待审" else "异常"

	if outcome != "close" and all((row.bizhub_watch_reason or None) == watch_reason
			and todo_kind_tag(row._user_tags) == decided_kind(row) for row in rows):
		return True
	if execute:
		closed_refs = set()
		for row in rows:
			doc = frappe.get_doc("ToDo", row.name, for_update=True)
			kind = decided_kind(row)
			original_description = doc.description or ""
			if outcome == "close":
				doc.status = "Closed"
				doc.description = original_description + _todo_closure(note)
			else:
				doc.bizhub_watch_reason = watch_reason
			doc.save(ignore_permissions=True)
			if outcome == "close" and doc.reference_type and doc.reference_name and doc.reference_type != "ToDo":
				ref = (doc.reference_type, doc.reference_name)
				# 所有者 12-06 原话：“关闭异常必须写合理理由进备注”。
				# 为什么：只在待办里关掉，事后看原单据不知道为什么放过这条异常。
				if ref not in closed_refs and frappe.db.exists(doc.reference_type, doc.reference_name):
					closed_refs.add(ref)
					title = _todo_close_title(key, original_description)
					_timeline_note(doc.reference_type, doc.reference_name,
						escape(f"异常结案：{title}。理由：{note}", quote=False), execute=True)
			if kind is not None:
				write_todo_kind(doc, kind)
				if outcome == "restore" and kind == "异常" and note:
					_timeline_note("ToDo", row.name, f"转为异常：{escape(note)}", execute=True)
	return False


def _todo_close_title(key: str, description: str) -> str:
	scope, _, rest = key.partition(":")
	code, _, subject = rest.partition(":")
	if subject:
		rules = (((frappe.conf.get("bizhub_profile_pack") or {}).get("nativeAttention") or {}).get(scope) or {}).get("rules") or {}
		label = (rules.get(code) or {}).get("label")
		if label:
			return str(label).strip()
	first_line = re.split(r"<br\s*/?>|\n", description or "", maxsplit=1)[0]
	title = " ".join(unescape(frappe.utils.strip_html_tags(first_line)).split())[:120]
	return title or code or key


def _todo_closure(note):
	return f"<br>关闭原因：{escape(note)}"


def _alert_for_todo(user, values):
	frappe.get_doc({
		"doctype": "Notification Log", "type": "Alert", "for_user": user,
		"from_user": frappe.session.user, "subject": frappe.utils.strip_html_tags(values["description"])[:120],
		"email_content": values["description"],
		"document_type": values["reference_type"], "document_name": values["reference_name"],
	}).insert(ignore_permissions=True)


def _redo_due_date(doc) -> None:
	"""从来源单生成、作废修订出来的应收／应付单：付款计划和到期日都清掉，按这张单自己的记账日期＋付款条件重算。
	来源单（发货单、订单、原单）抄来的到期日是按开单那天算的，记账日期早于今天（补记前几天的出货）时会超出“记账日＋账期”，
	ERPNext 拦“到期日不能晚于…”，整笔记不进（11-19 测试站点回放试出）。"""
	from erpnext.accounts.party import get_due_date

	doc.set("payment_schedule", [])
	if doc.doctype == "Sales Invoice":
		party_type, party, bill_date = "Customer", doc.get("customer"), None
	else:
		party_type, party, bill_date = "Supplier", doc.get("supplier"), doc.get("bill_date")
	doc.due_date = get_due_date(doc.get("posting_date") or frappe.utils.today(), party_type, party, doc.get("company"),
		bill_date=bill_date, template_name=doc.get("payment_terms_template")) if party else None


def _pending_actions(actions: list, files: dict) -> tuple[list, dict]:
	"""逐项保留还需执行的动作，并给后续动作提供已办单据的引用。"""
	# 同一次更正里要作废的原单（含 cancel、amend 及通用修订 revise），即使占着同一个来源键，在预览与动作审计判重时也不能当作修订后的有效单据。
	retiring = {(action["doctype"], action["name"]) for action in actions if action.get("op") in ("cancel", "amend", "revise")}
	pending, existing, refs, links, comments, verifies = {}, {}, {}, {}, {}, {}
	# 同一请求里前面要改的主档子表（同一张档、同一张子表）：后面的子表动作按前面改完的样子办，不按请求前的样子判“已办过”
	# （改名再改回：前一步删掉的那一行和后一步要加的写法同一个归一写法，按请求前判会把要加的那一行当成已有而跳过）。
	changing_rows = set()
	for index, action in enumerate(actions):
		op = action.get("op")
		if op == "office_sync":
			name, _, _ = sync_office_record(action, files)
			same = name is not None
			if same:
				# 和别的动作一样存“单据类型＋单号”；单号为空表示这一条本来就不该有单（如得力没出结果又没打卡的考勤）。
				existing[action["ref"]] = (action["doctype"], name)
		elif op == "sync_communication":
			name, _, same = _sync_communication(action, files)
			if same:
				existing[action["ref"]] = ("Communication", name)
		elif op == "sync_return_case":
			name, same = _sync_return_case(action)
			if same:
				existing[action["key"]] = ("ToDo", name)
		elif op in ("submit", *INVOICE_OPS):
			key = (action.get("doc") or {}).get("bizhub_source_key")
			if not key:
				frappe.throw("要建的单必须带来源键")
			doctype = _invoice_doctype(action) if op == "invoice_from" else action["doctype"]
			name = _active_by_key(doctype, key)
			same = name and (doctype, name) not in retiring and not (op == "amend" and doctype in PURCHASE_RECEIPT_LINKS and
					frappe.db.get_value(doctype, action["name"], "docstatus") != 2)
			if same:
				ref = action.get("ref") or key
				refs[ref] = name
				existing[ref] = (doctype, name)
		elif op == "cancel":
			same = not action.get("require_active") and frappe.db.get_value(action["doctype"], action["name"], "docstatus") == 2
		elif op == "fill_waybill":
			same = False  # 即使预览时已相同，也由锁内的原单判断。
		elif op == "set":
			same = _same_values(action["doctype"], action["name"], action["values"])
		elif op == "ensure":
			same = frappe.db.exists(action["doctype"], action["name"])
		elif op in master_apply.MASTER_OPS:
			same, name = master_apply.pending(action, refs)
			if name:
				ref = action.get("ref") or action["doc"]["bizhub_source_key"]
				refs[ref] = name
				existing[ref] = (action["doctype"], name)
			if op == "master_rows":
				target = (action.get("doctype"), action.get("name"), action.get("table"))
				same = same and target not in changing_rows
				if not same:
					changing_rows.add(target)
		elif op in ORDER_OPS:
			same = _sales_order_action(action, refs)
		elif op == "remind":
			same = _remind(action, refs)
		elif op == "sync_todos":
			same = _sync_todos(action)
		elif op == "resolve_todo":
			same = _resolve_todo(action)
		elif op == "attach":
			if "source_key" in action:
				same = _attach_by_source(action, files)
			else:
				same = all(_has_attachment(action["doctype"], action["name"], files[ref],
					frozen_source=action.get("frozen_file_source")) for ref in _refs(action, files))
		elif op in LINK_OPS:
			links[index] = action
			continue
		elif op == "allocate_by_date":
			# 用请求里的引用时跟着建单走；指现成的单时核对是否还有可挂的款。
			name = action["name"]
			same = name[1:] in refs if str(name).startswith("$") else not _allocate_by_date(action, refs)
		elif op == "vat_allocations":
			same = _vat_allocations(_resolve(action, refs))
		elif op == "vat_face_lines":
			same = _vat_face_lines(_resolve(action, refs))
		elif op == "vat_mode":
			same = _vat_mode(_resolve(action, refs))
		elif op == "comment":
			if not _comment(action, refs):
				comments[index] = action
			continue
		elif op == "confirm_separate_delivery":
			same = False  # The draft and its receipt must be read together under lock.
		elif op == "delivery_deduction":
			same = _delivery_deduction(action)
		elif op == "link_order_lines":
			same = _link_order_lines(action)
		elif op == "revise":
			same = False  # 原单状态和修改时间在锁内核对；已办过的由调用方按现单判断，不再重发。
		elif op == "edit":
			same = _edit_same(action)
		elif op == "submit_draft":
			same = frappe.db.get_value(action["doctype"], action["name"], "docstatus") == 1
		elif op == "rename":
			same = _renamed_already(action)
		elif op == "files":
			same = _files_same(action)
		elif op == "offset":
			same = _done_by_key(action["invoice_type"], action["invoice_no"], action.get("key"))
		elif op == "split_batch":
			same = _done_by_key("Batch", action["batch"], action.get("key"))
			if same:
				refs[action.get("ref") or "split"] = action["new_batch_id"]
				existing[action.get("ref") or "split"] = ("Batch", action["new_batch_id"])
		elif op == "create":
			name = _created_by_key(action)
			same = bool(name)
			if same:
				ref = action.get("ref") or "created"
				refs[ref] = name
				existing[ref] = (action["doctype"], name)
		elif op == "verify":
			# 回读核对跟着改动走：只有它自己时不算还要办。
			verifies[index] = action
			continue
		else:
			frappe.throw("不认识的动作 " + str(op))
		if not same:
			pending[index] = action

	pending.update(_pending_links(links, refs))
	# 时间线理由随改动写，已经办过的单不会因理由换了措辞重写。只有理由的请求仍可单独办。
	if pending or all(action.get("op") == "comment" for action in actions):
		pending.update(comments)
	if pending:
		pending.update(verifies)
	return [pending[index] for index in sorted(pending)], existing


def remind_from_notification(log, method=None):
	"""按已登记的通知规则，为对应收件人在原单上记编号待办。"""
	notification, separator, subject = (log.subject or "").partition("｜")
	rule = NOTIFICATION_TODO_RULES.get(notification)
	if (
		log.type != "Alert"
		or not separator
		or not rule
		or log.document_type != rule[0]
		or not log.document_name
		or not log.for_user
	):
		return
	doctype, code = rule
	if code == DELIVERY_OVERDUE:
		line = re.fullmatch(r"销售订单 " + re.escape(log.document_name) + r" 第 (\d+) 行",
			unescape(subject))
		if line:
			_sync_sales_delivery_todos(log.document_name, line_idx=int(line[1]), recipient=log.for_user)
		return
	description = frappe.utils.strip_html_tags(log.email_content or "").strip() or subject.strip()
	if description:
		_lock_todo_keys()
		party_type = frappe.db.get_value(doctype, log.document_name, "party_type", for_update=True)
		if scope := ALLOCATION_WATCH_SCOPES.get(party_type):
			_record_todo(doctype, log.document_name, description, log.for_user,
				execute=True, document_locked=True,
				key=todo_key(scope, code, log.document_name))


def _sync_sales_delivery_todos(order_name, *, line_idx=None, recipient=None, preview=False):
	from frappe.email.doctype.notification.notification import get_context

	_lock_todo_keys()
	if not frappe.db.get_value("Sales Order", order_name, "name", for_update=True):
		return []
	order = frappe.get_doc("Sales Order", order_name, for_update=True)
	template = frappe.get_cached_value("Notification", SALES_DELIVERY_NOTIFICATION, "message")
	if not template:
		return []
	filters = {"reference_type": "Sales Order", "reference_name": order_name}
	if not recipient:
		filters["status"] = "Open"
	existing = frappe.db.get_values("ToDo", filters, ["name", "description", "status", "bizhub_todo_key", "allocated_to"],
		as_dict=True, for_update=True)
	changes = []
	order_ended = _ORDER_DELIVERY_ENDED.get(order.status)
	for row in order.items:
		if line_idx is not None and row.idx != line_idx:
			continue
		key = todo_key(SALES_WATCH, DELIVERY_OVERDUE, f"{order_name}-{row.idx}")
		prefix = f"销售订单 {order_name} 第 {row.idx} 行："
		todos = [todo for todo in existing if todo.bizhub_todo_key == key or (
			not todo.bizhub_todo_key and unescape(todo.description or "").startswith(prefix))]
		if todos:
			todos = [todo for todo in todos if todo.allocated_to]
			if not todos:
				continue
		ended = order_ended or ("这行已发完" if flt(row.delivered_qty) >= flt(row.qty) else None)
		if ended:
			# 为什么：这条关注只由原生通知在“交期后第 7 天”建一次，以前没有任何一条路在发完后关它，
			# 发货后关注一直挂着（所有者 12-07：“今天发货了之前关注的计划订单 关注也没去掉”）。
			# 发完、订单关闭或完成就当场关；已关的编号待办留着，同一行不会再被通知重开。
			for todo in todos:
				if todo.status != "Open":
					continue
				changes.append({"name": todo.name, "status": "Closed", "reason": ended})
				if not preview:
					doc = frappe.get_doc("ToDo", todo.name, for_update=True)
					doc.status = "Closed"
					doc.description = f"{doc.description or ''}<br>关闭原因：{ended}。"
					doc.save(ignore_permissions=True)
			continue
		if not todos and not recipient:
			continue
		# 关注上写“对象：客户 货品（订单第几行）”“原因：……”，不写订单编号（12-08 真人验收：工作台关注标题露出 SAL-ORD-…）。
		# 客户名由这里给：原生通知的模板上下文只有订单行，读不到订单抬头。
		description = frappe.utils.strip_html_tags(frappe.render_template(
			template, {**get_context(row), "customer_name": frappe.utils.escape_html(order.customer_name or "")},
			restrict_globals=True)).strip()
		for todo in todos:
			if todo.status == "Open" and (todo.description != description or todo.bizhub_todo_key != key):
				changes.append({"name": todo.name, "description": description, "bizhub_todo_key": key})
				if not preview:
					doc = frappe.get_doc("ToDo", todo.name, for_update=True)
					doc.description = description
					doc.bizhub_todo_key = key
					doc.save(ignore_permissions=True)
		if not preview and (todos or recipient):
			_record_todo("Sales Order", order_name, description, recipient,
				execute=True, document_locked=True, key=key)
	return changes


# 订单走到这些原生状态就不会再发货，挂着的“交期过 7 天没发完”随之结束（少发按实发结清走的是“关闭”）。
_ORDER_DELIVERY_ENDED = {"Closed": "订单已关闭", "Completed": "订单已完成"}


def sales_order_delivery_changed(doc, method=None):
	"""订单的已发量或状态一变就重核这张单挂着的交期关注。

	为什么：发货单提交／作废、订单关闭、少发结清都会经原生 ``set_status(update=True)`` 落到订单的 ``on_change``；
	以前只有每天一次的刷新，而且它跳过已发完的行，发完的关注永远不关（所有者 12-07 指出）。
	只在这张单真挂着交期关注时排一个后台任务（提交后才跑，读的是已提交的已发量），不拖慢保存。
	"""
	if frappe.flags.in_import or frappe.flags.in_migrate or doc.docstatus != 1:
		return
	if not frappe.get_all("ToDo", filters={"status": "Open", "reference_type": "Sales Order", "reference_name": doc.name},
			or_filters={"description": ["like", _SALES_DELIVERY_TODO],
				"bizhub_todo_key": ["like", todo_key(SALES_WATCH, DELIVERY_OVERDUE, "%")]},
			pluck="name", limit=1):
		return
	frappe.enqueue("bizhub_erp.ledger_apply.refresh_sales_delivery_todos", order_name=doc.name,
		enqueue_after_commit=True, job_id=f"bizhub_sales_delivery_todos:{doc.name}", deduplicate=True)


def refresh_zero_amount_order_billing():
	"""每天核一遍零金额（单价 0）销售订单的开票进度，按原生零金额算法（已开数量 ÷ 订单数量）补对。

	为什么：原生只在销售单提交那一刻按数量算零金额订单的开票进度；之后订单被补挂、改行后再按金额重算，进度就成了 0%，
	订单一直显示“待开票”（12-07 补挂订单行后有两张这样）。范围有界：只看已提交、零金额、进度未满且有已开销售单的订单，
	算出来和现值一样就不写。"""
	orders = frappe.get_all("Sales Order", filters={"docstatus": 1, "base_net_total": 0, "per_billed": ["<", 100],
		"status": ["not in", ["Closed", "On Hold"]]}, pluck="name")
	for order in orders:
		invoice = frappe.db.get_value("Sales Invoice Item", {"sales_order": order, "docstatus": 1}, "parent")
		if not invoice or frappe.db.get_value("Sales Invoice", invoice, "is_return"):
			continue
		ordered = flt(frappe.db.sql("select ifnull(sum(qty), 0) from `tabSales Order Item` where parent=%s", order)[0][0])
		billed = flt(frappe.db.sql("select ifnull(sum(qty), 0) from `tabSales Invoice Item` where sales_order=%s and docstatus=1",
			order)[0][0])
		expected = min(ordered, billed) / ordered * 100 if ordered else 0
		if abs(expected - flt(frappe.db.get_value("Sales Order", order, "per_billed"))) < 0.01:
			continue
		frappe.get_doc("Sales Invoice", invoice).update_billing_status([order], "Sales Order", "sales_order")
		frappe.db.commit()


def refresh_sales_delivery_todos(order_name=None, *, preview=False):
	"""Refresh the existing delivery reminders on their original sales order lines; close finished ones."""
	if order_name:
		return _sync_sales_delivery_todos(order_name, preview=preview)
	orders = frappe.get_all("ToDo", filters={"status": "Open", "reference_type": "Sales Order"},
		or_filters={"description": ["like", _SALES_DELIVERY_TODO],
			"bizhub_todo_key": ["like", todo_key(SALES_WATCH, DELIVERY_OVERDUE, "%")]},
		pluck="reference_name", distinct=True)
	return [change for order in sorted(filter(None, orders))
		for change in _sync_sales_delivery_todos(order, preview=preview)]


def _record_todo(doctype, name, description, user, *, execute, key, per_recipient=False, document_locked=False):
	from bizhub_erp.native_attention import validate_todo_assignment

	if execute:
		_lock_todo_keys()
	if user is not None or not document_locked:
		validate_todo_assignment(key, user, for_update=execute)
	rows = frappe.db.get_values("ToDo", {"bizhub_todo_key": key},
		["name", "status", "allocated_to", "reference_type", "reference_name"],
		as_dict=True, for_update=execute, order_by="creation asc, name asc")
	if rows:
		if any((row.reference_type, row.reference_name) != (doctype, name)
				or (per_recipient and row.allocated_to != user) for row in rows):
			frappe.throw("提醒编号已用于其他单据或经办人，请核对")
		if execute:
			opened = [row.name for row in rows if row.status == "Open" and row.allocated_to]
			for duplicate in opened[1:]:
				doc = frappe.get_doc("ToDo", duplicate, for_update=True)
				doc.status = "Closed"
				doc.save(ignore_permissions=True)
		return True
	# 原单同文的旧提醒仍防重，不为历史未分派记录自动补号或转派。
	filters = {"reference_type": doctype, "reference_name": name, "description": description,
		"bizhub_todo_key": ["is", "not set"]}
	if per_recipient:
		filters["allocated_to"] = user
	existing = frappe.db.get_value("ToDo", filters, "name", ignore=True, order_by=None,
		for_update=execute and (document_locked or doctype == "Sales Order"))
	if existing:
		if execute:
			doc = frappe.get_doc("ToDo", existing, for_update=True)
			if doc.status == "Open" and doc.allocated_to:
				doc.bizhub_todo_key = key
				doc.save(ignore_permissions=True)
		return True
	if not user:
		frappe.throw("新增提醒必须有启用的经办人")
	if execute:
		frappe.get_doc({"doctype": "ToDo", "reference_type": doctype, "reference_name": name,
			"description": description, "allocated_to": user, "priority": "Medium",
			"bizhub_todo_key": key}).insert(ignore_permissions=True)
	return False


def _remind(action: dict, created: dict, created_docs: dict | None = None, execute: bool = False) -> bool:
	"""记待办、记备注；``execute=False`` 只判断这张单上是不是已经记过（同样文字）。"""
	doctype = action["doctype"]
	name = _resolve(action["name"], created, created_docs)
	description = str(action.get("description") or "").strip()
	note = str(action.get("note") or "").strip()
	if not description:
		frappe.throw("待办要写清楚办什么")
	if execute and doctype == "Sales Order":
		_lock_todo_keys()
		linked_doc = frappe.db.get_value(doctype, name, "name", for_update=True)
	else:
		linked_doc = frappe.db.exists(doctype, name)
	if not linked_doc:
		if execute:
			frappe.throw("要记待办的单不存在 " + str(name))
		return False
	user, per_recipient = action.get("user"), bool(action.get("per_recipient"))
	key = action.get("bizhub_todo_key") or action.get("key")
	if not key and action.get("key_prefix"):
		# 原单可能是本批新单的引用，解析成实际单号后再按原单、原文和分人规则防重。
		key = f"{action['key_prefix']}:{fingerprint(doctype, name, description, user if per_recipient else '')}"
	has_todo = _record_todo(doctype, name, description, user, execute=execute, key=key,
		per_recipient=per_recipient)
	has_note = not note or _timeline_note(doctype, name, note, execute=execute)
	return has_todo and has_note


def _decoded_files(raw: dict) -> dict:
	files = {}
	for ref, item in raw.items():
		name = str((item or {}).get("file_name") or "").strip()
		if name and "/" not in name and item.get("file_url"):
			# 只记地址的原件：搬迁和收件（群消息原图）共用这一种写法；地址必须在站点私有目录里、文件得在
			# （搬迁原件目录谁都能挂，站点上别处已有的私有文件只给写账程序账号挂，见 private_attachment_path）。
			if item.get("content"):
				frappe.throw("旧原件地址和附件内容不能一起传 " + str(ref))
			path = private_attachment_path(item["file_url"])
			if not path.is_file():
				frappe.throw("站点缺旧原件 " + item["file_url"])
			fingerprint = private_file_fingerprint(path)
			if item.get("expected_content_hash") and fingerprint["content_hash"] != item["expected_content_hash"]:
				frappe.throw("原件内容已变化，请重新预览")
			files[ref] = {"file_name": name, "file_url": item["file_url"],
				"expected_content_hash": item.get("expected_content_hash"), **fingerprint}
			continue
		if not name or "/" in name or not item.get("content"):
			frappe.throw("附件要有文件名和内容 " + str(ref))
		content = base64.b64decode(item["content"])
		files[ref] = {"file_name": name, "content": content, "hash": get_content_hash(content)}
	return files


def _refs(action: dict, files: dict) -> list:
	refs = action.get("attachments") or []
	missing = [ref for ref in refs if ref not in files]
	if missing:
		frappe.throw("附件引用不在 files 里 " + "、".join(map(str, missing)))
	return refs


def legacy_attachment_path(url):
	prefix = "/private/files/legacy/"
	if not isinstance(url, str) or not url.startswith(prefix):
		frappe.throw("旧原件地址必须在站点私有原件目录")
	root = Path(frappe.get_site_path("private", "files")).resolve() / "legacy"
	path = root / url.removeprefix(prefix)
	if not path.resolve().is_relative_to(root) or ".." in path.parts:
		frappe.throw("旧原件地址必须在站点私有原件目录")
	return path


def private_attachment_path(url):
	"""按地址挂的原件放在哪：搬迁原件目录（``/private/files/legacy/``）照旧；站点私有目录里别处已有的私有文件
	（搬迁时没进原件目录的那几份、收件存下的附件）也能按地址挂到别的单上，只给写账程序账号用，站点上得已有这份
	私有文件的记录，地址不许跳出私有目录。不复制文件，不多占盘（总管 11-30 定）。"""
	from urllib.parse import unquote

	prefix = "/private/files/"
	if isinstance(url, str) and url.startswith(prefix + "legacy/"):
		return legacy_attachment_path(url)
	if not isinstance(url, str) or not url.startswith(prefix):
		frappe.throw("原件地址必须在站点私有目录")
	if WRITER_ROLE not in frappe.get_roles():
		frappe.throw("只有写账程序账号能按地址挂站点上已有的私有文件", frappe.PermissionError)
	if not frappe.db.exists("File", {"file_url": url, "is_private": 1}):
		frappe.throw("站点上没有这份私有文件 " + url)
	root = Path(frappe.get_site_path("private", "files")).resolve()
	path = root / unquote(url.removeprefix(prefix))
	if ".." in path.parts or not path.resolve().is_relative_to(root):
		frappe.throw("原件地址必须在站点私有目录")
	return path


def private_file_fingerprint(path):
	with path.open("rb") as stream:
		digest = hashlib.file_digest(stream, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()
		return {"file_size": os.fstat(stream.fileno()).st_size, "content_hash": digest}


def attachment_filters(doctype, name, item, *, frozen_source=None):
	filters = {"attached_to_doctype": doctype, "attached_to_name": name, "is_private": 1}
	if item.get("file_url"):
		filters["file_url"] = item["file_url"]
	else:
		filters["content_hash"] = item["hash"]
	if frozen_source:
		if doctype != "Supplier" or not frozen_source.startswith("opening:office_archive_files:"):
			frappe.throw("供应商原件缺办公归档来源键")
		filters["bizhub_source_key"] = frozen_source
	return filters


def _has_attachment(doctype: str, name: str, item: dict, *, frozen_source=None) -> bool:
	if frozen_source:
		_require_frozen_migration()
	filters = attachment_filters(doctype, name, item, frozen_source=frozen_source)
	if frappe.db.exists("File", filters):
		return True
	if item.get("expected_content_hash") and "file_url" in filters and not frozen_source:
		filters.pop("file_url")
		return bool(frappe.db.exists("File", {**filters, "content_hash": item["expected_content_hash"]}))
	return False


_MAIL_TARGETS = frozenset(("Sales Order", "Sales Invoice", "Purchase Invoice", "VAT Invoice", "ToDo"))
_MAIL_SOURCE_KEY = re.compile(r"opening:mail_messages:([1-9][0-9]*)")


def _sync_communication(action, files, *, write=False, preview=False):
	"""Apply the native references of one source email, including its private originals."""
	from bizhub_erp.master_apply import native_history_from

	if not native_history_from():
		frappe.throw("邮件往来记录写入口仅用于全量历史站")
	values = action.get("doc") or {}
	prepare = action.get("prepare") is True
	key = action["ref"]
	match = _MAIL_SOURCE_KEY.fullmatch(key)
	if not match:
		frappe.throw("邮件往来记录缺少原邮件来源键")
	targets = sorted({(item["doctype"], item["name"]) for item in action.get("targets") or ()})
	for doctype, name in targets:
		if doctype not in _MAIL_TARGETS or not name:
			frappe.throw("邮件挂接对象无效")
		target = frappe.get_doc(doctype, name)
		if doctype == "ToDo" and not _RETURN_CASE_KEY.fullmatch(target.get("bizhub_todo_key") or ""):
			frappe.throw("邮件只能挂到有编号的退货待办")
		target.check_permission("read")
	refs = _refs(action, files)
	name = frappe.db.get_value("Communication", {"bizhub_source_key": key}, "name", for_update=True)
	if not name and not targets and not prepare:
		return None, [], True
	doc = frappe.get_doc("Communication", name, for_update=True) if name else frappe.new_doc("Communication")
	old_reference = (doc.reference_doctype or None, doc.reference_name or None)
	old_links = {(row.link_doctype, row.link_name) for row in doc.timeline_links or ()
		if row.link_doctype in _MAIL_TARGETS}
	old_targets = old_links | ({old_reference} if old_reference[0] in _MAIL_TARGETS else set())
	if old_reference[0] and old_reference[0] not in _MAIL_TARGETS:
		frappe.throw("这封邮件已挂在其他业务对象上，请核对")
	if targets and old_targets and not set(targets).issuperset(old_targets):
		frappe.throw("邮件已有其他挂接，请重新预览")
	reference = old_reference if prepare else targets[0] if len(targets) == 1 else (None, None)
	links = old_links if prepare else set(targets) if len(targets) > 1 else set()
	status = (doc.status or "Open") if prepare else "Linked" if targets else "Open"
	changed = not name or (old_reference, old_links, doc.status) != (reference, links, status)
	missing = [ref for ref in refs if not name or not _has_attachment("Communication", name, files[ref])]
	orders = []
	pack = frappe.conf.get("bizhub_profile_pack") or {}
	prefixes = pack.get("mailOrderSourcePrefixes")
	if prefixes is None:
		prefixes = frappe.get_hooks("bizhub_mail_order_source_prefixes")
	sources = {f"{prefix}{match[1]}" for prefix in prefixes}
	for doctype, order_name in sorted(set() if prepare else old_targets | set(targets)):
		if doctype != "Sales Order":
			continue
		order = frappe.get_doc(doctype, order_name, for_update=True)
		order.check_permission("read")
		lines = (order.bizhub_order_sources or "").splitlines()
		if (doctype, order_name) in targets:
			if prefixes and sources.isdisjoint(lines):
				orders.append((order, "\n".join([*lines, f"{prefixes[0]}{match[1]}"])))
		elif not sources.isdisjoint(lines):
			orders.append((order, "\n".join(line for line in lines if line not in sources)))
	if not write or preview:
		return name, [], not (changed or missing or orders)
	if changed:
		if not name:
			doc.update({field: values[field] for field in ("subject", "content", "sender", "communication_date")
				if values.get(field)})
			doc.update({"bizhub_source_key": key, "communication_type": "Communication",
				"communication_medium": "Email", "sent_or_received": "Received"})
		doc.update({"reference_doctype": reference[0], "reference_name": reference[1],
			"reference_owner": None, "status": status})
		for doctype, target in sorted(old_links - links):
			doc.remove_link(doctype, target)
		for doctype, target in sorted(links - old_links):
			doc.add_link(doctype, target)
		doc.flags.skip_add_signature = True
		doc.save(ignore_permissions=True)
		# Native insertion derives status from the single reference; a timeline-only email is also linked.
		if doc.status != status:
			doc.db_set("status", status)
	for order, sources in orders:
		# This provenance field is read-only and cannot be edited on a submitted order.
		order.db_set("bizhub_order_sources", sources)
	attached = _attach("Communication", doc.name, missing, files)
	return doc.name, attached, False


def _attach_by_source(action, files, *, execute=False):
	key, doctype, name = action["source_key"], action["doctype"], action["name"]
	refs = _refs(action, files)
	if (not isinstance(key, str) or not key.startswith("daily:") or len(key) > 140 or len(refs) != 1
			or "expected_content_hash" not in action):
		frappe.throw("按来源补挂要提供日常来源键、一个附件和预览的原指纹")
	item = files[refs[0]]
	# Lock the parent even on first write, when the unique File key has no row to lock yet.
	if not frappe.db.get_value(doctype, name, "name", for_update=True):
		frappe.throw("要补挂附件的单不存在 " + name)
	stored = frappe.db.get_value("File", {"bizhub_source_key": key},
		["name", "content_hash", "is_private", "attached_to_doctype", "attached_to_name"],
		as_dict=True, for_update=True)
	if stored:
		if not stored.is_private or (stored.attached_to_doctype, stored.attached_to_name) != (doctype, name):
			frappe.throw("来源键已挂在其他附件上，请核对")
		if stored.content_hash == item["hash"]:
			return None if execute else stored.name
	if (stored.content_hash if stored else None) != action["expected_content_hash"]:
		frappe.throw("原档已变化，请重新预览")
	if not execute:
		return None
	if stored:
		doc = frappe.get_doc("File", stored.name, for_update=True)
		doc.save_file(content=item["content"], ignore_existing_file_check=True, overwrite=True)
		doc.save(ignore_permissions=True)
	else:
		doc = _insert_attachment(doctype, name, item, bizhub_source_key=key)
	return doc.name


def _insert_attachment(doctype, name, item, *, set_name=None, **fields):
	# 写账角色已在入口核过；挂到已提交的单上不再要求单据写权限。
	url = item.get("file_url")
	data = ({"file_url": quote(url, safe="/"), "content_hash": item["content_hash"], "file_size": item["file_size"]}
		if url else {"content": item["content"]})
	doc = frappe.get_doc({"doctype": "File", "file_name": item["file_name"], "attached_to_doctype": doctype,
		"attached_to_name": name, "is_private": 1, **data,
		**fields})
	if url:
		# Native File normally reads and saves even when the request only carries a URL.
		doc.flags.copy_from_existing_file = True
	return doc.insert(ignore_permissions=True, set_name=set_name)


def _attach(doctype: str, name: str, refs: list | None, files: dict, *, frozen_source=None) -> list:
	"""把引用的文件建成挂在这张单上的私有附件；已挂过同样内容的跳过。返回新建的附件名。"""
	made = []
	for ref in _refs({"attachments": refs}, files):
		item = files[ref]
		if _has_attachment(doctype, name, item, frozen_source=frozen_source):
			continue
		if (doctype == "Communication" and item.get("hash")
				and mimetypes.guess_type(item["file_name"])[0] == "image/jpeg"
				and frappe.get_system_settings("strip_exif_metadata_from_uploaded_images")):
			frappe.throw("该站点会重存 JPEG，邮件附件须按原件保存")
		fields = {"bizhub_source_key": frozen_source} if frozen_source else {}
		doc = _insert_attachment(doctype, name, item, **fields)
		if doctype == "Communication" and item.get("hash") and (
				not doc.is_private or doc.content_hash != item["hash"] or doc.file_size != len(item["content"])):
			frappe.throw("往来记录附件和原件不一致")
		made.append(doc.name)
	return made


def _resolve(value, created: dict, created_docs: dict | None = None):
	if isinstance(value, str) and value.startswith("$"):
		if value[1:] in created:
			return created[value[1:]]
		parts = value[1:].split(".")
		if created_docs and parts[0] in created_docs:
			if len(parts) == 2 and parts[1] == "outstanding_amount":
				doc = created_docs[parts[0]]
				return flt(frappe.db.get_value(doc.doctype, doc.name, "outstanding_amount"), 2)
			if len(parts) != 3 or not parts[2].isdigit():
				frappe.throw("行引用写成 $引用名.明细表.第几行")
			rows = created_docs[parts[0]].get(parts[1]) or []
			if int(parts[2]) >= len(rows):
				frappe.throw("行引用超出明细行数 " + value)
			return rows[int(parts[2])].name
		return value
	if isinstance(value, dict):
		return {key: _resolve(item, created, created_docs) for key, item in value.items()}
	if isinstance(value, list):
		return [_resolve(item, created, created_docs) for item in value]
	return value


def _fill_waybill(action):
	values = action["values"]
	if (action.get("doctype") != "Delivery Note" or set(values) != {"lr_no", "lr_date", "transporter"}
			or not all(isinstance(value, str) and value.strip() for value in values.values())):
		frappe.throw("补运单须提供发货单的运单号、日期和承运方")
	doc = frappe.get_doc("Delivery Note", action["name"], for_update=True)
	if doc.docstatus != 1 or doc.is_return:
		frappe.throw("仅可为已提交的原发货单补运单")
	missing = {}
	for key, target in values.items():
		current = doc.get(key)
		if not current:
			missing[key] = target
		elif key == "lr_no":
			def numbers(value):
				return set(filter(None, re.split(r"[,，;；、\s/]+", value.upper())))
			if numbers(current) != numbers(target):
				frappe.throw(f"发货单 {doc.name} 已有不同运单号 {current}，请人工核对")
		elif str(current) != target:
			frappe.throw(f"发货单 {doc.name} 已有不同的运单日期或承运方，请人工核对")
	if missing:
		doc.update(missing)
		doc.save()
	return bool(missing)


def _same_values(doctype: str, name: str, values: dict) -> bool:
	meta = frappe.get_meta(doctype)
	if any(meta.get_field(key) and meta.get_field(key).fieldtype in ("Table", "Table MultiSelect") for key in values):
		frappe.throw("set只改标量字段；订单行数量请用order_items")
	if not frappe.db.exists(doctype, name):
		return False  # 单据不存在不算“已办过”，交给执行时报错
	current = frappe.db.get_value(doctype, name, list(values.keys()), as_dict=True) or {}
	return all(_same_field_value(meta.get_field(key), current.get(key), value) for key, value in values.items())


def _same_field_value(field, current, value):
	if field and field.fieldtype in ("Currency", "Float", "Percent", "Int", "Check"):
		return flt(current) == flt(value)
	return str(current or "") == str(value or "")


def _update_order_lines(order, changes: dict) -> None:
	"""已提交的销售、采购订单改行，统一走 ERPNext 自带的“更新明细”（update_child_qty_rate）。

	``changes``：{行号: 要改的栏（qty、rate…）}；没列的栏照这一行现在的值带上。所有行都要列上（没列的行会被当成删掉），
	行说明也要带上——原生这一步不带说明就把它清空。"""
	from erpnext.controllers.accounts_controller import update_child_qty_rate

	date_field = "delivery_date" if order.doctype == "Sales Order" else "schedule_date"
	items = [{"docname": row.name, "item_code": row.item_code, "qty": row.qty, "rate": row.rate, "uom": row.uom,
		"conversion_factor": row.conversion_factor, "description": row.description,
		date_field: str(row.get(date_field) or ""), **changes.get(row.name, {})} for row in order.items]
	update_child_qty_rate(parent_doctype=order.doctype, trans_items=json.dumps(items),
		parent_doctype_name=order.name, child_docname="items")


_CLOSABLE_CLOSED_STATUS = {
	"Sales Order": "Closed",
	"Delivery Note": "Closed",
	"Purchase Order": "Closed",
	"Purchase Receipt": "Closed",
	"Subcontracting Order": "Closed",
	"Material Request": "Stopped",
}


def _close_reopen_status(action: dict, created: dict, execute: bool = False) -> bool:
	"""ERPNext v16 全部 6 类可原生关闭/停止与重开单据的统一状态切换口。"""
	doctype = action.get("doctype")
	if doctype not in _CLOSABLE_CLOSED_STATUS:
		frappe.throw(f"{doctype} 不支持原生关闭或重新打开")
	name = _resolve(action["name"], created)
	if not execute and not frappe.db.exists(doctype, name):
		return False
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus != 1:
		frappe.throw(f"只能关闭或重新打开已提交的 {doctype}")
	closed_status = _CLOSABLE_CLOSED_STATUS[doctype]
	closing = action["op"] == "close_order"
	same = (doc.status == closed_status) == closing
	if execute and not same:
		if doctype == "Sales Order":
			from erpnext.selling.doctype.sales_order.sales_order import update_status

			update_status(status="Closed" if closing else "Draft", name=name)
		elif doctype == "Delivery Note":
			from erpnext.stock.doctype.delivery_note.delivery_note import update_delivery_note_status

			update_delivery_note_status(docname=name, status="Closed" if closing else "Submitted")
		elif doctype == "Purchase Order":
			from erpnext.buying.doctype.purchase_order.purchase_order import update_status

			update_status(status="Closed" if closing else "Submitted", name=name)
		elif doctype == "Purchase Receipt":
			from erpnext.stock.doctype.purchase_receipt.purchase_receipt import update_purchase_receipt_status

			update_purchase_receipt_status(docname=name, status="Closed" if closing else "Submitted")
		elif doctype == "Subcontracting Order":
			from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
				update_subcontracting_order_status,
			)

			update_subcontracting_order_status(sco=name, status="Closed" if closing else None)
		elif doctype == "Material Request":
			from erpnext.stock.doctype.material_request.material_request import update_status

			update_status(name=name, status="Stopped" if closing else "Submitted")
	return same


def _sales_order_action(action: dict, created: dict, execute: bool = False) -> bool:
	if action["op"] in ("close_order", "reopen_order"):
		return _close_reopen_status(action, created, execute)
	doctype = action.get("doctype")
	if doctype not in ("Sales Order", "Purchase Order"):
		frappe.throw("order_items 动作只允许 Sales Order、Purchase Order")
	name = _resolve(action["name"], created)
	if not execute and not frappe.db.exists(doctype, name):
		return False
	delivery = action.get("delivered_item")
	conversions = action.get("conversions")
	expected_modified = action.get("expected_modified")
	order = frappe.get_doc(doctype, name, for_update=conversions is not None or bool((delivery or expected_modified) and execute))
	if order.docstatus != 1:
		frappe.throw("订单动作只允许已提交订单")
	if execute and expected_modified and str(order.modified) != str(expected_modified):
		frappe.throw("订单已变化，请重新预览")
	if conversions is not None:
		if doctype != "Sales Order" or action["op"] != "order_items" or delivery or "items" in action or not conversions:
			frappe.throw("发货换算须明确指定销售订单行")
		rows = {row.name: row for row in order.items}
		changes = {}
		for detail, request in conversions.items():
			row = rows.get(detail)
			if row is None or row.item_code != request["item_code"]:
				frappe.throw("待换算的订单行已变化，请重新预览")
			if (row.uom == request["uom"] and flt(row.qty) == flt(request["qty"])
					and flt(row.conversion_factor) == 1):
				continue
			if execute and (row.uom != request["original_uom"] or flt(row.qty) != flt(request["original_qty"])
					or flt(row.delivered_qty) or order.status in ("Closed", "On Hold")):
				frappe.throw("订单行的单位、计划量、已发量或状态已变化，请重新预览")
			changes[detail] = {"qty": request["qty"], "uom": request["uom"], "conversion_factor": 1,
				"description": f"{row.description or row.item_name}；{request['note']}"}
		if execute and changes:
			_update_order_lines(order, changes)
		return not changes
	if delivery:
		if doctype != "Sales Order" or action["op"] != "order_items" or action.get("items"):
			frappe.throw("少发结清只允许改指定销售订单行")
		target = next((row for row in order.items if row.name == delivery["docname"]), None)
		if target is None:
			frappe.throw("要结清的订单行已变化，请重新预览")
		qty = flt(delivery["qty"])
		# 预检查在发货单提交前。执行时才按最新原生已发量核对。
		if flt(target.qty) == qty and flt(target.delivered_qty) == qty:
			return True
		if not execute:
			return False
		if not 0 < qty < flt(delivery["original_qty"]) or flt(target.qty) != flt(delivery["original_qty"]) or flt(target.delivered_qty) != qty:
			frappe.throw("订单计划量或已发量已变化，请重新预览")
		requested = [{"docname": row.name, "qty": qty if row.name == target.name else row.qty, "rate": row.rate}
			for row in order.items]
	else:
		requested = action.get("items") or []
	date_field = "delivery_date" if doctype == "Sales Order" else "schedule_date"
	fields = ("qty", "rate", "uom", "conversion_factor", "description", date_field)
	if action.get("allow_structural"):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		existing_by_name = {row.name: row for row in order.items}
		seen_existing = set()
		trans_items = []
		structural_change = False
		for item in requested:
			docname = item.get("docname")
			if docname:
				if docname not in existing_by_name or docname in seen_existing:
					frappe.throw("改订单行须提供有效且不重复的现有行号")
				seen_existing.add(docname)
				row = existing_by_name[docname]
				entry = {
					"docname": row.name, "item_code": row.item_code, "qty": row.qty, "rate": row.rate,
					"uom": row.uom, "conversion_factor": row.conversion_factor, "description": row.description,
					date_field: str(row.get(date_field) or ""),
				}
				for key in fields:
					if key in item and item[key] is not None:
						entry[key] = item[key]
				trans_items.append(entry)
			else:
				structural_change = True
				if not item.get("item_code"):
					frappe.throw("新增订单行须提供 item_code")
				trans_items.append(dict(item))
		if seen_existing != set(existing_by_name):
			structural_change = True
		same = not structural_change and all(
			(flt(existing_by_name[entry["docname"]].get(key)) == flt(entry[key]))
			if key in ("qty", "rate", "conversion_factor")
			else str(existing_by_name[entry["docname"]].get(key) or "") == str(entry[key] or "")
			for entry in trans_items for key in fields
		)
		if execute and not same:
			update_child_qty_rate(parent_doctype=doctype, trans_items=json.dumps(trans_items),
				parent_doctype_name=order.name, child_docname="items")
		return same
	by_name = {row["docname"]: row for row in requested}
	if len(by_name) != len(requested) or set(by_name) != {row.name for row in order.items}:
		frappe.throw("改订单行须提供完整且不重复的现有行号")
	if any("qty" not in row or "rate" not in row for row in requested):
		frappe.throw("订单行须提供 qty 和 rate")
	# 每行可另给 uom、conversion_factor、description、交期（按块下单、按实发克数改行时用）；没给的照这一行现在的（见 _update_order_lines）。
	asked = {row.name: {key: by_name[row.name][key] for key in fields if by_name[row.name].get(key) is not None}
		for row in order.items}
	same = all((flt(row.get(key)) == flt(value)) if key in ("qty", "rate", "conversion_factor")
		else str(row.get(key) or "") == str(value or "") for row in order.items for key, value in asked[row.name].items())
	if execute and not same:
		_update_order_lines(order, asked)
		if delivery:
			_comment(action, created, execute=True)
	return same


def _linked(payment) -> dict:
	"""这张收付款单现在挂在哪些单上、各多少（它自己的付款台账，撤过的不算）。"""
	from erpnext.accounts.doctype.unreconcile_payment.unreconcile_payment import get_linked_payments_for_doc

	linked = {}
	for row in get_linked_payments_for_doc(company=payment.company, doctype="Payment Entry", docname=payment.name):
		key = (row.get("reference_doctype"), row.get("reference_name"))
		linked[key] = linked.get(key, 0) + flt(row.get("allocated_amount"))
	return linked


def _pending_links(actions: dict, refs: dict) -> dict:
	"""先解析已办单据的引用，再按每对单据的最终挂接金额保留需要变更的行。"""
	final, pairs = {}, {}
	for index, action in actions.items():
		if action.get("doctype") != "Payment Entry":
			frappe.throw("挂接动作只允许 Payment Entry")
		name = _resolve(action["name"], refs)
		field = "references" if action["op"] == "unreconcile" else "allocations"
		wanted, rows = {}, []
		for row in action.get(field) or []:
			key = (name, row["reference_doctype"], _resolve(row["reference_name"], refs))
			rows.append((key, row))
			wanted[key] = wanted.get(key, 0) + (0 if field == "references" else flt(row["allocated_amount"]))
		final.update(wanted)
		pairs[index] = (field, rows)

	linked = {}
	for name in {key[0] for key in final}:
		if not str(name).startswith("$") and frappe.db.get_value("Payment Entry", name, "docstatus") == 1:
			linked[name] = _linked(frappe.get_doc("Payment Entry", name))
	missing = {(name, doctype, target) for (name, doctype, target), amount in final.items()
		if name not in linked or str(target).startswith("$") or abs(linked[name].get((doctype, target), 0) - amount) >= 0.005}
	return {index: {**actions[index], field: remaining} for index, (field, rows) in pairs.items()
		if (remaining := [row for key, row in rows if key in missing])}


def _link_action(action: dict, created: dict, created_docs: dict | None = None, execute: bool = False) -> bool:
	"""付款对账／撤销挂接；``execute=False`` 只判断是不是已经是目标样子。"""
	if action.get("doctype") != "Payment Entry":
		frappe.throw("挂接动作只允许 Payment Entry")
	name = _resolve(action["name"], created, created_docs)
	if not execute and not frappe.db.exists("Payment Entry", name):
		return False
	payment = frappe.get_doc("Payment Entry", name)
	if payment.docstatus != 1:
		frappe.throw("挂接动作只允许已提交的收付款单 " + str(name))
	linked = _linked(payment)
	if action["op"] == "unreconcile":
		targets = {(row["reference_doctype"], _resolve(row["reference_name"], created, created_docs))
			for row in action.get("references") or []}
		same = not any(linked.get(key) for key in targets)
		if execute and not same:
			doc = frappe.new_doc("Unreconcile Payment")
			doc.company = payment.company
			doc.voucher_type = "Payment Entry"
			doc.voucher_no = payment.name
			doc.add_references()
			doc.allocations = [row for row in doc.allocations if (row.reference_doctype, row.reference_name) in targets]
			doc.save()
			doc.submit()
		return same
	wanted = {}
	for row in action.get("allocations") or []:
		key = (row["reference_doctype"], _resolve(row["reference_name"], created, created_docs))
		wanted[key] = wanted.get(key, 0) + flt(row["allocated_amount"])
	same = all(abs(linked.get(key, 0) - amount) < 0.005 for key, amount in wanted.items())
	if not execute or same:
		return same
	for (doctype, invoice), amount in wanted.items():
		if abs(linked.get((doctype, invoice), 0) - amount) < 0.005:
			continue
		if linked.get((doctype, invoice)):
			frappe.throw("已挂着别的数，先撤这一对再挂 " + str(invoice))
		if doctype in PAYMENT_ORDER_DOCTYPES:
			_reconcile_order_advance(payment, doctype, frappe.get_doc(doctype, invoice), amount)
		else:
			_reconcile_one(payment, doctype, invoice, amount)
	return False


def _reconciliation(payment, account: str | None):
	"""这张收付款单的付款对账（自带单据），按 ``account``（单据的应收／应付科目）找单。"""
	recon = frappe.new_doc("Payment Reconciliation")
	recon.company = payment.company
	recon.party_type = payment.party_type
	recon.party = payment.party
	party_account = payment.paid_from if payment.payment_type == "Receive" else payment.paid_to
	recon.receivable_payable_account = account or party_account
	if account and party_account != account:
		# 预收／预付记在单独的往来科目（公司“预收预付单独记账”开着时，没挂单的收付款落在那个科目）：
		# 按单据的应收／应付科目找单，预收预付科目给原生的“默认预付科目”栏
		recon.default_advance_account = party_account
	recon.payment_name = payment.name
	return recon


def _allocate_by_date(action: dict, created: dict, created_docs: dict | None = None, execute: bool = False) -> list:
	"""按先后挂满（所有者 11-19）。返回挂了（``execute=False`` 时是会挂）哪些 ``[[单据类型, 单号, 金额]]``，挂上的记一句时间线。
	- 收付款：用自带付款对账取这家往来方还欠钱的单（按记账日期排好），跑它自带的“分配”（allocate_entries，一张张从早到晚
	  挂满）再对账；挂不下的留在收付款上（预收／预付）。
	- 增值税发票（现成的票）：按 ``money_common.vat_rows_by_date`` 把还没分的部分从早到晚分满。
	不挂：供应方勾了“这家付款先挂着”（``bizhub_no_unallocated_reminder``，所有者自己勾）的；付款日在账本冻结日及以前的
	收付款——预收预付单独记账时挂接要在冻结期记总账，不绕过冻结（总管 11-19）。"""
	from erpnext.accounts.party import get_party_account

	from bizhub_erp.money_common import held

	name = _resolve(action["name"], created, created_docs)
	if str(name).startswith("$"):
		return []
	if action.get("doctype") != "Payment Entry":
		frappe.throw("按先后挂只给收付款用")
	payment = frappe.get_doc("Payment Entry", name)
	if payment.docstatus != 1 or flt(payment.unallocated_amount) < 0.005 or held(payment.party_type, payment.party):
		return []
	frozen = frappe.get_cached_value("Company", payment.company, "accounts_frozen_till_date")
	if frozen and frappe.utils.getdate(payment.posting_date) <= frappe.utils.getdate(frozen):
		return []
	recon = _reconciliation(payment, get_party_account(payment.party_type, payment.party, payment.company))
	recon.invoice_limit = recon.payment_limit = 1000      # 和自带“自动对账”（Process Payment Reconciliation）同一上限
	recon.get_unreconciled_entries()
	payments = [row.as_dict() for row in recon.payments if row.reference_name == payment.name]
	if not payments or not recon.invoices:
		return []
	recon.allocate_entries(frappe._dict(payments=payments, invoices=[row.as_dict() for row in recon.invoices]))
	rows = [[row.invoice_type, row.invoice_number, flt(row.allocated_amount)] for row in recon.allocation]
	if not rows or not execute:
		return rows
	recon.validate_allocation()
	recon.reconcile_allocations()
	if action.get("note"):
		payment.add_comment("Comment", f"{action['note']}：" + "；".join(f"{invoice} {amount:,.2f}" for _type, invoice, amount in rows))
	return rows


def _reconcile_one(payment, doctype: str, invoice: str, amount: float) -> None:
	"""用它自带的付款对账把这张收付款单挂到一张单上，挂 ``amount``（同币种，没有汇差）。"""
	account = frappe.db.get_value(doctype, invoice, "debit_to" if doctype == "Sales Invoice" else "credit_to")
	_reconcile_pair(_reconciliation(payment, account), "Payment Entry", payment.name, doctype, invoice, amount)


def _reconcile_pair(recon, voucher_type: str, voucher_no: str, doctype: str, invoice: str, amount: float,
		free_only: bool = False) -> None:
	"""在一张填好往来方和科目的付款对账上，把冲账单（收付款、日记账、红字票）这一笔挂到一张单上 ``amount``。
	``free_only``：只用没挂订单的那部分（官方候选里挂着订单的预收行带 reference_row，对冲不能划走别的订单的预收）。"""
	recon.invoice_name = invoice
	recon.get_unreconciled_entries()
	mine = [row for row in recon.payments if row.reference_type == voucher_type and row.reference_name == voucher_no
		and not (free_only and voucher_type == "Payment Entry" and row.get("reference_row"))]
	pay = next((row for row in mine if flt(row.amount) + 0.005 >= amount), None) or next(iter(mine), None)
	inv = next((row for row in recon.invoices if row.invoice_type == doctype and row.invoice_number == invoice), None)
	if pay is None or inv is None:
		frappe.throw(f"付款对账里找不到这对（{voucher_no} 没有余额或 {invoice} 不欠钱）")
	pay = pay.as_dict()
	pay["unreconciled_amount"] = pay.get("amount")
	entry = recon.get_allocated_entry(pay, inv.as_dict(), amount)
	entry.update({"difference_amount": 0, "gain_loss_posting_date": pay.get("posting_date"),
		"difference_account": frappe.get_cached_value("Company", recon.company, "exchange_gain_loss_account")})
	recon.set("allocation", [])
	recon.append("allocation", entry)
	recon.validate_allocation()
	recon.reconcile_allocations()


def _supplier_payable(suppliers: set) -> dict:
	"""回读：每家供应方现在的应付（应付单还欠减没挂完的付款）。"""
	payable = {}
	for supplier in suppliers:
		if not supplier:
			continue
		owed = frappe.db.sql("select coalesce(sum(outstanding_amount),0) from `tabPurchase Invoice` "
			"where docstatus=1 and supplier=%s", supplier)[0][0]
		unallocated = frappe.db.sql("select coalesce(sum(unallocated_amount),0) from `tabPayment Entry` "
			"where docstatus=1 and party_type='Supplier' and party=%s", supplier)[0][0]
		payable[supplier] = str(flt(owed) - flt(unallocated))
	return payable


# ---------------------------------------------------------------- 销售的钱直写（T9）

def _invoice_doctype(action: dict) -> str:
	return "Purchase Invoice" if any(row.get("po_detail") or row.get("pr_detail")
		for row in action.get("lines") or ()) else "Sales Invoice"


def _reprice_order(name, wanted):
	"""用 ERPNext 自带的“更新明细”把订单行改成定下的价，再从订单开应付单。"""
	order = frappe.get_doc("Purchase Order", name)
	changes = {row.name: {"rate": flt(line["rate"])} for row in order.items
		if (line := wanted.get(row.name)) is not None and line.get("rate") is not None
		and flt(line["rate"], 9) != flt(row.rate, 9)}
	if changes:
		_update_order_lines(order, changes)


def _purchase_invoice_from(lines, values):
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice

	wanted, parents = {}, {}
	for line in lines:
		row = line.get("po_detail")
		parent = frappe.db.get_value("Purchase Order Item", row, "parent") if row else None
		if not parent or row in wanted:
			frappe.throw("请填写存在且不重复的采购订单行")
		wanted[row] = line
		parents.setdefault(parent, []).append(row)
	parties = {frappe.db.get_value("Purchase Order", parent, ["supplier", "company"]) for parent in parents}
	if len(parties) != 1:
		frappe.throw("采购订单的供应方和公司要相同，才能开在一张应付单上")
	for parent, rows in parents.items():
		if not frappe.db.get_value("Purchase Order", parent, "is_subcontracted"):
			_reprice_order(parent, {row: wanted[row] for row in rows})
	target = None
	for parent, rows in parents.items():
		target = make_purchase_invoice(parent, target_doc=target, args={"filtered_children": rows})
	for row in target.items:
		line = wanted.pop(row.po_detail)
		if line.get("qty") is not None:
			qty = flt(line["qty"])
			if qty <= 0 or qty > flt(row.qty) + 1e-9:
				frappe.throw(f"{row.item_name or row.item_code} 还能开 {flt(row.qty)}，这次要开 {qty}")
			row.qty = qty
		row.rate = row.price_list_rate = flt(line.get("rate", row.rate))
	if wanted:
		frappe.throw("这几行已经开过应付单：" + "、".join(wanted))
	return _submit_purchase_invoice(target, values)


def _purchase_invoice_from_receipt(lines, values):
	from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice

	line, = lines
	parent = frappe.db.get_value("Purchase Receipt Item", line["pr_detail"], "parent")
	if not parent:
		frappe.throw("找不到要开票的收货行，请重新核对")
	receipt = frappe.get_doc("Purchase Receipt", parent, for_update=True, check_permission="read")
	if (receipt.docstatus != 1 or receipt.supplier != values["supplier"]
			or receipt.company != values["company"] or receipt.is_return):
		frappe.throw("原收货单的供应方、公司或收货方向不符，请重新核对")
	billed = frappe.db.get_value("Purchase Receipt Item", line["pr_detail"], "billed_amt", for_update=True)
	if flt(billed):
		frappe.throw("原收货行已开票，请重新核对")
	target = make_purchase_invoice(receipt.name, args={"filtered_children": [line["pr_detail"]]})
	if len(target.items) != 1 or target.items[0].pr_detail != line["pr_detail"]:
		frappe.throw("原收货行已变化，请重新核对")
	row, = target.items
	if flt(row.qty, 9) != flt(line["qty"], 9):
		frappe.throw("原收货行的可开票数量已变化，请重新核对")
	expected_total = _set_receipt_invoice_price(target, row, line["rate"])
	return _submit_purchase_invoice(target, values, expected_total=expected_total)


def _set_receipt_invoice_price(invoice, row, rate):
	# set_missing_item_details can reapply the source rate through the mapped
	# batch fields. Stock stays on the receipt, which remains linked by pr_detail.
	row.update({
		"rate": flt(rate), "price_list_rate": flt(rate),
		"use_serial_batch_fields": 0, "batch_no": None, "serial_no": None, "serial_and_batch_bundle": None,
		"discount_amount": 0, "discount_percentage": 0, "margin_type": None, "margin_rate_or_amount": 0,
		"mapped_additional_discount_amount": 0,
	})
	invoice.flags.dont_auto_add_taxes = True
	invoice.disable_rounded_total = 1
	invoice.discount_amount = invoice.additional_discount_percentage = 0
	return flt(rate) * flt(row.qty)


def _check_receipt_invoice_total(invoice, expected_total):
	if expected_total is not None and flt(invoice.grand_total, 2) != flt(expected_total, 2):
		frappe.throw("应付单金额与发票金额不符，请核对收货发票后重交")


def _submit_purchase_invoice(target, values, *, expected_total=None):
	target.update({**values, "ignore_pricing_rule": 1, "update_stock": 0, "taxes_and_charges": ""})
	target.set("taxes", [])
	_redo_due_date(target)
	target.bizhub_source_key = _fresh_key("Purchase Invoice", target.bizhub_source_key)
	target.run_method("calculate_taxes_and_totals")
	target.insert()
	target.submit()
	_check_receipt_invoice_total(target, expected_total)
	return target


def _credit_sales_return(lines, values):
	"""Create a native credit for confirmed amounts under the original invoice lock."""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	original = frappe.get_doc("Sales Invoice", values["return_against"], for_update=True)
	if (original.docstatus != 1 or original.is_return
			or (values.get("customer") and original.customer != values["customer"])
			or (values.get("company") and original.company != values["company"])):
		frappe.throw("原销售单不是有效的同客户销售单")
	key = values["bizhub_source_key"]
	if existing := frappe.db.get_value("Sales Invoice", {"bizhub_source_key": key, "docstatus": 1},
			"name", for_update=True):
		return frappe.get_doc("Sales Invoice", existing)
	wanted = {row["sales_invoice_item"]: row for row in lines}
	if not wanted or len(wanted) != len(lines):
		frappe.throw("请逐行确认原销售行和退货数量")
	# Read after taking the same lock as stock returns and credits made from
	# return deliveries. Include all submitted credits against the invoice.
	credits = frappe.db.get_values("Sales Invoice",
		{"return_against": original.name, "docstatus": 1, "is_return": 1},
		["name", "grand_total", "bizhub_source_key"], as_dict=True, for_update=True)
	identity = key.rsplit(":", 1)[0]
	if identity.startswith("bizhub:sales_return:"):
		for credit in credits:
			active_key = str(credit.bizhub_source_key or "").split("~", 1)[0]
			if active_key == key:
				return frappe.get_doc("Sales Invoice", credit.name)
			if active_key.rsplit(":", 1)[0] == identity:
				frappe.throw("同一来源的扣款已提交，改金额或明细请先走更正")

	credited_by_line = {}
	for credit in credits:
		doc = frappe.get_doc("Sales Invoice", credit.name, for_update=True)
		for row in doc.items:
			detail = row.sales_invoice_item
			if not detail and row.dn_detail:
				delivery = frappe.db.get_value("Delivery Note Item", row.dn_detail, "dn_detail")
				matches = [item.name for item in original.items if delivery and item.dn_detail == delivery]
				if len(matches) == 1:
					detail = matches[0]
			if not detail:
				matches = [item.name for item in original.items if item.item_code == row.item_code]
				if len(matches) == 1:
					detail = matches[0]
				elif set(matches) & wanted.keys():
					frappe.throw("以前的红字无法核到原销售行，请核对可冲余额")
			credited_by_line[detail] = credited_by_line.get(detail, 0) + abs(flt(row.net_amount))

	target = make_return_doc("Sales Invoice", original.name)
	kept = []
	originals = {row.name: row for row in original.items}
	for row in target.items:
		line = wanted.pop(row.sales_invoice_item, None)
		if line is None:
			continue
		source = originals[row.sales_invoice_item]
		qty = flt(line["qty"])
		if qty >= 0 or (line.get("item_code") and line["item_code"] != source.item_code):
			frappe.throw("红字数量或货品与原销售行不一致")
		row.qty = qty
		row.delivery_note = row.dn_detail = None
		row.batch_no = row.serial_and_batch_bundle = None
		if "confirmed_amount" in line:
			amount = flt(line["confirmed_amount"], 2)
			if amount <= 0 or amount > flt(flt(source.net_amount) - credited_by_line.get(source.name, 0), 2):
				frappe.throw("确认扣款超过原销售行可冲余额，或金额不完整")
			row.rate = row.price_list_rate = amount / abs(qty)
			row.discount_percentage = row.discount_amount = 0
		kept.append(row)
	if wanted or not kept:
		frappe.throw("找不到选定的原销售行")
	target.set("items", kept)
	target.update(values)
	target.update({"update_stock": 0, "ignore_pricing_rule": 1, "update_outstanding_for_self": 0,
		"update_billed_amount_in_delivery_note": 0})
	amounts = [flt(line["confirmed_amount"], 2) for line in lines if "confirmed_amount" in line]
	if amounts:
		if len(amounts) != len(lines):
			frappe.throw("同张折价红字的每行都须确认扣款金额")
		target.update({"taxes_and_charges": "", "discount_amount": 0, "additional_discount_percentage": 0,
			"disable_rounded_total": 1, "bizhub_deduction_credit": 1})
		target.set("taxes", [])
		target.flags.dont_auto_add_taxes = True
	target.bizhub_source_key = _fresh_key("Sales Invoice", key)
	target.run_method("calculate_taxes_and_totals")
	total = abs(flt(target.grand_total, 2))
	if amounts and total != flt(sum(amounts), 2):
		frappe.throw("红字总金额与确认扣款不符")
	if total > flt(flt(original.grand_total) - sum(abs(flt(doc.grand_total)) for doc in credits), 2):
		frappe.throw("红字金额超过原销售单可冲余额")
	target.insert()
	target.submit()
	if amounts and abs(flt(target.grand_total, 2)) != total:
		frappe.throw("提交后的红字金额与确认扣款不符")
	return target


def _stock_sales_return(lines, values):
	"""Use the native return mapper for the exact stock-updating invoice lines."""
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	original = frappe.get_doc("Sales Invoice", values["return_against"], for_update=True)
	if (original.docstatus != 1 or original.is_return or not original.update_stock
			or original.customer != values["customer"] or original.company != values["company"]):
		frappe.throw("原销售单不是有效的同客户出库销售单")
	target = make_return_doc("Sales Invoice", original.name)
	wanted = {row["sales_invoice_item"]: row for row in lines}
	kept = []
	for row in target.items:
		line = wanted.pop(row.sales_invoice_item, None)
		if line is None:
			continue
		if row.item_code != line["item_code"] or row.get("dn_detail") or row.get("delivery_note"):
			frappe.throw("退货行与所选销售出库行不一致")
		row.update({key: line[key] for key in ("qty", "warehouse", "batch_no", "use_serial_batch_fields")})
		row.serial_and_batch_bundle = None
		kept.append(row)
	if wanted or not kept:
		frappe.throw("找不到选定的原销售行")
	target.set("items", kept)
	target.update(values)
	target.bizhub_source_key = _fresh_key("Sales Invoice", target.get("bizhub_source_key"))
	target.run_method("calculate_taxes_and_totals")
	target.insert()
	target.submit()
	return target


def delivery_deductions(row):
	return json.loads(row.get("bizhub_billing_deductions") or "{}")


def _delivery_deduction(action, *, execute=False):
	delivery = frappe.get_doc("Delivery Note", action["name"], for_update=execute)
	row = next((item for item in delivery.items if item.name == action["line"]), None)
	if (delivery.docstatus != 1 or delivery.is_return or delivery.customer != action["customer"]
			or row is None or row.item_code != action["item_code"]):
		frappe.throw("扣重必须挂到同客户、同货品的有效原发货行")
	if action.get("withdraw") is True:
		return _withdraw_delivery_deduction(delivery, row, action, execute=execute)
	qty, source = flt(action["qty"]), str(action["source"]).strip()
	day = getdate(action["date"])
	if not source or not isfinite(qty) or qty <= 0 or day < getdate(delivery.posting_date):
		frappe.throw("请核对扣重数量、日期和来源")
	events = delivery_deductions(row)
	event = {"date": str(day), "qty": qty, "note": str(action.get("note") or "").strip()}
	if previous := events.get(source):
		if previous["date"] != event["date"] or previous["qty"] != qty:
			frappe.throw("同一来源已记扣重，改数量或日期请先更正")
		return True
	frappe.throw("商业扣重请按已提交的原销售单开具贷项。")


def _withdraw_delivery_deduction(delivery, row, action, *, execute):
	"""撤回某个来源记在这一行上的扣重（同一块从扣重改成整块退回时用）：没记过就是零变化；
	这一行已开票的要走红字。"""

	source = str(action.get("source") or "").strip()
	events = delivery_deductions(row)
	if not source or source not in events:
		return True
	if frappe.db.exists("Sales Invoice Item", {"dn_detail": row.name, "docstatus": 1, "qty": [">", 0]}):
		frappe.throw("原发货行已开票，撤扣重请走红字")
	if not execute:
		return False
	removed = events.pop(source)
	row.bizhub_billing_deductions = json.dumps(events, ensure_ascii=False, sort_keys=True) if events else None
	delivery.save()
	note = str(action.get("note") or "").strip()
	delivery.add_comment("Comment", f"撤回来源 {source} 记的扣重 {flt(removed.get('qty')):g}" + (f"：{note}" if note else ""))
	return False


# 补挂后由原生状态更新器重算的订单栏：发货单行 → 订单行已发量，销售单行 → 订单行已开票金额。
_ORDER_LINK_FIELDS = {"Delivery Note Item": ("against_sales_order", "so_detail"),
	"Sales Invoice Item": ("sales_order", "so_detail")}


def _link_order_lines(action, *, execute=False):
	"""已提交发货行补挂原订单行，返回是否已经挂好（零变化）。

	为什么：读单认不出订单行时，发货单和销售单入了账却没挂订单（12-07 有几票整行订单就是这样），
	订单一直显示已发 0，交期关注和“发货挂不上订单行”异常都关不掉；原生只能把下游销售单和发货单都作废
	重开，会把库存流水和收款、税票挂接全部重做一遍。订单关联只是两张单之间的引用，不进库存流水和总账，所以只补这两栏，
	再调原生状态更新器（和提交时同一段代码）按全部已提交单据重算订单已发、已开票和状态，超发允许量照原生校验。
	已挂了别的订单行的不改（交人核对），同客户、同货品、订单有效才挂。
	"""
	delivery = frappe.get_doc("Delivery Note", action["name"], for_update=execute)
	if (delivery.docstatus != 1 or delivery.is_return or delivery.customer != action.get("customer")
			or delivery.status == "Closed"):
		frappe.throw("只能给同客户、有效的销售发货单补挂订单行")
	lines = action.get("lines") or {}
	rows = {row.name: row for row in delivery.items}
	if not lines or not isinstance(lines, dict):
		frappe.throw("请逐行写要补挂的发货行和订单行")
	invoice_rows, pending, reserve = [], [], set()
	for dn_detail, so_detail in lines.items():
		row = rows.get(dn_detail)
		target = frappe.db.get_value("Sales Order Item", so_detail, ["parent", "item_code", "warehouse"], as_dict=True)
		if row is None or not target:
			frappe.throw(f"发货行 {dn_detail} 或订单行 {so_detail} 不存在，请重新预览")
		order = frappe.db.get_value("Sales Order", target.parent, ["docstatus", "customer", "status"], as_dict=True,
			for_update=execute)
		if (order.docstatus != 1 or order.customer != delivery.customer or order.status in ("Closed", "On Hold")
				or target.item_code != row.item_code):
			frappe.throw(f"订单行 {so_detail} 不是同客户、同货品的有效订单行，不能补挂")
		if row.so_detail and row.so_detail != so_detail:
			frappe.throw(f"发货行 {dn_detail} 已挂订单行 {row.so_detail}，和这次不同，请交人核对")
		if not row.so_detail:
			pending.append((row, target.parent, so_detail))
		reserve.add((target.item_code, target.warehouse))
		for invoice_row in frappe.get_all("Sales Invoice Item", filters={"dn_detail": dn_detail, "docstatus": 1},
				fields=["name", "parent", "sales_order", "so_detail"]):
			if invoice_row.so_detail and invoice_row.so_detail != so_detail:
				frappe.throw(f"销售单 {invoice_row.parent} 的这行已挂订单行 {invoice_row.so_detail}，和这次不同，请交人核对")
			if not invoice_row.so_detail:
				invoice_rows.append((invoice_row, target.parent, so_detail))
	stale = _stale_reserved(reserve)
	if not pending and not invoice_rows and not stale:
		return True
	if not execute:
		return False
	if not pending and not invoice_rows:
		_recompute_reserved(stale)  # 早先补挂时漏了重算预留（12-08 前的补挂）：只把预留按订单剩余重算对
		delivery.add_comment("Comment", "补挂订单行：订单行早已挂好，按原生规则重算仓库已预留")
		return False
	for row, order_name, so_detail in pending:
		frappe.db.set_value("Delivery Note Item", row.name, dict(zip(_ORDER_LINK_FIELDS["Delivery Note Item"],
			(order_name, so_detail))), update_modified=False)
	for invoice_row, order_name, so_detail in invoice_rows:
		frappe.db.set_value("Sales Invoice Item", invoice_row.name, dict(zip(_ORDER_LINK_FIELDS["Sales Invoice Item"],
			(order_name, so_detail))), update_modified=False)
	# 原生提交时就是这一步：按全部已提交单据重算订单行已发量／已开票，再按原生规则改订单状态（并做超发校验）。
	relinked = frappe.get_doc("Delivery Note", delivery.name)
	relinked.update_prevdoc_status()
	# 原生提交在改完已发量后紧跟着重算仓库“已预留”（SellingController.update_reserved_qty → 订单的 update_reserved_qty，
	# 按订单剩余没发的量重算 Bin.reserved_qty）。补挂以前漏了这一步，导致订单全部发完后仓库预留量未归零、
	# 影响库存可用量查询。只重算预留，不动库存流水。
	relinked.update_reserved_qty()
	for invoice in sorted({invoice_row.parent for invoice_row, _, _ in invoice_rows}):
		doc = frappe.get_doc("Sales Invoice", invoice)
		doc.update_prevdoc_status()
		doc.update_reserved_qty()  # 原生只对“同时出库”的销售单重算，其余不动
		if not doc.is_return:
			# 原生销售单提交时紧跟着这一步：零金额订单（单价 0）按数量算开票进度，不然按金额算永远 0%、一直“待开票”
			# （12-07 补挂后两张零价订单就这样）。
			doc.update_billing_status_for_zero_amount_refdoc("Sales Order")
	note = str(action.get("note") or "").strip()
	linked = "、".join(f"第 {row.idx} 行→{order_name}" for row, order_name, _ in pending) or "发货行已挂，补销售单行"
	delivery.add_comment("Comment", f"补挂订单行：{linked}" + (f"。{note}" if note else ""))
	return False


def _stale_reserved(pairs):
	"""仓库“已预留”和原生按订单剩余没发的量算出来的对不上的（货品, 仓库）。"""
	from erpnext.stock.stock_balance import get_reserved_qty

	return [(item, warehouse) for item, warehouse in sorted(pairs) if item and warehouse
		and flt(frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "reserved_qty"))
		!= flt(get_reserved_qty(item, warehouse))]


def _recompute_reserved(pairs):
	"""原生订单 update_reserved_qty 里的同一步：按订单剩余没发的量写回仓库已预留。"""
	from erpnext.stock.stock_balance import get_reserved_qty, update_bin_qty

	for item, warehouse in pairs:
		update_bin_qty(item, warehouse, {"reserved_qty": get_reserved_qty(item, warehouse)})


def _invoice_from(action: dict, created: dict, created_docs: dict):
	"""从来源行开一张销售单：发货单行走自带“从发货单生成”，订单行（不出发货单的，如期初未开票）走自带“从订单生成”，
	拼进同一张；只留要开的那几行，数量、单价按给的（不给单价照来源行）。开超（比来源行还没开的多）、几个来源不是同一客户都拦。"""
	lines = _resolve(action.get("lines") or [], created, created_docs)
	if _invoice_doctype(action) == "Purchase Invoice":
		if any(line.get("pr_detail") for line in lines):
			if len(lines) != 1 or lines[0].get("po_detail"):
				frappe.throw("从收货单开应付单要指定一条收货行")
			return _purchase_invoice_from_receipt(lines, action.get("doc") or {})
		return _purchase_invoice_from(lines, action.get("doc") or {})
	if any(line.get("sales_invoice_item") for line in lines):
		values = action.get("doc") or {}
		return (_stock_sales_return if values.get("update_stock") else _credit_sales_return)(lines, values)
	from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice as from_order
	from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice as from_delivery

	if not lines:
		frappe.throw("开销售单要给来源行")
	wanted, parents = {}, []
	for line in lines:
		field = "dn_detail" if line.get("dn_detail") else "so_detail" if line.get("so_detail") else None
		if field is None:
			frappe.throw("来源行要写发货单行（dn_detail）或订单行（so_detail）")
		child = "Delivery Note Item" if field == "dn_detail" else "Sales Order Item"
		parent = frappe.db.get_value(child, line[field], "parent")
		if not parent:
			frappe.throw("来源行不存在 " + str(line[field]))
		wanted[(field, line[field])] = line
		if (field, parent) not in parents:
			parents.append((field, parent))
	target = None
	for field, parent in parents:
		target = (from_delivery if field == "dn_detail" else from_order)(parent, target_doc=target)
	kept = []
	for row in target.items:
		key = ("dn_detail", row.dn_detail) if row.get("dn_detail") else ("so_detail", row.get("so_detail"))
		line = wanted.pop(key, None)
		if line is None:
			continue
		qty = flt(line.get("qty") if line.get("qty") is not None else row.qty)
		# 退货发货单（原生 is_return）生成的是退货销售单，数量为负：按绝对值核“还能开多少”
		if not qty or (qty > 0) != (flt(row.qty) > 0) or abs(qty) > abs(flt(row.qty)) + 1e-9:
			frappe.throw(f"{row.item_name or row.item_code} 还能开 {flt(row.qty)}，这次要开 {qty}")
		row.qty = qty
		if line.get("rate") is not None:
			row.rate = row.price_list_rate = flt(line["rate"])
		if original_item := line.get("return_invoice_item"):
			original_name = (action.get("doc") or {}).get("return_against")
			original = frappe.get_doc("Sales Invoice", original_name, for_update=True)
			original_row = next((item for item in original.items if item.name == original_item), None)
			origin_detail = frappe.db.get_value("Delivery Note Item", row.dn_detail, "dn_detail")
			if (not target.is_return or original.docstatus != 1 or original.is_return
					or original.customer != target.customer or original.company != target.company
					or original_row is None or not origin_detail or original_row.dn_detail != origin_detail
					or row.item_code != original_row.item_code):
				frappe.throw("贷项行与所选原销售行不一致")
			stock_qty = qty * flt(row.conversion_factor)
			row.qty = stock_qty / flt(original_row.conversion_factor)
			row.uom = original_row.uom
			row.conversion_factor = original_row.conversion_factor
			row.rate = row.price_list_rate = original_row.rate
			row.sales_invoice_item = original_item
		kept.append(row)
	if wanted:
		frappe.throw("这几行已经开完票或不属于这张单：" + "、".join(str(key[1]) for key in wanted))
	customers = {frappe.db.get_value("Delivery Note" if field == "dn_detail" else "Sales Order", parent, "customer")
		for field, parent in parents}
	if len(customers) != 1:
		frappe.throw("几个来源不是同一个客户，不能开在一张销售单上")
	if not kept:
		frappe.throw("所选发货行已按扣重结清，没有剩余可开数量")
	target.set("items", kept)
	# 来源单的条款（如期初订单上的估价说明）不带到销售单上；要写条款由调用方在 doc 里给。
	# 不带税表：销售收入不拆增值税、含税整笔记（A1 第 2 条，总管 11-18 选 A），来源单上有税表也不带过来。
	target.update({"tc_name": "", "terms": "", "taxes_and_charges": ""})
	target.set("taxes", [])
	# 付款条件照留（客户／公司默认“180 天”）；来源单抄来的付款计划是按来源单日期算的，清掉让它按这张销售单的日期重算到期日。
	target.update(dict(action.get("doc") or {}, ignore_pricing_rule=1, update_stock=0))
	_redo_due_date(target)
	target.bizhub_source_key = _fresh_key("Sales Invoice", target.get("bizhub_source_key"))
	if target.get("is_return") and not target.get("return_against"):
		# 退货：挂回原销售单＝退货发货单指回的原发货单开出的那张（原生没带上时按发货单补）
		originals = {frappe.db.get_value("Delivery Note", parent, "return_against") for field, parent in parents
			if field == "dn_detail"}
		found = {frappe.db.get_value("Sales Invoice Item", {"delivery_note": dn, "docstatus": 1}, "parent")
			for dn in originals if dn}
		found.discard(None)
		if len(found) == 1:
			target.return_against = found.pop()
	if target.get("is_return") and not target.get("return_against"):
		target.update_outstanding_for_self = 1   # 认不出原单：退货单自己记负欠款，不报错
	target.run_method("set_missing_values")
	target.run_method("calculate_taxes_and_totals")
	target.insert()
	target.submit()
	return target


PURCHASE_RECEIPT_LINKS = {
	"Purchase Invoice": ("purchase_invoice", "purchase_invoice_item"),
	"Purchase Order": ("purchase_order", "purchase_order_item"),
}


def _purchase_receipts(doctype, name):
	field, _row_field = PURCHASE_RECEIPT_LINKS[doctype]
	names = frappe.get_all("Purchase Receipt Item", filters={field: name, "docstatus": 1},
		pluck="parent", distinct=True)
	return [frappe.get_doc("Purchase Receipt", receipt) for receipt in sorted(names)]


def _copy_receipt_bundles(receipt, transaction="Inward"):
	from erpnext.stock.serial_batch_bundle import SerialBatchCreation

	for row in receipt.items:
		for field, warehouse in (("serial_and_batch_bundle", row.warehouse),
				("rejected_serial_and_batch_bundle", row.get("rejected_warehouse"))):   # 发货单行没有拒收仓库
			if not row.get(field):
				continue
			bundle = SerialBatchCreation({
				"item_code": row.item_code, "serial_and_batch_bundle": row.get(field),
				"warehouse": warehouse, "type_of_transaction": transaction, "do_not_save": True,
				"posting_date": receipt.posting_date, "posting_time": receipt.posting_time,
			}).duplicate_package()
			bundle.voucher_detail_no = None
			bundle.insert()
			row.set(field, bundle.name)


def receipt_batch(row):
	"""Return a single original batch, preserving bundles with multiple batches."""
	if row.get("batch_no"):
		return row.get("batch_no")
	bundle = row.get("serial_and_batch_bundle")
	if bundle:
		batches = set(frappe.get_all("Serial and Batch Entry",
			filters={"parent": bundle}, pluck="batch_no"))
		if len(batches) == 1:
			return batches.pop()


def carry_receipt_row(before, after, *, copy_rate=True) -> None:
	"""Carry batch and serial identity only while the receipt's item stays the same."""
	if before.get("item_code") != after.get("item_code"):
		after.update({"use_serial_batch_fields": 0, "batch_no": None, "serial_no": None,
			"serial_and_batch_bundle": None, "rejected_serial_and_batch_bundle": None})
	else:
		batch = receipt_batch(before)
		serial = before.get("serial_no")
		bundle = before.get("serial_and_batch_bundle")
		if batch and bundle and not serial:
			serial = "\n".join(filter(None, frappe.get_all("Serial and Batch Entry",
				filters={"parent": bundle}, pluck="serial_no")))
		if batch or (before.get("use_serial_batch_fields") and serial):
			after.update({"use_serial_batch_fields": 1, "batch_no": batch, "serial_no": serial,
				"serial_and_batch_bundle": None})
		else:
			after.update({"serial_and_batch_bundle": bundle})
		after.update({"rejected_serial_and_batch_bundle": before.get("rejected_serial_and_batch_bundle")})
	if copy_rate:
		_receipt_row_rate(after)


def _receipt_row_rate(after):
	for child, field in (("Purchase Order Item", "purchase_order_item"), ("Purchase Invoice Item", "purchase_invoice_item")):
		if after.get(field):
			rate = frappe.db.get_value(child, after.get(field), "rate")
			if rate is not None:
				after.update({"rate": rate, "price_list_rate": rate})
			break


def _copy_purchase_receipt(receipt, old, changes):
	"""Read the live receipt and its bundles before cancellation can clear them."""
	field, row_field = PURCHASE_RECEIPT_LINKS[old.doctype]
	copy = frappe.copy_doc(receipt)
	copy.amended_from = receipt.name
	copy.bizhub_source_key = receipt.get("bizhub_source_key")
	copy.set_posting_time = 1
	for before, after in zip(receipt.items, copy.items):
		if before.get(field) == old.name:
			change = changes.get(before.get(row_field), {})
			after.item_code = change.get("item_code", before.item_code)
		carry_receipt_row(before, after, copy_rate=False)
	_copy_receipt_bundles(copy)
	return copy


def _restore_purchase_receipt(copy, old, new):
	from bizhub_erp.money_common import _identity_of, _source_key

	field, row_field = PURCHASE_RECEIPT_LINKS[old.doctype]
	rows = {before.name: after for before, after in zip(old.items, new.items)}
	if all(row.get(field) == old.name for row in copy.items):
		copy.supplier = new.supplier
	for after in copy.items:
		if after.get(field) == old.name:
			row = rows[after.get(row_field)]
			after.update({field: new.name, row_field: row.name, "item_code": row.item_code,
				"uom": row.uom, "conversion_factor": row.conversion_factor})
		_receipt_row_rate(after)
	identity = _identity_of(copy.bizhub_source_key) or f"bizhub:procurement_money:receipt:{copy.amended_from}"
	key = _source_key({"source_key": identity}, "Purchase Receipt",
		{"from": copy.amended_from, "purchase": new.name, "purchase_key": new.get("bizhub_source_key")})
	copy.bizhub_source_key = _fresh_key("Purchase Receipt", key)
	_insert_amended(copy)
	copy.submit()


def invoice_delivery_rates(invoice, changes=None) -> list:
	"""销售单挂着发货单的行里，发货单行单价和销售单（改后）单价不一样的，两边的价都列出来。
	两边本来就可以不同（如按税票价开销售单、发货单记发货价），对不对齐由改的人挑，不自动对齐。"""
	pairs = []
	for row in invoice.items:
		change = (changes or {}).get(row.name) or {}
		rate = flt(change["rate"]) if change.get("rate") is not None else flt(row.rate)
		delivery_rate = frappe.db.get_value("Delivery Note Item", row.dn_detail, "rate") if row.get("dn_detail") else None
		if delivery_rate is not None and flt(delivery_rate) != rate:
			pairs.append({"sales_invoice_item": row.name, "delivery_note": row.delivery_note, "dn_detail": row.dn_detail,
				"delivery_rate": flt(delivery_rate), "invoice_rate": rate})
	return pairs


def _insert_amended(doc):
	"""插入作废＋修订出来的新单。ERPNext 插修订单时自带把原单附件再存一份，子目录里的原图会另复制成新文件
	（磁盘上多一份）；这里改成新单只挂原单附件的引用，指同一个文件。"""
	def link_attachments():
		for item in frappe.get_all("File", filters={"attached_to_doctype": doc.doctype, "attached_to_name": doc.amended_from},
				fields=["file_url", "file_name", "is_private", "folder", "content_hash", "file_size"]):
			attachment = frappe.get_doc({"doctype": "File", "file_url": item.file_url, "file_name": item.file_name,
				"attached_to_doctype": doc.doctype, "attached_to_name": doc.name, "is_private": item.is_private,
				"content_hash": item.content_hash, "file_size": item.file_size, "folder": item.folder or "Home/Attachments"})
			attachment.flags.copy_from_existing_file = True   # 同 _insert_attachment：只挂引用，不读出来另存
			attachment.insert(ignore_permissions=True)

	doc.copy_attachments_from_amended_from = link_attachments
	_prepare_voucher(doc)
	doc.insert()


def _copy_invoice_deliveries(invoice, changes):
	"""改的人选了发货单单价跟着销售单：作废前先照现在的样子抄好发货单（批次包作废会清掉），换成销售单（改后）的单价。"""
	rates = {}
	for pair in invoice_delivery_rates(invoice, changes):
		rates.setdefault(pair["delivery_note"], {})[pair["dn_detail"]] = pair["invoice_rate"]
	copies = []
	for delivery_name in sorted(rates):
		delivery = frappe.get_doc("Delivery Note", delivery_name)
		if delivery.docstatus != 1:
			frappe.throw("销售单挂的发货单不是有效单 " + delivery_name)
		copy = frappe.copy_doc(delivery)
		copy.amended_from = delivery.name
		copy.set_posting_time = 1
		copy.per_billed = 0
		for before, after in zip(delivery.items, copy.items):
			after.billed_amt = 0
			if before.name in rates[delivery_name]:
				after.rate = after.price_list_rate = rates[delivery_name][before.name]
				after.discount_percentage = after.discount_amount = after.margin_rate_or_amount = 0
			if after.get("use_serial_batch_fields"):
				after.serial_and_batch_bundle = None   # 按行上的批号提交时由 ERPNext 重建
		_copy_receipt_bundles(copy, "Outward")
		copies.append((delivery, copy))
	return copies


def _redo_invoice_deliveries(copies, cancelled) -> dict:
	"""销售单作废后再作废原发货单、提交修订的发货单；回 {原发货行: (新发货单, 新发货行)} 给新销售单改挂。"""
	moved = {}
	for delivery, copy in copies:
		delivery.reload()   # 销售单作废回写了开票进度，按最新那一版作废
		delivery.cancel()
		cancelled.append(delivery.name)
		copy.bizhub_source_key = _fresh_key("Delivery Note", copy.get("bizhub_source_key"))
		_insert_amended(copy)
		copy.submit()
		moved.update({before.name: (copy.name, after.name) for before, after in zip(delivery.items, copy.items)})
	return moved


def _vat_mode(action: dict, execute: bool = False) -> bool:
	"""销售单开不开票（栏位登记里放开了提交后可改）：销售单和它挂的发货单行一起改，不作废。
	``execute=False`` 只判断是不是已经是这样。"""
	if action.get("doctype") != "Sales Invoice":
		frappe.throw("改开不开票只给销售单用")
	flag = 1 if action.get("no_vat_invoice") else 0
	invoice = frappe.get_doc("Sales Invoice", action["name"])
	if invoice.docstatus != 1:
		frappe.throw("只有已提交的销售单能改开不开票 " + str(action["name"]))
	rows = {}
	for item in invoice.items:
		if item.get("delivery_note") and item.get("dn_detail"):
			rows.setdefault(item.delivery_note, set()).add(item.dn_detail)
	deliveries = [frappe.get_doc("Delivery Note", delivery_name) for delivery_name in sorted(rows)]
	same = int(invoice.get("bizhub_no_vat_invoice") or 0) == flag and all(
		int(row.get("bizhub_no_vat_invoice") or 0) == flag
		for delivery in deliveries for row in delivery.items if row.name in rows[delivery.name])
	if execute and not same:
		basis = str(action.get("basis") or "").strip()
		for delivery in deliveries:
			for row in delivery.items:
				if row.name in rows[delivery.name]:
					row.bizhub_no_vat_invoice = flag
					row.bizhub_no_vat_invoice_basis = basis if flag else None
			delivery.save()
		invoice.bizhub_no_vat_invoice = flag
		invoice.save()
	return same


def _amend(action: dict, created: dict, created_docs: dict, cancelled: list):
	"""作废后在同一事务修订，恢复付款和采购收货。"""
	doctype, name = action.get("doctype"), _resolve(action["name"], created, created_docs)
	is_purchase = doctype in PURCHASE_RECEIPT_LINKS
	if doctype not in ("Sales Invoice", *PURCHASE_RECEIPT_LINKS):
		frappe.throw("只能修订销售单、采购应付单或采购订单")
	old = frappe.get_doc(doctype, name, for_update=True)
	if old.docstatus != 1:
		frappe.throw("只有已提交的单据能修订 " + str(name))
	payments = _snapshot_payment_references(old, action.get("doc"))
	receipts = _purchase_receipts(doctype, name) if is_purchase else []
	row_field = "row" if is_purchase else "sales_invoice_item"
	changes = {row[row_field]: row for row in action.get("items") or []}
	receipt_copies = [_copy_purchase_receipt(receipt, old, changes) for receipt in receipts] if not action.get("replace_receipts") else []
	delivery_copies = _copy_invoice_deliveries(old, changes) if doctype == "Sales Invoice" and action.get("align_delivery_rates") else []
	for receipt in receipts:
		receipt.cancel()
		cancelled.append(receipt.name)
	if receipts:
		old.reload()   # 撤收货单会回写原单的到货进度，作废前按最新的那一版来（不然 ERPNext 报“打开后被改过”）
	if doctype in ("Sales Invoice", "Purchase Invoice"):
		with _allowing_vat_invoice_replacement(doctype, old.name):
			old.cancel()
	else:
		old.cancel()
	cancelled.append(old.name)
	moved_rows = _redo_invoice_deliveries(delivery_copies, cancelled)
	new = frappe.copy_doc(old)
	new.amended_from = old.name
	for row in new.items:
		if row.get("dn_detail") in moved_rows:
			row.delivery_note, row.dn_detail = moved_rows[row.dn_detail]
	receipt_rate = None
	for old_row, new_row in zip(old.items, new.items):
		row = changes.pop(old_row.name, None)
		if row is None:
			continue
		for field in ("item_code", "description", "uom"):
			if is_purchase and field in row:
				new_row.set(field, row[field])
		if is_purchase and any(field in row and row[field] != old_row.get(field) for field in ("uom", "item_code")):
			new_row.conversion_factor = None
		if row.get("qty") is not None:
			new_row.qty = flt(row["qty"])
		if row.get("rate") is not None:
			new_row.rate = new_row.price_list_rate = flt(row["rate"])
			if doctype == "Purchase Invoice" and len(new.items) == 1 and not old.get("update_stock") and new_row.get("pr_detail"):
				receipt_rate = row["rate"]
	if changes:
		frappe.throw("这几行不在原单上：" + "、".join(changes))
	new.update(dict(action.get("doc") or {}, ignore_pricing_rule=1))
	expected_total = _set_receipt_invoice_price(new, new.items[0], receipt_rate) if receipt_rate is not None else None
	_redo_due_date(new)   # 金额、日期可能变了：付款计划、到期日按付款条件重算
	if is_purchase:
		if "remarks" not in action["doc"]:
			new.remarks = old.remarks
		if doctype == "Purchase Invoice":
			new.bill_no = old.bill_no
			if "bill_date" not in action["doc"]:
				new.bill_date = old.bill_date
		new.bizhub_source_key = _fresh_key(doctype, new.get("bizhub_source_key"))
		new.run_method("set_missing_values")
	new.run_method("calculate_taxes_and_totals")
	_submit_revision(new)
	_check_receipt_invoice_total(new, expected_total)
	_restore_payment_references(new, payments, strict_full=is_purchase)
	for copy in receipt_copies:
		_restore_purchase_receipt(copy, old, new)
	return new


def _vat_allocations(action: dict, execute: bool = False) -> bool:
	"""保留未改变的匹配行，只在税票自身保存并验证分配。"""
	from collections import Counter

	if action.get("doctype") != "VAT Invoice":
		frappe.throw("改分配只给增值税发票用")
	doc = frappe.get_doc("VAT Invoice", action["name"], for_update=execute)

	def key(row):
		return row.get("reference_doctype"), row.get("reference_name"), round(flt(row.get("allocated_amount")), 2)

	rows = action.get("allocations") or []
	wanted = Counter(key(row) for row in rows)
	if action.get("merge"):
		targets = {item[:2] for item in wanted}
		wanted.update(key(row) for row in doc.allocations if key(row)[:2] not in targets)
	current = Counter(key(row) for row in doc.allocations)
	if current == wanted:
		return True
	if execute:
		for row in list(doc.allocations):
			value = key(row)
			if wanted[value]:
				wanted[value] -= 1
			else:
				doc.remove(row)
		for (doctype, name, amount), count in wanted.items():
			for _ in range(count):
				doc.append("allocations", {"reference_doctype": doctype, "reference_name": name, "allocated_amount": amount})
		doc.save()
	return False


VAT_FACE_FIELDS = ("item_code", "printed_item_name", "weight_g", "line_net_amount", "line_tax_amount", "receipt_no", "rt_line")


def vat_face_rows(rows) -> list:
	# 行可能是请求里的字典，也可能是单据上的子表行：一律用 get 取
	return [tuple(round(flt(row.get(field)), 6) if field in ("weight_g", "line_net_amount", "line_tax_amount")
		else str(row.get(field) or "") for field in VAT_FACE_FIELDS) for row in rows or []]


def _vat_face_lines(action: dict, execute: bool = False) -> bool:
	"""改一张增值税发票的整份票面货品行（提交后可改，同分配行）。``execute=False`` 只判断是不是已经是这样。"""
	if action.get("doctype") != "VAT Invoice":
		frappe.throw("改票面行只给增值税发票用")
	doc = frappe.get_doc("VAT Invoice", action["name"])
	rows = [{field: row.get(field) for field in VAT_FACE_FIELDS if row.get(field) not in (None, "")}
		for row in action.get("face_lines") or []]
	same = vat_face_rows(doc.face_lines) == vat_face_rows(rows)
	if execute and not same:
		doc.set("face_lines", rows)
		doc.save()
	return same


def _comment(action: dict, created: dict, created_docs: dict | None = None, execute: bool = False) -> bool:
	"""时间线记一句；同一张单同样文字已记过就不再记。``execute=False`` 只判断记过没有。"""
	name = _resolve(action["name"], created, created_docs)
	note = str(action.get("note") or "").strip()
	if not note:
		return True
	if str(name).startswith("$") or not frappe.db.exists(action["doctype"], name):
		if execute:
			frappe.throw("要记备注的单不存在 " + str(name))
		return False
	return _timeline_note(action["doctype"], name, note, execute=execute)


_MARKDOWN_ACTIVE = re.compile(r"([\\`*_])")
_TIMELINE_TAG = re.compile(r"""(</?[a-zA-Z][\w:-]*(?=[\s/>])(?:[^<>"']|"[^"]*"|'[^']*')*>)""")


def _timeline_note(doctype: str, name: str, note: str, *, execute: bool) -> bool:
	"""时间线记一句（记过就不再记）。时间线按 markdown 显示评论（get_docinfo 里 frappe.utils.markdown），规格里的“*”
	会被吃掉、排成斜体（“9*9*5”显示成斜体的“995”）：存之前把 markdown 的格式字符转义，人看到的就是原文。
	同一张单上已有没转义的旧版（转义前写的）就原地改成转义后的，不再加一条。返回“已经记好了”。"""
	# 标签属性可带原始 JSON；Markdown 转义只用于人看的正文。
	parts = _TIMELINE_TAG.split(note)
	parts[::2] = [_MARKDOWN_ACTIVE.sub(r"\\\1", text) for text in parts[::2]]
	stored = "".join(parts)
	filters = {"reference_doctype": doctype, "reference_name": name, "comment_type": "Comment"}
	if frappe.db.exists("Comment", {**filters, "content": stored}):
		return True
	previous = {note, _MARKDOWN_ACTIVE.sub(r"\\\1", note)}
	previous.discard(stored)
	old = previous and frappe.db.get_value("Comment", {**filters, "content": ["in", sorted(previous)]}, "name")
	if execute:
		if old:
			frappe.db.set_value("Comment", old, "content", stored)
		else:
			frappe.get_doc(doctype, name).add_comment("Comment", stored)
	return False


def _active_by_key(doctype: str, key: str) -> str | None:
	"""这个来源键现在的有效单：键本身，或作废后照原样重建时加了 ``~n`` 的那张（和后端 ``base_key`` 同一认法）。"""
	name = frappe.db.get_value(doctype, {"bizhub_source_key": key, "docstatus": 1}, "name")
	if name:
		return name
	for row in frappe.get_all(doctype, filters={"bizhub_source_key": ["like", f"{key}~%"], "docstatus": 1},
			fields=["name", "bizhub_source_key"]):
		if row.bizhub_source_key.split("~", 1)[0] == key:
			return row.name
	return None


def _fresh_key(doctype: str, key: str | None) -> str | None:
	"""来源键已被作废的单占着（唯一约束）：照后端 ``_fresh_key`` 的写法加 ``~n`` 另起，作废后照原样再建能建出来。"""
	if not key or not frappe.db.exists(doctype, {"bizhub_source_key": key}):
		return key
	if frappe.db.exists(doctype, {"bizhub_source_key": key, "docstatus": ["!=", 2]}):
		return key        # 占着的是有效单（或草稿）：不另起，照旧让唯一约束拦，免得造出重复单
	n = 1
	while frappe.db.exists(doctype, {"bizhub_source_key": f"{key}~{n}"}):
		n += 1
	return f"{key}~{n}"
