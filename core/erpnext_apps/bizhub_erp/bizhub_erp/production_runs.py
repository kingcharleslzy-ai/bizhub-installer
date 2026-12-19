"""Generic multi-stage production run validation, run_card assembly, and plan expiry."""

from collections import defaultdict
from datetime import date, timedelta
from functools import cached_property

import frappe

from bizhub_erp.bizhub_erp.doctype.production_run.production_run import set_manual_source_key
from bizhub_erp.business_rule_errors import BusinessRuleRejected
from bizhub_erp.production_config import (
	is_active_status, is_completed_status, is_discarded_status, is_planned_status, msg, production_profile, status_roles,
)
from bizhub_erp.production_rules import (
	checked_run_stage_names, frozen_run_history, growth_actual_run_filters, growth_inbound_date,
	growth_plan_expired, growth_plan_expiry_cutoff, growth_workstation_cohort, growth_workstation_plan_window,
	growth_workstation_status, is_growth_receipt, is_sales_remigration_receipt, stage_rules,
)
from bizhub_erp.stock_batch_rules import batch_label, repack_edges, repack_paths


OCR_SOURCE_LABELS = {
	"auto_imported": "自动识别",
	"review_imported": "人工确认",
	"manual_supplement": "补图",
	"manual_imported": "手工来源",
	"history_auto_imported": "历史重建自动识别",
	"history_review_imported": "历史重建人工确认",
	"history_manual_supplement": "历史重建补图",
	"history_manual_imported": "历史重建手工来源",
	"migration_only": "历史迁移",
	"none": "未识别",
	"pending_review": "待审核",
	"hard_sample_pending": "真难样本待审",
}


def _ocr_source_state(source: str | None) -> str:
	raw = (source or "").strip()
	if not raw:
		return "none"
	if raw.startswith("history_rebuild:"):
		inner = raw.split("history_rebuild:", 1)[1]
		inner_state = _ocr_source_state(inner)
		if inner_state in ("auto_imported", "review_imported", "manual_supplement", "manual_imported"):
			return f"history_{inner_state}"
		return "migration_only"
	if raw.startswith("review:"):
		return "review_imported"
	if raw.startswith("manual_supplement"):
		return "manual_supplement"
	if raw.startswith("manual:") or raw == "manual":
		return "manual_imported"
	if raw.startswith("auto:msg=") or raw.startswith("growth_image_agent:msg=") or raw == "auto":
		return "auto_imported"
	if raw == "migration":
		return "migration_only"
	return "none"


def growth_stage_source_label(source: str | None) -> str:
	raw = str(source or "").strip()
	if not raw:
		return "未识别"
	state_label = OCR_SOURCE_LABELS.get(_ocr_source_state(raw))
	if state_label and state_label != OCR_SOURCE_LABELS["none"]:
		return state_label
	if raw.startswith("manual") or "manual_supplement" in raw:
		return "人工补录"
	if raw.startswith("review"):
		return "OCR人工确认"
	return "OCR自动识别"


def _cancel_plan(doc, reason):
	doc.flags.ignore_permissions = True
	doc.remarks = reason
	doc.submit()
	doc.cancel()
	doc.add_comment("Comment", reason)


def _stock_in_lines(filters):
	return frappe.get_all("Stock Entry Detail", filters={
		"parenttype": "Stock Entry", "parentfield": "items", "t_warehouse": ["is", "set"], **filters,
	}, fields=["name", "parent", "item_code", "batch_no", "serial_and_batch_bundle", "qty", "transfer_qty"])


def _submitted_stock_in_rows(filters, *, details=None, read_entries=None):
	"""Join incoming lines to submitted vouchers, keeping both source markers intact."""
	if details is not None:
		if not details:
			return []
		filters = {**filters, "name": ["in", list({row.parent for row in details})]}
	entries = {
		row.name: row for row in (read_entries or frappe.get_all)("Stock Entry", filters={
			**filters, "docstatus": 1,
		}, fields=["name", "company", "docstatus", "posting_date", "posting_time", "creation", "purpose",
		           "bizhub_source", "bizhub_source_key"], page_length=0)
	}
	if not entries:
		return []
	if details is None:
		details = _stock_in_lines({"parent": ["in", list(entries)]})
	return [(entries[row.parent], row) for row in details if row.parent in entries]


