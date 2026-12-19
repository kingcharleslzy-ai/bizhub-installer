"""账期统一 180 天（T9，所有者 11-17 定：基本没有固定账期，统一 180 天）。

建它自带的付款条件 Payment Term“180 天”和付款条件模板 Payment Terms Template“180 天”，设成各公司的默认付款条件
（Company.payment_terms，没设过的才设）。客户、客户组、供应商、供应商组都不逐家填：它按“往来方 → 分组 → 公司”找付款条件，
找不到的就用公司默认的这一个；以后哪家有固定账期再单独挂。写账口不再写到期日，由它按付款条件算。
同时删掉客户上的“逾期宽限天数”栏：页面上显示过，后端一处都不读，到期由付款条件管、逾期提醒归 T8。
"""

import frappe

NAME = "180 天"


def execute():
	if not frappe.db.exists("Payment Term", NAME):
		frappe.get_doc({"doctype": "Payment Term", "payment_term_name": NAME, "invoice_portion": 100,
			"due_date_based_on": "Day(s) after invoice date", "credit_days": 180}).insert(ignore_permissions=True)
	if not frappe.db.exists("Payment Terms Template", NAME):
		frappe.get_doc({"doctype": "Payment Terms Template", "template_name": NAME, "terms": [
			{"payment_term": NAME, "invoice_portion": 100, "due_date_based_on": "Day(s) after invoice date", "credit_days": 180}],
		}).insert(ignore_permissions=True)
	for company in frappe.get_all("Company", pluck="name"):
		if not frappe.db.get_value("Company", company, "payment_terms"):
			frappe.db.set_value("Company", company, "payment_terms", NAME)
	if frappe.db.exists("Custom Field", "Customer-bizhub_overdue_grace_days"):
		frappe.delete_doc("Custom Field", "Customer-bizhub_overdue_grace_days", ignore_permissions=True)
