"""不出货的销售单用的收费项（T9，总管 11-18 定）：运费、加工费、补差价、服务费。

各站点先建好，新前端“补销售单”的下拉只列 ERPNext 里已有的。标成不进库存、能卖、不采购
（is_stock_item=0、is_sales_item=1、is_purchase_item=0）：下拉按这三个原生标记筛，不写名单；只看不进库存会把采购耗材也列进来。
口径和 T4 货品分组树对齐（11-18）：
- 分组“销售服务”（T4 分组树里的顶层组；正式站点还没有就建在货品分组根下）；
- 编码沿用销售那套 BH-S-<名字指纹>，中文名放货品名称；指纹和后端 ``service_invoices.service_item_code`` 同一算法
  （platform.operations 的 fingerprint：{"name", "uom": "Nos", "is_stock_item": False}），这里写死算好的四个；
- 单位 Nos（只认整数，服务费按数量 1、单价＝金额记）。
已有同编码的货品只补齐三个标记，不动别的；可重跑。
"""

ITEMS = {
	"BH-S-462d22a6ac27ab9f": "运费",
	"BH-S-c8d16aa6aebba73f": "加工费",
	"BH-S-55efec18c1a0be4c": "补差价",
	"BH-S-5405c8cb0f2c639a": "服务费",
}
GROUP = "销售服务"
FLAGS = {"is_stock_item": 0, "is_sales_item": 1, "is_purchase_item": 0}


def execute():
	import frappe
	from frappe.utils.nestedset import get_root_of

	if not frappe.db.exists("Item Group", GROUP):
		frappe.get_doc({"doctype": "Item Group", "item_group_name": GROUP, "parent_item_group": get_root_of("Item Group"),
			"is_group": 0}).insert(ignore_permissions=True)
	for code, name in ITEMS.items():
		if frappe.db.exists("Item", code):
			for field, value in FLAGS.items():
				if frappe.db.get_value("Item", code, field) != value:
					frappe.db.set_value("Item", code, field, value)
			continue
		frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": name, "item_group": GROUP, "stock_uom": "Nos",
			"include_item_in_manufacturing": 0, **FLAGS}).insert(ignore_permissions=True)