def _growth_repack_paths(company, today):
	repacks = frappe.get_all("Stock Entry", filters={
		"company": company, "docstatus": 1, "posting_date": ["<=", today], "purpose": "Repack",
	}, pluck="name")
	if not repacks:
		return {}
	bundles = frappe.get_all("Serial and Batch Bundle", filters={
		"voucher_type": "Stock Entry", "voucher_no": ["in", repacks], "docstatus": 1, "is_cancelled": 0,
	}, fields=["name", "voucher_no", "type_of_transaction", "item_code"])
	if not bundles:
		return {}
	by_name = {row.name: row for row in bundles}
	rows = [{**by_name[child.parent], "batch_no": child.batch_no}
	        for child in frappe.get_all("Serial and Batch Entry", filters={
	            "parent": ["in", list(by_name)], "parenttype": "Serial and Batch Bundle", "parentfield": "entries",
	        }, fields=["parent", "batch_no"])]
	sources = {row["batch_no"] for row in rows if row["type_of_transaction"] == "Outward"}
	return repack_paths(sources, repack_edges(rows, sources))


class GrowthReceiptRows:
	"""One set of receipts with the reporting and formal-linkage scopes applied after reading."""

	def __init__(self, company, today, rows):
		self.company = company
		self.today = today
		self.rows = rows

	@cached_property
	def repack_paths(self):
		return _growth_repack_paths(self.company, self.today)

	def _with_repacked_batches(self, receipts):
		if receipts:
			for batch, original in {name: tuple(vouchers) for name, vouchers in receipts.items()}.items():
				if path := self.repack_paths.get(batch):
					receipts[path[-1][1]].extend(original)
		return receipts

	def visible_names(self):
		names = sorted({entry.name for entry, _ in self.rows})
		return set(frappe.get_list("Stock Entry", filters={"name": ["in", names]},
		                          pluck="name", page_length=0)) if names else set()

	def reported_by_batch(self, visible=None):
		"""Historical report scope: direct batch lines, excluding sales migration receipts."""
		receipts = defaultdict(list)
		for entry, detail in self.rows:
			if (detail.batch_no and not is_sales_remigration_receipt(entry)
					and (visible is None or entry.name in visible)):
				receipts[detail.batch_no].append(frappe._dict(
					entry, stock_row=detail.name, original_batch=detail.batch_no, item_code=detail.item_code,
				))
		return self._with_repacked_batches(receipts)

	def formal_by_batch(self):
		"""Formal production receipt scope: one voucher per original batch, including batch bundles."""
		rows = [(entry, detail) for entry, detail in self.rows if is_growth_receipt(entry)]
		bundles = {row.serial_and_batch_bundle for _, row in rows if not row.batch_no and row.serial_and_batch_bundle}
		batches_by_bundle = defaultdict(set)
		if bundles:
			for row in frappe.get_all("Serial and Batch Entry", filters={
				"parent": ["in", list(bundles)], "batch_no": ["is", "set"],
			}, fields=["parent", "batch_no"], distinct=True):
				batches_by_bundle[row.parent].add(row.batch_no)
		receipts = defaultdict(list)
		seen = set()
		for entry, detail in rows:
			batches = {detail.batch_no} if detail.batch_no else batches_by_bundle[detail.serial_and_batch_bundle]
			for batch in sorted(batches):
				if (entry.name, batch) not in seen:
					seen.add((entry.name, batch))
					receipts[batch].append(frappe._dict(entry, original_batch=batch))
		return self._with_repacked_batches(receipts)


def submitted_growth_receipts(company, today, receipt_types, *, read_entries=None, reported_batches=None):
	filters = {
		"company": company, "posting_date": ["<=", today],
		"purpose": "Material Receipt", "stock_entry_type": ["in", receipt_types],
	}
	receipts = GrowthReceiptRows(company, today, [])
	if not company or not receipt_types:
		return receipts
	details = None
	if reported_batches is not None:
		# The report uses direct batch lines and credits a prior batch to the last batch of its repack path.
		batches = set(reported_batches)
		originals = {source for source, path in receipts.repack_paths.items() if path and path[-1][1] in batches}
		details = _stock_in_lines({"batch_no": ["in", sorted(batches | originals)]})
	receipts.rows = _submitted_stock_in_rows(filters, details=details, read_entries=read_entries)
	return receipts


