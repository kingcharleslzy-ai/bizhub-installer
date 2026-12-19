"""销售应收区间：一段日期里本公司卖了多少钱，大屏“本月应收”“本年应收”和点开的明细读这一张。

口径（总管 11-18 定）：本期有效销售单行（按开单日；红字退货是负数，照样算进去冲减；标估价的另记）
＋本期发货单里还没开完票的行（行金额减已开票金额；行上没价的按它连着的销售订单行单价）。
为什么含发货未开票：有的客户开票才确认应收，按出货就算进当期，不用等开票。
货品类别照企业包 ``bizhub_profile_pack.salesCategories``（显示名对 ERPNext 货品分组，分组连下级，和网页“销售按品类看”
同一份）；不在任何分组里记“未分组”，没配企业包就全记“未分组”。

页面和总管读同一份（页面取数合同，所有者 12-12，#4271）：这套算法原来只在后台，搬到这里后后台改读本报表。
筛选：company（默认本站默认公司）、from_date、to_date（默认本月）。每行一条销售单行或未开票发货单行；
顶部汇总给开票、红字退货、发货未开票、合计、其中估价、各类别、张数。只读当前用户有权看的单据。
"""

import frappe
from erpnext import get_default_company
from frappe.utils import flt, get_first_day, get_last_day, getdate, nowdate

UNGROUPED = "未分组"
COLUMNS = [
	{"fieldname": field, "label": label, "fieldtype": kind, "width": width, **({"options": options} if options else {})}
	for field, label, kind, width, options in (
		("voucher_type", "来源", "Data", 110, None), ("voucher_no", "单号", "Dynamic Link", 170, "voucher_type"),
		("posting_date", "日期", "Date", 95, None), ("customer", "客户", "Link", 130, "Customer"),
		("customer_name", "客户名", "Data", 160, None), ("item_code", "货品", "Link", 160, "Item"),
		("item_name", "品名", "Data", 160, None), ("qty", "数量", "Float", 80, None), ("uom", "单位", "Data", 60, None),
		("rate", "单价", "Currency", 100, None), ("amount", "金额", "Currency", 110, None),
		("category", "类别", "Data", 80, None), ("is_return", "红字退货", "Check", 70, None),
		("estimated", "估价", "Check", 60, None), ("priced_by_order", "按订单价", "Check", 70, None),
	)
]


def _categories():
	pack = frappe.conf.get("bizhub_profile_pack") or {}
	return {row["label"]: row["itemGroup"] for row in pack.get("salesCategories") or ()
			if row.get("label") and row.get("itemGroup")}


def _item_categories(categories):
	groups = {}
	for label, item_group in categories.items():
		for name in frappe.get_list("Item", filters=[["item_group", "descendants of (inclusive)", item_group]],
									pluck="name", limit_page_length=0, order_by="name asc"):
			groups.setdefault(name, label)
	return groups


