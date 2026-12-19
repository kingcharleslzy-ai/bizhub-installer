"""Business rejections returned by the native write endpoints."""

import frappe


class BusinessRuleRejected(frappe.ValidationError):
	"""业务规则拒绝写入；平台按业务待核处理。"""