def batch_first_stock_in(batches):
	"""Return first incoming stock quantity and posting date for each batch."""
	batches = sorted({batch for batch in batches if batch})
	if not batches:
		return {}
	rows = frappe.get_all("Stock Entry Detail", filters={
		"batch_no": ["in", batches], "parenttype": "Stock Entry", "parentfield": "items",
		"t_warehouse": ["is", "set"], "s_warehouse": ["is", "not set"],
	}, fields=["parent", "batch_no", "qty"])
	parents = {row.name: row for row in frappe.get_all("Stock Entry", filters={
		"name": ["in", list({row.parent for row in rows})], "docstatus": 1,
	}, fields=["name", "posting_date", "posting_time", "creation"])} if rows else {}
	first = {}
	for row in sorted((row for row in rows if row.parent in parents), key=lambda row: (
			str(parents[row.parent].posting_date), str(parents[row.parent].posting_time or ""),
			str(parents[row.parent].creation))):
		first.setdefault(row.batch_no, {"qty": float(row.qty), "date": str(parents[row.parent].posting_date)})
	return first


def batch_stock_in_weights(batches):
	return {batch: value["qty"] for batch, value in batch_first_stock_in(batches).items()}


def _growth_page_config():
	return ((frappe.conf.get("bizhub_profile_pack") or {}).get("productionPages") or {}).get("growth") or {}


@frappe.whitelist(methods=["GET"])
def run_card(run: str):
	"""Assemble the production run detail card: header, key metrics, stage timeline, and workstation run history."""
	doc = frappe.get_doc("Production Run", run)
	doc.check_permission("read")
	prof = production_profile()
	roles = status_roles(profile=prof)
	growth = _growth_page_config()
	lift_stage = growth.get("liftStage") or prof["stages"]["complete"]
	vocabulary = (((frappe.conf.get("bizhub_profile_pack") or {}).get("production") or {}).get("crystalSystems") or {}).get(doc.crystal_system) or {}
	melt_stage = (vocabulary.get("stages") or [prof["stages"]["start"]])[0]
	systems = growth.get("liftWeightSystems")
	paired = systems is None or doc.crystal_system in systems
	runs = frappe.get_all("Production Run", filters={
		"docstatus": ["<", 2], "status": ["not in", sorted(roles["not_actual"])], "workstation": doc.workstation,
		"crystal_system": doc.crystal_system, **growth_actual_run_filters(profile=prof),
	}, fields=["name", "run_no", "run_size", "status", "start_date", "end_date", "crystal_batch"],
		order_by="start_date asc, creation asc", page_length=0)
	if doc.name not in {row.name for row in runs}:
		runs.append(frappe._dict(name=doc.name, run_no=doc.run_no, run_size=doc.run_size, status=doc.status,
			start_date=doc.start_date, end_date=doc.end_date, crystal_batch=doc.crystal_batch))
	stage_rows = frappe.get_all("Production Run Stage", filters={
		"parent": ["in", [row.name for row in runs]], "parenttype": "Production Run", "voided": 0,
	}, fields=["parent", "stage", "stage_date", "idx"], order_by="stage_date asc, idx asc", page_length=0)
	lifts, melts = {}, {}
	for row in stage_rows:
		if row.stage == lift_stage and row.stage_date:
			lifts[row.parent] = str(row.stage_date)
		if row.stage == melt_stage and row.stage_date:
			melts.setdefault(row.parent, str(row.stage_date))
	received = batch_first_stock_in(row.crystal_batch for row in runs) if paired else {}

	def output_id(row):
		if row.crystal_batch:
			return batch_label(row.crystal_batch).partition("@")[0]
		return f"{row.run_no}-{doc.workstation}" if row.run_no else None

	def days(row):
		lift, melt = lifts.get(row.name), melts.get(row.name)
		return (date.fromisoformat(lift) - date.fromisoformat(melt)).days if lift and melt else None

	# 看弃用草稿时它只是附在末尾供查看，不算当前轮（#4589）。
	current = next((row.name for row in reversed(runs) if row.status not in roles["discarded"]), doc.name)
	this = next(row for row in runs if row.name == doc.name)
	own = [row for row in doc.stages if not row.voided and row.stage_date]
	stages = [{"name": row.name, "stage": row.stage, "date": str(row.stage_date), "operator": row.operator, "remarks": row.remarks,
		"source_label": growth_stage_source_label(row.source_kind), "source_message": row.source_message}
		for row in sorted(own, key=lambda row: (str(row.stage_date), row.idx))]
	inbound = received.get(doc.crystal_batch) if doc.crystal_batch else None
	key_numbers = ({"weight_g": inbound["qty"] if inbound else None, "growth_days": days(this), "lift_date": lifts[doc.name]}
		if paired and doc.name in lifts else None)
	return {
		"run": doc.name, "workstation": doc.workstation, "is_current": doc.name == current,
		"system": doc.crystal_system, "run_no": doc.run_no, "run_size": doc.run_size, "status": doc.status,
		"crystal": output_id(this), "start_date": str(doc.start_date) if doc.start_date else None,
		"end_date": str(doc.end_date) if doc.end_date else None,
		"expected_lift_date": str(doc.expected_lift_date) if doc.expected_lift_date else None,
		"forecast_basis": doc.forecast_basis,
		"floor": frappe.db.get_value("Workstation", doc.workstation, "plant_floor"),
		"current_stage": stages[-1]["stage"] if stages else None,
		"key_numbers": key_numbers,
		"stages": stages,
		"runs": [{
			"run": row.name, "run_no": row.run_no, "this": row.name == doc.name, "crystal": output_id(row),
			"melt": melts.get(row.name), "lift": lifts.get(row.name), "days": days(row),
			"inbound_date": (received.get(row.crystal_batch) or {}).get("date"),
			"weight_g": (received.get(row.crystal_batch) or {}).get("qty"),
		} for row in reversed(runs)] if paired else [],
	}


