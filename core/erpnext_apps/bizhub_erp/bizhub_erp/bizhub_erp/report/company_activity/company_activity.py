"""公司动态：这几天提交、作废、更正的正式单据，一件业务一行（发票并上发货或收货、作废修订折叠、库存单按来源合并），
补记（这几天补录的前几天的业务、更正旧账）单独一组排在后面。

页面和总管读同一份（页面取数合同，所有者 12-12，#4271）：算法在 bizhub_erp.company_activity 和企业钩子里。
筛选：from_date、to_date（默认今天，最多 31 天，按业务日）；date_basis=recorded_at 改按登记日算（这几天登记了什么，
大屏“今日 AI 工作量”用，不分补记）；activity_ref 只查那一件。只回当前用户有读权限的单据。
每行除了平铺的列，还带页面要的结构：native_document（原单）、related_documents（并进来的关联单）、facts_tables、
source_keys（来源消息）、activity_tags、screen_text（大屏一行）。顶部汇总当天和补记件数；有来源没读到时 message 提示。
"""

import frappe
from frappe.utils import getdate, nowdate

from bizhub_erp.company_activity import read_activity

COLUMNS = [
	{"fieldname": field, "label": label, "fieldtype": kind, "width": width}
	for field, label, kind, width in (
		("business_date", "业务日", "Date", 95), ("recorded_at", "登记时间", "Data", 170), ("period", "归属", "Data", 60),
		("tag_label", "类别", "Data", 80), ("party", "往来方", "Data", 160), ("headline", "标题", "Data", 320),
		("tags", "标签", "Data", 120), ("belt_amount", "金额", "Currency", 110), ("version", "版本", "Data", 60),
		("document", "来源单据", "Data", 220), ("activity_ref", "编号", "Data", 260),
	)
]
_VERSIONS = {"cancelled": "作废", "amended": "更正", "field_changed": "更正"}


def _flat(item, late):
	doc = (item.get("native_document") or {}).get("doc") or {}
	native = item.get("native_document") or {}
	return {
		**item, "late": int(late), "period": "补记" if late else "当天",
		"party": doc.get("customer_name") or doc.get("supplier_name") or doc.get("party_name")
		or doc.get("customer") or doc.get("supplier") or doc.get("party") or "",
		"headline": item.get("headline") or item.get("title") or "",
		"tags": " · ".join(item.get("activity_tags") or ()),
		"version": _VERSIONS.get(item.get("action"), "登记"),
		"document": f"{native['doctype']} {doc.get('name')}" if native else "",
	}


def execute(filters=None):
	filters = frappe._dict(filters or {})
	first = getdate(filters.from_date) if filters.from_date else getdate(nowdate())
	last = getdate(filters.to_date) if filters.to_date else first
	regular, late, states = read_activity(from_date=first, to_date=last, activity_ref=filters.activity_ref,
										  by_registration=filters.date_basis == "recorded_at")
	rows = [_flat(item, False) for item in regular] + [_flat(item, True) for item in late]
	summary = [
		{"value": len(regular), "label": "当天", "datatype": "Int"},
		{"value": len(late), "label": "补记", "datatype": "Int"},
	]
	missing = [key for key, state in states.items() if state["status"] != "ok"]
	message = "部分动态没读到" if missing else None
	return COLUMNS, rows, message, None, summary
