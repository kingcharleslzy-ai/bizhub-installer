"""会计设置“可以超额开票的角色”设成我们写账接口账号的角色（T2，总管 11-17 定）。

出货记原生发货单、发票从发货单开以后，先按估价发货、后定更高的正式价，开票金额会超过发货单金额，
ERPNext 默认拦“超额开票”。只给写账口放开，别人在 ERPNext 里手工开票照旧受限；不动超额百分比。
"""

import frappe

ROLE = "BizHub Ledger Writer"


def execute():
	if not frappe.db.exists("Role", ROLE):
		# 角色本身由扩展包 fixtures 管；补丁先于 fixtures 跑时先建出来，名字和 fixtures 里一样。
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)
	frappe.db.set_single_value("Accounts Settings", "role_allowed_to_over_bill", ROLE)