def _refresh_workstation_status(workstation, production, today, receipt_types, receipts_by_company):
	prof = production_profile()
	roles = status_roles(profile=prof)
	actual = {"docstatus": ["<", 2], "status": ["not in", sorted(roles["not_actual"])], "start_date": ["<=", today],
		**growth_actual_run_filters(profile=prof)}
	order = "start_date desc, creation desc, name desc"
	fields = ["workstation", "status", "start_date", "end_date", "run_no", "crystal_system"]
	run = frappe.db.get_value("Production Run", {**actual, "workstation": workstation},
		fields + ["crystal_batch", "historical_inbound_date", "planned_lift_date", "lift_plan_source_message"],
		as_dict=True, order_by=order, for_update=True)
	station = frappe.get_doc("Workstation", workstation, for_update=True)
	if station.get("disabled"):
		return
	if run:
		system, status = run.get("crystal_system"), run.get("status")
		config = {**production["growthBoard"]["thresholds"], **production["crystalSystems"][system]["board"]}
		receipts = ()
		if is_completed_status(status, profile=prof) and (batch := run.get("crystal_batch")):
			company = frappe.db.get_value("Plant Floor", station.get("plant_floor"), "company")
			if company not in receipts_by_company:
				receipts_by_company[company] = submitted_growth_receipts(company, today, receipt_types).reported_by_batch()
			receipts = receipts_by_company[company].get(batch, ())
		received = bool(growth_inbound_date(run, (row.posting_date for row in receipts), today))
		end = run.get("end_date")
		terminal = date.fromisoformat(str(end)) if end and status in config["terminalStatuses"] else None
		cohort = growth_workstation_cohort(run, terminal, today=today, config=config)
		cohort_runs = frappe.get_all("Production Run", filters={**actual, "workstation": ["in", cohort]},
			fields=fields, order_by=order) if cohort else []
		has_plan = False
		if window := growth_workstation_plan_window(status, terminal, today=today, config=config, received=received,
		                                            profile=prof):
			stage, first, last = window
			has_plan = bool(frappe.db.get_value("Production Run", {
				"workstation": workstation, "crystal_system": system, "status": ["in", sorted(roles["planned"])],
				"docstatus": 0, "planned_stage": stage, "planned_start_date": ["between", [first, last]],
			}, "name", for_update=True))
		target, _ = growth_workstation_status(run, status, today=today, config=config, terminal=terminal,
			received=received, has_plan=has_plan, cohort_runs=cohort_runs, profile=prof)
	else:
		target, _ = growth_workstation_status(None, None, today=today, profile=prof)
	if station.get("status") != target:
		station.status = target
		station.save(ignore_permissions=True)


def expire_wechat_plans():
	from frappe.utils import nowdate

	prof = production_profile()
	roles = status_roles(profile=prof)
	profile = frappe.conf.get("bizhub_profile_pack") or {}
	production = profile.get("production", {})
	receipt_types = profile.get("productionPages", {}).get("growth", {}).get("receiptTypes", [])
	thresholds = production.get("growthBoard", {}).get("thresholds", {})
	today = date.fromisoformat(nowdate())
	cutoff = growth_plan_expiry_cutoff(today, thresholds)
	if cutoff is None:
		return
	names = frappe.get_all("Production Run", filters={
		"status": ["in", sorted(roles["planned"])], "docstatus": 0, "planned_start_date": ["<", cutoff.isoformat()],
	}, pluck="name", order_by="name asc")
	workstations = set()
	default_start = prof["stages"]["start"]
	for name in names:
		doc = frappe.get_doc("Production Run", name, for_update=True)
		if is_planned_status(doc.status, profile=prof) and doc.docstatus == 0 and growth_plan_expired(
			doc.planned_start_date, cutoff=cutoff, has_actual=bool(doc.get("stages")),
		):
			_cancel_plan(doc, f"超过站点配置的{doc.get('planned_stage') or default_start}计划保留期，未记录实际工序")
			workstations.add(doc.workstation)
	receipts_by_company = {}
	for workstation in sorted(workstations):
		_refresh_workstation_status(workstation, production, today, receipt_types, receipts_by_company)