def read_window(company, first, last):
	window = [["company", "=", company], ["docstatus", "=", 1], ["posting_date", "between", [first, last]]]
	invoice_lines = frappe.get_list("Sales Invoice", filters=window, fields=[
		"name", "customer", "customer_name", "posting_date", "is_return", "bizhub_estimated",
		"`tabSales Invoice Item`.item_code as item_code", "`tabSales Invoice Item`.item_name as item_name",
		"`tabSales Invoice Item`.qty as qty", "`tabSales Invoice Item`.amount as amount",
		"`tabSales Invoice Item`.uom as uom", "`tabSales Invoice Item`.rate as rate"],
		order_by="posting_date asc, name asc, `tabSales Invoice Item`.idx asc", limit_page_length=0)
	delivery_lines = frappe.get_list("Delivery Note", filters=[*window, ["per_billed", "<", 100]], fields=[
		"name", "customer", "customer_name", "posting_date",
		"`tabDelivery Note Item`.item_code as item_code", "`tabDelivery Note Item`.item_name as item_name",
		"`tabDelivery Note Item`.qty as qty", "`tabDelivery Note Item`.uom as uom", "`tabDelivery Note Item`.rate as rate",
		"`tabDelivery Note Item`.amount as amount", "`tabDelivery Note Item`.billed_amt as billed_amt",
		"`tabDelivery Note Item`.so_detail as so_detail"],
		order_by="posting_date asc, name asc, `tabDelivery Note Item`.idx asc", limit_page_length=0)
	# 发货单行上没价时按连着的销售订单行单价算（总管 11-18：发了货就算钱，价从订单来）。
	wanted = sorted({row.so_detail for row in delivery_lines if row.so_detail and not flt(row.amount)})
	order_rates = {}
	if wanted:
		order_rates = {row.so_detail: flt(row.rate) for row in frappe.get_list("Sales Order", fields=[
			"`tabSales Order Item`.name as so_detail", "`tabSales Order Item`.rate as rate"],
			filters=[["Sales Order Item", "name", "in", wanted]], limit_page_length=0)}
	categories = _categories()
	groups = _item_categories(categories)
	rows = [{
		"voucher_type": "Sales Invoice", "voucher_no": row.name, "posting_date": row.posting_date, "customer": row.customer,
		"customer_name": row.customer_name or row.customer, "item_code": row.item_code, "item_name": row.item_name,
		"qty": flt(row.qty), "uom": row.uom, "rate": flt(row.rate), "amount": flt(row.amount),
		"category": groups.get(row.item_code, UNGROUPED), "is_return": int(bool(row.is_return)),
		"estimated": int(bool(row.bizhub_estimated)), "priced_by_order": 0,
	} for row in invoice_lines]
	for row in delivery_lines:
		priced_by_order = not flt(row.amount)
		amount = flt(row.amount) or flt(row.qty) * order_rates.get(row.so_detail, 0)
		left = flt(amount - flt(row.billed_amt), 2)
		if left:
			rows.append({
				"voucher_type": "Delivery Note", "voucher_no": row.name, "posting_date": row.posting_date,
				"customer": row.customer, "customer_name": row.customer_name or row.customer,
				"item_code": row.item_code, "item_name": row.item_name, "qty": flt(row.qty), "uom": row.uom,
				"rate": order_rates.get(row.so_detail, 0) if priced_by_order else flt(row.rate), "amount": left,
				"category": groups.get(row.item_code, UNGROUPED), "is_return": 0, "estimated": 0,
				"priced_by_order": int(priced_by_order),
			})
	return rows, list(categories)


def summarize(rows, labels):
	invoices = [row for row in rows if row["voucher_type"] == "Sales Invoice"]
	invoiced = flt(sum(row["amount"] for row in invoices if not row["is_return"]), 2)
	returned = flt(sum(row["amount"] for row in invoices if row["is_return"]), 2)
	unbilled = flt(sum(row["amount"] for row in rows if row["voucher_type"] == "Delivery Note"), 2)
	by_category = dict.fromkeys(labels, 0.0)
	for row in rows:
		by_category[row["category"]] = by_category.get(row["category"], 0.0) + row["amount"]
	return [
		{"value": invoiced, "label": "开票", "datatype": "Currency"},
		{"value": returned, "label": "红字退货", "datatype": "Currency"},
		{"value": unbilled, "label": "发货未开票", "datatype": "Currency"},
		{"value": flt(invoiced + returned + unbilled, 2), "label": "合计", "datatype": "Currency"},
		{"value": flt(sum(row["amount"] for row in invoices if row["estimated"]), 2), "label": "其中估价", "datatype": "Currency"},
		*({"value": flt(value, 2), "label": label, "datatype": "Currency"} for label, value in by_category.items()),
		{"value": len({row["voucher_no"] for row in invoices if not row["is_return"]}), "label": "销售单张数", "datatype": "Int"},
		{"value": len({row["voucher_no"] for row in rows if row["voucher_type"] == "Delivery Note"}), "label": "发货单张数", "datatype": "Int"},
	]


def execute(filters=None):
	filters = frappe._dict(filters or {})
	company = filters.company or get_default_company()
	first = getdate(filters.from_date) if filters.from_date else getdate(get_first_day(nowdate()))
	last = getdate(filters.to_date) if filters.to_date else getdate(get_last_day(nowdate()))
	rows, labels = read_window(company, first, last)
	return COLUMNS, rows, None, None, summarize(rows, labels)
