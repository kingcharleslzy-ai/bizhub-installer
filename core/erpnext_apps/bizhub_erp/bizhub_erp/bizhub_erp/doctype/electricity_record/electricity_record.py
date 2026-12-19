import frappe
from frappe.model.document import Document


class ElectricityRecord(Document):
    def before_validate(self):
        self._require_ledger_write()
        if self.record_kind == "Monthly" and not str(self.record_date).endswith("-01"):
            frappe.throw("月账单日期须为账期首日")

    def on_trash(self):
        self._require_ledger_write()

    def _require_ledger_write(self):
        from bizhub_erp.ledger_apply import _is_frozen_migration

        if not self.flags.get("bizhub_office_sync") and not _is_frozen_migration(self):
            frappe.throw("用电记录只由搬迁及同步写入", frappe.PermissionError)