def normalize_stages(doc, previous):
	"""Validate and normalize stages on native document saves."""
	prof = production_profile()
	roles = status_roles(profile=prof)
	complete_stage = _growth_page_config().get("liftStage") or prof["stages"]["complete"]
	rows = [row for row in (doc.get("stages") or []) if not row.get("voided")]
	status = doc.get("status")
	if is_planned_status(status, profile=prof):
		source = str(doc.get("plan_source_message") or "")
		if source and not source.isdecimal():
			frappe.throw("计划的微信来源须填写消息号")
		if (not doc.get("planned_start_date") or doc.get("start_date") or doc.get("end_date")
				or doc.get("stages") or (previous and not is_planned_status(previous.get("status"), profile=prof))):
			frappe.throw("计划轮次须有计划开工日，不能有实际工序或开结日期")
		if previous is None and not doc.get("remarks"):
			frappe.db.get_value("Workstation", doc.workstation, "name", for_update=True)
			if frappe.db.get_value("Production Run", {
				"workstation": doc.workstation, "crystal_system": doc.crystal_system,
				"status": ["in", sorted(roles["planned"])], "docstatus": 0,
				"planned_start_date": doc.planned_start_date,
				"planned_stage": doc.get("planned_stage") or "",
			}, "name", for_update=True):
				frappe.throw(msg("plan_duplicate", profile=prof))
		return
	if previous and is_planned_status(previous.get("status"), profile=prof):
		if (previous.get("planned_stage") == complete_stage
				or not is_active_status(status, profile=prof) or not rows or not doc.get("start_date")):
			frappe.throw(msg("plan_transition_invalid", profile=prof))
	try:
		rules = stage_rules(frappe.conf.get("bizhub_profile_pack"), doc.get("crystal_system"), profile=prof)
	except ValueError as error:
		frappe.throw(str(error))
	try:
		from bizhub_erp.ledger_apply import _is_frozen_migration

		historical = previous is None and _is_frozen_migration(doc) and frozen_run_history(doc, profile=prof)
		names = checked_run_stage_names(rules, doc, previous, frozen_history=historical, profile=prof)
	except ValueError as error:
		frappe.throw(str(error), BusinessRuleRejected)
	for row in rows:
		row.stage = names[row.bizhub_line_key]


def _parse_iso_day(value) -> date | None:
	if not value:
		return None
	if isinstance(value, date):
		return value
	try:
		return date.fromisoformat(str(value)[:10])
	except (TypeError, ValueError):
		return None


def _stages_signature(doc, *, exclude_stages=frozenset()) -> tuple:
	rows = []
	for row in doc.get("stages") or ():
		if row.get("voided"):
			continue
		stage = str(row.get("stage") or "")
		if stage in exclude_stages:
			continue
		rows.append((str(row.get("bizhub_line_key") or ""), stage, str(row.get("stage_date") or "")[:10]))
	rows.sort()
	return tuple(rows)


def _sync_opening_start_date(doc, previous, *, start_stage: str) -> None:
	"""开轮阶段（startStage）日期变更或开始日为空时同步 start_date，须在 normalize_stages 前执行以免报早于开始日。"""
	if not start_stage:
		return
	active_open = [
		row for row in (doc.get("stages") or ())
		if not row.get("voided") and row.get("stage") == start_stage and row.get("stage_date")
	]
	if not active_open:
		return
	if previous is None:
		if not doc.get("start_date"):
			earliest = min(active_open, key=lambda row: str(row.get("stage_date"))[:10])
			doc.start_date = str(earliest.get("stage_date"))[:10]
		return
	# 调用方已显式改动 start_date 时尊重其指定值，不覆盖。
	if str(doc.get("start_date") or "")[:10] != str(previous.get("start_date") or "")[:10]:
		return
	prev_start = str(previous.get("start_date") or "")[:10]
	if not prev_start:
		earliest = min(active_open, key=lambda row: str(row.get("stage_date"))[:10])
		doc.start_date = str(earliest.get("stage_date"))[:10]
		return
	prev_open = [
		row for row in (previous.get("stages") or ())
		if not row.get("voided") and row.get("stage") == start_stage and str(row.get("stage_date") or "")[:10] == prev_start
	]
	if not prev_open:
		return
	by_key = {row.get("bizhub_line_key"): row for row in active_open if row.get("bizhub_line_key")}
	matched = next((by_key[row.get("bizhub_line_key")] for row in prev_open if row.get("bizhub_line_key") in by_key), None)
	if matched is None and len(active_open) == 1:
		matched = active_open[0]
	if matched is not None and str(matched.get("stage_date"))[:10] != prev_start:
		doc.start_date = str(matched.get("stage_date"))[:10]


