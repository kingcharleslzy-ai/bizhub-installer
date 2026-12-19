"""增值税票归档票面、原件与逐单分配。"""

from collections import Counter
from contextvars import ContextVar
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt


invoice_replacement = ContextVar("invoice_replacement", default=None)


def cents(value) -> int:
	"""金额取到分的整数（比较金额一律按分，不用浮点直接比）。"""
	return int(round(flt(value, 2) * 100))

# 方向 → 对方类型、能分到的单据类型
DIRECTIONS = {
	"销项": ("Customer", "Sales Invoice", "customer"),
	"进项": ("Supplier", "Purchase Invoice", "supplier"),
}


def check_void_vat_allocations(status, rows, previous=()):
	if status != "已作废":
		return
	before = {(row.reference_doctype, row.reference_name): abs(cents(row.allocated_amount)) for row in previous}
	for row in rows:
		target = row["reference_doctype"], row["reference_name"]
		if target not in before or abs(cents(row["allocated_amount"])) > before[target]:
			frappe.throw("作废的票不能再分配")


class VATInvoice(Document):
	def validate(self):
		self.party_type = DIRECTIONS[self.direction][0]
		self._validate_unique()
		self._validate_return()
		self._validate_allocations()

	def before_update_after_submit(self):
		self._validate_allocations()

	def _validate_unique(self):
		"""同一主体、同一方向、同一票号只能有一张有效单；来源键也只能有一张有效单。"""
		filters = {"docstatus": 1, "name": ["!=", self.name]}
		same = frappe.db.get_value(
			"VAT Invoice",
			{**filters, "payer_entity": self.payer_entity, "direction": self.direction, "invoice_no": self.invoice_no},
		)
		if same:
			frappe.throw(_("{0} 的{1}票 {2} 已经记在 {3}").format(
				self.payer_entity, self.direction, self.invoice_no, same))
		if self.bizhub_source_key and frappe.db.get_value(
				"VAT Invoice", {**filters, "bizhub_source_key": self.bizhub_source_key}):
			frappe.throw(_("来源键 {0} 已有有效单").format(self.bizhub_source_key))

	def _validate_return(self):
		if self.is_return and flt(self.grand_total) >= 0:
			frappe.throw(_("红字票的价税合计应为负数"))
		if not self.is_return and flt(self.grand_total) <= 0:
			frappe.throw(_("蓝字票的价税合计应为正数"))
		if self.return_against:
			original = frappe.db.get_value(
				"VAT Invoice", self.return_against, ["payer_entity", "direction"], as_dict=True)
			if not original or (original.payer_entity, original.direction) != (self.payer_entity, self.direction):
				frappe.throw(_("原票必须是同一主体、同一方向的增值税发票"))

	def _validate_allocations(self):
		reference_doctype, party_field = DIRECTIONS[self.direction][1:]

		sign = 1 if flt(self.grand_total) > 0 else -1
		seen = {}
		total = 0.0
		prefix = "sales_invoice_allocations:" if self.direction == "销项" else "procurement_invoice_allocations:"
		before = self.get_doc_before_save()
		if not before and self.amended_from:
			before = frappe.get_doc("VAT Invoice", self.amended_from, check_permission="read")
		identity = ("company", "direction", "party", "payer_entity")
		fields = ("bizhub_line_key", "reference_doctype", "reference_name", "allocated_amount")
		same_identity = before and all(before.get(field) == self.get(field) for field in identity)
		previous = before.allocations if same_identity else ()
		# A native amendment keeps the allocation row and amount, including split migration rows.
		by_name = {row.name: row for row in self.allocations}
		previous = [frappe._dict(row.as_dict()) for row in previous]
		for old in previous:
			row = by_name.get(old.name)
			if not row or row.reference_name == old.reference_name or row.reference_doctype != reference_doctype:
				continue
			if any(old.get(field) != row.get(field) for field in ("reference_doctype", "allocated_amount", "bizhub_line_key")):
				continue
			target = frappe.get_doc(reference_doctype, row.reference_name, for_update=True, check_permission="read")
			if (target.docstatus == 1 and (target.amended_from == old.reference_name
					or invoice_replacement.get() == (reference_doctype, old.reference_name, target.name)) and target.company == self.company
					and self.party and target.get(party_field) == self.party):
				old.reference_name = row.reference_name
		original_rows = Counter(tuple(row.get(field) for field in fields) for row in previous)
		if self.direction == "进项" and self.invoice_status == "已作废":
			check_void_vat_allocations(self.invoice_status, self.allocations, previous)
		targets = {}
		for row in self.allocations:
			key = tuple(row.get(field) for field in fields)
			unchanged = original_rows[key] > 0
			if unchanged:
				original_rows[key] -= 1
			recorded = unchanged and str(row.get("bizhub_line_key") or "").startswith(prefix)
			if row.reference_doctype != reference_doctype:
				frappe.throw(_("第 {0} 行：{1}票只能分到 {2}").format(
					row.idx, self.direction, reference_doctype))
			if row.reference_name in seen and not (recorded and seen[row.reference_name]):
				frappe.throw(_("第 {0} 行：{1} 重复分配").format(row.idx, row.reference_name))
			seen[row.reference_name] = recorded
			if flt(row.allocated_amount) == 0 or (flt(row.allocated_amount) > 0) != (sign > 0):
				frappe.throw(_("第 {0} 行：分到的金额不能为零，正负要和票面一致").format(row.idx))
			if not unchanged:
				target = frappe.get_doc(reference_doctype, row.reference_name, for_update=True, check_permission="read")
				if target.docstatus != 1:
					frappe.throw(_("第 {0} 行：{1} 不是有效（已提交）的单据").format(row.idx, row.reference_name))
				if target.company != self.company:
					frappe.throw(_("第 {0} 行：{1} 不在同一本账").format(row.idx, row.reference_name))
				if not self.party or target.get(party_field) != self.party:
					frappe.throw(_("第 {0} 行：{1} 的对方不是 {2}").format(row.idx, row.reference_name, self.party))
				targets.setdefault(row.reference_name, (row.idx, target))
			total += flt(row.allocated_amount)
		self._validate_target_capacity(reference_doctype, targets)
		# 起算日前已分：挂在起算日及以前老出货上的部分（那些出货在 ERPNext 里没有销售单），算进已分配
		before = flt(self.allocated_before_cutover)
		if before and (before > 0) != (sign > 0):
			frappe.throw(_("起算日前已分的正负要和票面一致"))
		total += before
		# 按分比（总管 11-18）：先各自取到分再比，差不到一分不误拦
		if abs(cents(total)) > abs(cents(self.grand_total)):
			frappe.throw(_("分配合计 {0} 超过票面 {1}").format(total, self.grand_total))
		self.allocated_total = total
		self.unallocated_amount = flt(self.grand_total) - total

	def _validate_target_capacity(self, reference_doctype, targets):
		"""这次新分或改分到的每张单：各张有效税票分到它的合计（红票按负数抵）不超过它的金额。
		为什么（C210b，#3760）：上面只核本票分配合计不超本票票面，几张票各自没超、累计分到同一张应付单／销售单可以超过那张单，
		多出来的进项票额等于凭空记进成本抵扣。基数和自动分配（``money_common._vat_rows_by_date``）、改单时的核对
		（``ledger_apply._check_invoice_capacity``）同一口径：单据价税合计，按分比、看绝对值。本票没动的行（含搬迁照抄的）不重核，
		老账上已超的单只在这次又往上分时才拦。目标单已在上面加行锁，并发分配同一张单会排队，后到的读到先到的分配。"""
		for name, (idx, target) in targets.items():
			mine = sum(flt(row.allocated_amount) for row in self.allocations if row.reference_name == name)
			others = sum(flt(value) for value in frappe.get_all("VAT Invoice Allocation", filters={
				"parenttype": "VAT Invoice", "parentfield": "allocations", "docstatus": 1,
				"reference_doctype": reference_doctype, "reference_name": name, "parent": ["!=", self.name or ""]},
				pluck="allocated_amount"))
			if abs(cents(mine + others)) > abs(cents(target.grand_total)):
				frappe.throw(_("第 {0} 行：{1} 已分到的增值税发票合计 {2} 超过这张单的金额 {3}").format(
					idx, name, flt(mine + others, 2), flt(target.grand_total, 2)))
