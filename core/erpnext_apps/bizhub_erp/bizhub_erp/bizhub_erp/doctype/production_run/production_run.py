import frappe
from frappe.model.document import Document

from bizhub_erp.production_config import is_planned_status

PLAN_STATUS = "计划"


class ProductionRun(Document):
	def before_submit(self):
		if not is_planned_status(self.status):
			frappe.throw("只有尚未开工的轮次可走计划作废流程")


def set_manual_source_key(doc, method=None):
	"""保存时给手工新建的单据补来源标记；只补字段，不拦。"""
	if not doc.get("bizhub_source_key"):
		doc.bizhub_source_key = f"manual:{doc.name}"