def _forecast_quantile(values: list[int], quantile: float) -> int:
	ordered = sorted(int(value) for value in values)
	index = round((len(ordered) - 1) * min(max(quantile, 0.0), 1.0))
	return ordered[index]


def _sample_based_forecast(doc, active_rows, *, system_cfg, rules, complete_stage: str, attn_cfg, today: date) -> tuple[str | None, str] | None:
	"""面向按历史样本估算周期的生产系统（无固定 planDaysBySize）：按站点配置与历史已完成轮次动态估算。"""
	non_terminal = [
		row for row in active_rows
		if row.get("stage") not in rules.end_stages
		and row.get("source_kind") not in ("migration", "migration_only")
		and (d := _parse_iso_day(row.get("stage_date"))) is not None
		and 0 <= (today - d).days <= 120
	]
	if not non_terminal:
		return None
	stage_order = {name: idx for idx, name in enumerate(rules.stages)}
	anchor = max(non_terminal, key=lambda row: (str(row.get("stage_date"))[:10], stage_order.get(row.get("stage"), -1)))
	anchor_stage = str(anchor.get("stage"))
	anchor_day = _parse_iso_day(anchor.get("stage_date"))
	if anchor_day is None:
		return None
	lookback_start = (today - timedelta(days=485)).isoformat()
	history_start = today - timedelta(days=365)
	past_runs = frappe.get_all("Production Run", filters={
		"crystal_system": doc.get("crystal_system"),
		"docstatus": ["<", 2],
		"start_date": [">=", lookback_start],
	}, fields=["name", "workstation"], page_length=0)
	samples: list[tuple[str, int]] = []
	if past_runs:
		ws_by_run = {row.name: str(row.workstation or "") for row in past_runs}
		stage_rows = frappe.get_all("Production Run Stage", filters={
			"parent": ["in", list(ws_by_run)],
			"parenttype": "Production Run",
			"voided": 0,
			"stage": ["in", [anchor_stage, complete_stage]],
		}, fields=["parent", "stage", "stage_date"], page_length=0)
		by_parent = defaultdict(dict)
		for row in stage_rows:
			if day := _parse_iso_day(row.stage_date):
				by_parent[row.parent][row.stage] = min(day, by_parent[row.parent].get(row.stage, day)) if row.stage == anchor_stage else max(day, by_parent[row.parent].get(row.stage, day))
		for parent, pair in by_parent.items():
			s_day, c_day = pair.get(anchor_stage), pair.get(complete_stage)
			if s_day and c_day and c_day >= history_start:
				diff = (c_day - s_day).days
				if 30 <= diff <= 120:
					samples.append((ws_by_run[parent], diff))
	all_days = [days for _, days in samples]
	ws_days = [days for ws, days in samples if ws == str(doc.get("workstation") or "")]
	fallback_map = (system_cfg.get("forecast") or {}).get("stageFallbackDays") or {}
	fb = fallback_map.get(anchor_stage)
	if len(all_days) >= 5:
		point = _forecast_quantile(all_days, 0.50)
		win_start = min(_forecast_quantile(all_days, 0.10), point)
		win_end = max(_forecast_quantile(all_days, 0.90), point)
		late_days = max(_forecast_quantile(all_days, 0.95), win_end + 4)
		confidence = "中"
	elif isinstance(fb, dict) and fb.get("point"):
		point = int(fb["point"])
		win_start = int(fb.get("window_start", max(30, point - 30)))
		win_end = int(fb.get("window_end", point + 5))
		late_days = int(fb.get("late", win_end + 7))
		confidence = "低"
	else:
		default_days = int(attn_cfg.get("secondaryForecastDays") or 85)
		point = default_days
		win_start = max(30, default_days - 30)
		win_end = default_days + 5
		late_days = win_end + 7
		confidence = "低"
	if ws_days:
		weight = min(len(ws_days), 3)
		ws_center = _forecast_quantile(ws_days, 0.50)
		point = round((point * 4 + ws_center * weight) / (4 + weight))
		shift = round((point - _forecast_quantile(all_days, 0.50)) / 2) if len(all_days) >= 5 else 0
		win_start = min(max(30, win_start + shift), point)
		win_end = max(point, win_end + shift)
		late_days = max(late_days + shift, win_end + 4)
		if len(all_days) >= 20 and len(ws_days) >= 3:
			confidence = "高"
	expected = anchor_day + timedelta(days=point)
	basis = (
		f"锚点：{anchor_day.isoformat()} 正式工序「{anchor_stage}」；置信度：{confidence}；"
		f"估算：{point} 天，窗口 {win_start}–{win_end} 天；"
		f"推迟日：{(anchor_day + timedelta(days=win_end)).isoformat()}；"
		f"延后日：{(anchor_day + timedelta(days=late_days)).isoformat()}；"
		f"ERPNext 样本 {len(all_days)} 个，同工位 {len(ws_days)} 个"
	)
	return expected.isoformat(), basis


def _sync_derived_run_fields(doc, previous) -> None:
	"""从有效阶段与站点配置 bizhub_profile_pack 派生同步 status / end_date / expected_lift_date / forecast_basis。

	严格遵守 2026-12-10 铁律：中止/完工等终态工序记录后，严禁覆盖原从前序非终态工序起算的 expected_lift_date。"""
	from frappe.utils import nowdate

	from bizhub_erp.ledger_apply import _is_frozen_migration
	from bizhub_erp.native_attention import settings_for
	from bizhub_erp.production_config import normalize_attention_config

	prof = production_profile()
	roles = status_roles(profile=prof)
	if (doc.get("docstatus") == 2 or doc.get("status") in roles["not_actual"]  # 计划和弃用草稿不按工序重算状态
			or _is_frozen_migration(doc)):
		return
	pack = frappe.conf.get("bizhub_profile_pack") or {}
	production = pack.get("production") or {}
	systems = production.get("crystalSystems") or {}
	system_cfg = systems.get(doc.get("crystal_system")) or {}
	board = system_cfg.get("board") or {}
	stop_stage = board.get("stopStage") or prof["stages"]["stop"]
	complete_stage = board.get("liftStage") or _growth_page_config().get("liftStage") or prof["stages"]["complete"]
	failed_status = board.get("failedStatus") or roles["failed_value"]
	try:
		rules = stage_rules(pack, doc.get("crystal_system"), profile=prof)
	except ValueError:
		return

	active_rows = [row for row in (doc.get("stages") or ()) if not row.get("voided") and row.get("stage_date")]
	stages_changed = (previous is None) or (_stages_signature(doc) != _stages_signature(previous))
	if stages_changed and doc.get("status") != failed_status:
		terminal = [row for row in active_rows if row.get("stage") in rules.end_stages]
		if not terminal:
			doc.status = roles["active_value"]
			doc.end_date = None
		else:
			order = {name: idx for idx, name in enumerate(rules.stages)}
			last = max(terminal, key=lambda row: (order.get(row.get("stage"), -1), str(row.get("stage_date"))[:10]))
			doc.status = roles["stop_value"] if last.get("stage") == stop_stage else roles["completed_value"]
			doc.end_date = str(last.get("stage_date"))[:10]

	size_or_start_changed = (
		previous is None
		or doc.get("run_size") != previous.get("run_size")
		or str(doc.get("start_date") or "")[:10] != str(previous.get("start_date") or "")[:10]
	)
	caller_set_forecast = previous is not None and (
		str(doc.get("expected_lift_date") or "")[:10] != str(previous.get("expected_lift_date") or "")[:10]
		or str(doc.get("forecast_basis") or "") != str(previous.get("forecast_basis") or "")
	)
	if not (stages_changed or size_or_start_changed) or caller_set_forecast or (previous is None and doc.get("expected_lift_date")):
		return
	# 12-10 铁律：如果本次仅增改了终态工序（非终态工序、规格、开始日均未变）且已有原预计完成日，严禁覆盖。
	non_terminal_unchanged = (
		previous is not None
		and not size_or_start_changed
		and _stages_signature(doc, exclude_stages=rules.end_stages) == _stages_signature(previous, exclude_stages=rules.end_stages)
	)
	if non_terminal_unchanged and doc.get("expected_lift_date"):
		return

	attn_cfg = normalize_attention_config(settings_for("growth"), profile=prof)
	plan_by_size = system_cfg.get("planDaysBySize") or {}
	if plan_by_size:
		# 已完工轮次保留原预计日，不覆盖。
		if is_completed_status(doc.get("status"), profile=prof) and doc.get("expected_lift_date"):
			return
		offsets = plan_by_size.get(doc.get("run_size") or "") or {}
		complete_offset = offsets.get(complete_stage)
		if not offsets or not complete_offset:
			return
		non_terminal = [
			row for row in active_rows
			if row.get("stage") in offsets
			and row.get("stage") not in rules.end_stages
			and row.get("source_kind") not in ("migration", "migration_only")
		]
		if not non_terminal:
			return
		order = {name: idx for idx, name in enumerate(rules.stages)}
		anchor = max(non_terminal, key=lambda row: (str(row.get("stage_date"))[:10], order.get(row.get("stage"), -1)))
		anchor_day = _parse_iso_day(anchor.get("stage_date"))
		if anchor_day is None:
			return
		effective_start = anchor_day - timedelta(days=int(offsets[anchor.get("stage")][0]))
		forecast_cfg = system_cfg.get("forecast") or production.get("forecast") or {}
		calibration = int(forecast_cfg.get("calibrationDays", -2))
		expected = effective_start + timedelta(days=int(complete_offset[0]) + calibration)
		window_radius = int(attn_cfg.get("primaryForecastWindowDays", 3))
		grace_days = int(attn_cfg.get("primaryForecastGraceDays", 4))
		late = expected + timedelta(days=window_radius + grace_days)
		cal_text = f"，历史校准提前 {-calibration} 天" if calibration < 0 else (f"，历史校准延后 {calibration} 天" if calibration > 0 else "")
		doc.expected_lift_date = expected.isoformat()
		doc.forecast_basis = f"{anchor_day.isoformat()} {anchor.get('stage')}起算，按{doc.get('run_size')}规格计划{cal_text}；延后日：{late.isoformat()}"
		return

	if board.get("receiptHandoffOnly"):
		if not is_active_status(doc.get("status"), profile=prof) and doc.get("expected_lift_date"):
			return
		today = _parse_iso_day(nowdate()) or date.today()
		result = _sample_based_forecast(
			doc, active_rows, system_cfg=system_cfg, rules=rules, complete_stage=complete_stage, attn_cfg=attn_cfg, today=today,
		)
		if result is not None:
			doc.expected_lift_date, doc.forecast_basis = result


def validate_production_run(doc, method=None):
	"""保存轮次时核对工序并派生同步开结日、状态与预计完成日：计划轮次不能带实际工序，工序顺序按规矩，终态不覆盖原预计日。"""
	set_manual_source_key(doc)
	for row in doc.get("stages") or []:
		if not row.get("bizhub_line_key"):
			row.bizhub_line_key = f"manual:{frappe.generate_hash(length=20)}"
	previous = doc.get_doc_before_save()
	prof = production_profile()
	pack = frappe.conf.get("bizhub_profile_pack") or {}
	system_cfg = ((pack.get("production") or {}).get("crystalSystems") or {}).get(doc.get("crystal_system")) or {}
	start_stage = (system_cfg.get("board") or {}).get("startStage") or prof["stages"]["start"]
	if is_discarded_status(doc.get("status"), profile=prof):
		# 弃用草稿只留痕（#4589，所有者 12-10 草稿不物理删除）：不补开工日、不校工序、不按工序重算回在产。
		# 弃用前须先作废工序、解开批次：不然提炉配入库、同批防重、预计日样本都还会读到它。
		if doc.get("crystal_batch") or any(not row.get("voided") for row in doc.get("stages") or []):
			frappe.throw("弃用生产轮次前先作废它的工序行、清掉产出批次", BusinessRuleRejected)
		return
	if previous and is_discarded_status(previous.get("status"), profile=prof):
		frappe.throw("已弃用的生产轮次不能恢复，要记就新建一轮", BusinessRuleRejected)
	if doc.get("docstatus") != 2 and not is_planned_status(doc.get("status"), profile=prof):
		from bizhub_erp.ledger_apply import _is_frozen_migration

		if not _is_frozen_migration(doc):
			_sync_opening_start_date(doc, previous, start_stage=start_stage)
	normalize_stages(doc, previous)
	_sync_derived_run_fields(doc, previous)
