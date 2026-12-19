"""Generic production configuration, status roles, terminology, and code defaults.

Pure Python so backend modules can also import production rules outside Frappe.
Enterprise apps can register overrides via the ``bizhub_production_profile`` hook,
and runtime site config (``bizhub_profile_pack``) takes highest precedence.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any

try:
	import frappe
except ModuleNotFoundError:  # pragma: no cover - backend import outside Frappe
	frappe = None


DEFAULT_PROFILE: dict[str, Any] = {
	"statusRoles": {
		"planned": ["计划"],
		"active": ["进行中"],
		"completed": ["已完成"],
		"stopped": ["已中止", "失败"],
		"stop": "已中止",
		"failed": "失败",
		# 草稿轮次弃用后的终态：留痕不删（所有者 12-10 草稿严禁物理删除），不占工位、不计在产、不参与匹配（#4589）。
		"discarded": ["已弃用"],
	},
	"stages": {
		"start": "开工",
		"complete": "完工",
		"stop": "中止",
		"seed": "",
		"growing": "",
		"defaultStages": ["开工", "进行中", "完工", "中止"],
		"defaultEndStages": ["完工", "中止"],
	},
	"terms": {
		"station": "工位",
		"station_id": "工位号",
		"station_unit": "号工位",
		"station_status_col": "工位状态",
		"item": "批次",
		"item_id": "批号",
		"item_unit": "件",
		"size_col": "规格",
		"size_labels": {"large": "大型", "small": "小型"},
		"size_code_map": {"大": "large", "小": "small"},
		"size_suffix": "",
		"complete_verb": "完工",
		"stop_verb": "中止",
		"start_verb": "开工",
		"byproduct": "副产出",
		"byproduct_unit": "件",
		"slice_unit": "片",
		"grow_word": "生产",
		"seed_quantity_col": "副产出数量",
		"month_byproduct_label": "本月副产出",
		"sample_item_label": "样本批次",
		"unlabeled": "未标注",
		"unrecorded": "未记录",
	},
	"codes": {
		"primary_missing": "completion_missing",
		"primary_stock_run_not_closed": "stock_run_not_closed",
		"primary_run_inventory_date_inversion": "run_inventory_date_inversion",
		"primary_inventory_without_completion": "inventory_without_completion",
		"primary_completion_unknown": "completion_unknown",
		"primary_completion_stale_exact": "completion_stale_exact",
		"primary_completion_ambiguous": "completion_ambiguous",
		"secondary_ambiguous": "secondary_completion_inbound_ambiguous",
		"secondary_missing": "secondary_completion_without_inbound",
		"secondary_invalid_station": "invalid_secondary_station",
		"secondary_batch_mismatch": "secondary_batch_mismatch",
		"secondary_station_conflict": "secondary_completion_station_conflict",
		"secondary_inbound_without_recent": "secondary_inbound_without_recent_completion",
		"forecast_overdue": "completion_forecast_overdue",
	},
	"keys": {
		"sample_source_key_prefix": "",
		"archived_stop_remark_like": "",
		"batch_label_prefix": "",
		"migrated_receipt_prefixes": (),
		"plan_run_no_prefix": "计划-",
		"qualification_prefix": "",
		# 按重量分合格档、分重量段由企业配置给；通用站没配就不分档、全部计合格。
		"qualification_thresholds": {},
		"qualification_weight_bands": [],
		"commission_batch_prefix": "第",
		"commission_batch_suffix": "批",
		"daily_decision_prefix": "daily:growth_qualification_decisions:",
		# 老系统搬迁来的冻结历史前缀只属于搬迁过的企业，通用站为空。
		"legacy_history_source_prefix": "",
		"legacy_history_line_prefix": "",
	},
	"attentionKeyMap": {},
	"stationStates": {
		"failed": "失败",
		"pending_new": "待开新工位",
		"running": "生产中",
		"idle": "空闲",
		"waiting_inbound": "已完成 · 等待入库",
		"pending_conversion": "待转换品类",
		"waiting_cohort": "等待同批工位",
		"waiting_complete": "待完工",
		"waiting_complete_overdue": "待完工（已超期）",
	},
	"anomalyMessages": {
		"restart_overdue": ["终态后超过宽限仍未开工", "核对后续开工安排；中止未完工时核对完工记录"],
		"early_terminal_restart_overdue": ["提前结束且超过宽限仍未开工", "核对提前结束原因和下一批开工"],
		"terminal_conflict": ["终态工序早于轮次开始", "核对轮次与终态记录"],
		"stage_mismatch": ["实际工序偏离计划窗口", "核对实际工序及工序日期"],
		"early_terminal": ["观察到本轮生产提前结束", "核实提前中止或完工的原因"],
		"chemical_followup_missing": ["开工后迟迟未见后续工序", "核对后续工序是否遗漏"],
		"invalid_timeline": ["当前轮次工序时间线倒挂", "核对工序日期及原始记录"],
		"terminal_stage_missing": ["当前工序与轮次终态不一致", "核对工作站的当前轮次"],
		"primary_missing": ["有完工无入库记录", "补查完工对应的收货凭证"],
		"primary_stock_run_not_closed": ["已有完工和入库凭证，轮次仍未结", "核对轮次结案状态"],
		"primary_run_inventory_date_inversion": ["入库凭证早于终态日期", "核对入库过账日和终态日期"],
	},
	"messages": {
		"plan_duplicate": "这个工位已有同日同工序计划，请更新已有计划",
		"plan_transition_invalid": "计划轮次只能在记下实际工序和开工日后转为进行中",
		"wrong_terminal_note": "{item}：{lift_day} 完工、{inbound} 已入库，那次完工是真的；{later_day} 又写的{later_stage}多半是车间提前写的计划没改，写错了，请人工确认后划掉。",
		# 提前结束本轮的动态说明（所有者 2026-12-10 拍板：“2 要写清楚”：写明实际日期、终态名、原预计日、提前天数）。
		"early_terminal_detail": "{actual_date} {stage}，比原预计（{expected}）提前 {days} 天",
		"early_terminal_restart_overdue_detail": "{actual_date} {stage}，比原预计（{expected}）提前 {days} 天，且超过宽限仍未{start_stage}",
		"inferred_completion": "中止后已入库，反推完工",
		"handoff_no_completion": "暂无完工",
		"receipt_action_check": "补查正式完工记录",
		"missing_board_config": "站点缺少生产工位规则配置",
		"missing_board_types": "站点缺少工位类型或生产入库凭证类型",
		"missing_output_config": "站点缺少完工核对配置",
		"invalid_output_year": "请选择有效的完工年份",
		"forecast_overdue": "预计完工日 {expected}，自 {deadline} 起逾期。请核对正式完工或预测依据。",
		"cycle_lag": "当前轮次 {run_no}，同工位已正式入库到 {prefix}{highest}。",
		"primary_inventory_without_completion": "已于 {inbound} 入库，未见本轮正式完工。",
		"primary_completion_unknown": "{lift_day} 已完工，尚未联动产出批次。",
		"primary_completion_stale_exact": "按编号关联的入库日 {inbound} 明显早于本轮完工 {lift_day}。",
		"primary_completion_ambiguous": "同工位相邻批次有入库，暂不能归到本轮：{nearby}",
		"invalid_secondary_station": "{event_date} 的工作站 {station} 归属与本轮生产品类不符。",
		"secondary_inbound_without_recent": "{inbound} 入库，未见本轮对应时段内的正式完工。",
		"secondary_station_conflict": "入库批次 {label} 与正式轮次工作站 {station} 不一致。",
		"secondary_batch_mismatch": "入库批次 {label} 与正式轮次批次 {expected} 不一致。",
		"receipt_station_mismatch": "{item} 的入库工位与正式工位类型不符。",
		"receipt_duplicate": "批次 {item} 已有生产入库记录。",
		"run_station_mismatch": "工作站 {station} 的正式工位类型与本轮生产品类不符。",
		"run_duplicate_completion": "产出批次 {batch} 已挂到完工轮次 {name}，请核对重复完工。",
		"receipt_without_completion": "{label} 已于 {inbound} 入库，未见正式完工。",
		"secondary_ambiguous": "{lifted} 完工的收货关系不唯一。候选：{choices}。",
		"secondary_missing": "{lifted} 完工，尚无同工位 {days} 天内的正式收货。",
		"receipt_invalid_station": "{label} 在 {inbound} 所用工位的归属不是 {system}。",
		"receipt_batch_mismatch": "同工位上一件为 {prior}，本次 {label} 应核对是否为 {expected}。",
		"receipt_station_conflict": "{label} 对应工位 {station}，相邻 {neighbor} 号工位有尚未联动的正式完工。",
		"receipt_inbound_without_recent": "{label} 已于 {inbound} 入库，未见本工位对应时段内的正式完工。",
		"restarted_lifted_prefix": "该轮次已完工，",
		"restarted_close_note": "{lifted}同工位已于 {melt} 登记下一轮{stage}，旧轮次提前中止观察自动结束。",
		"batch_gap_alert": "{label} 与 {station} 号工位最近正式轮次 {prediction} 相差至少 {gap} 批。",
		"stock_id_invalid": "批次编号 {label} 缺有效的批次前缀或工位号，请核对报送。",
		"stock_duplicate": "批次 {label} 已有在库余额或在本单重复，请核对入库单。",
		"stocktake_unknown_size": "另有 {count} {unit}{item}未登记大小，未列入大小两行。",
		"inbound_before_complete": "入库早于完工，需核对批次/日期",
		"matched_nearby_label": "已入库（按日期匹配）",
		"ambiguous_nearby_label": "待核对（同工位近邻入库）",
		"reconcile_cross_month": "完工日期和入库日期不在同一个月，属于月底完工、下月入库或补录跨月，需要单独列出但不等同异常。",
		"reconcile_duplicate_label": "重复完工",
		"reconcile_duplicate_detail": "同一个库存批次被多条完工事件联动，月度完工数会被重复抬高；需要保留最可信的那条，旧历史重建行应清理或标注。",
		"reconcile_settling_label": "等待当天生产表",
		"reconcile_settling_detail": "今天刚完成入库，完工关系仍在当天结算窗口；次日仍未闭合才升级为正式异常。",
		"reconcile_without_complete_label": "有入库无完工",
		"reconcile_without_complete_detail": "库存页已经有正式入库，但生产完工表没有能闭合到该批次的完工事件；可能是历史手工补录、年初跨年、或完工识别/绑定缺失。",
		"reconcile_missing_label": "有完工无入库",
		"reconcile_ambiguous_label": "同工位近邻待核对",
		"reconcile_inbound_before_label": "入库早于完工",
		"reconcile_default_review": "这条完工还没有稳定闭合到库存入库。",
		"seed_issue_batch_ambiguous": "副产出耗用凭证 {name} 的批次不明确，请核对原单。",
		"seed_issue_no_stock": "更正后的批次在加工仓没有原料结存，无法重办副产出耗用。",
		"seed_issue_remarks": "副产出确认 {qty} {unit}完结（加工任务 {name}），加工中仓原料结存 {grams}按内部自用耗用退出。",
		"seed_issue_error_title": "副产出耗用补偿失败：{name}",
		"processing_merge_warning": "同批次同规格跨 {gap_days} 天再次出现，已停止自动合并，请人工复核。",
		"qual_live_note": "正式完工与入库实时补齐，待年度轮次归档",
		"qual_no_start": "尚未读到本轮大型工位的实际开工记录，暂未截止。",
		"qual_main_group": "从上一轮收尾后各工位最早未结的实际轮次中，取工位数最多的 {number}。按现有同批开工窗口，以 {center} 为中心，前后 {start_days} 天认作同一轮。",
		"qual_outside": "{items}与主组轮号或开工时间不同，按独立轮次处理。",
		"qual_stopped": "{items} 号工位本轮已中止或失败，未用中止日作完工日。",
		"qual_pending": "{items} 号工位尚未读到本轮可核的完工或中止记录，暂未截止。",
		"qual_half_missing": "尚未读到过半工位组成的主组及正式完工日，暂未截止。",
		"qual_cutoff": "系统截止日 {cutoff}：{last}于当日完工，是本轮大型工位组最后完工的轮次。",
		"qual_cutoff_item": "{station} 号工位（{number}，{name}{suffix}）",
		"qual_cutoff_end_suffix": "，取已完成结束日",
		"qual_prev_incomplete": "上一轮尚未读到完整的正式完工资料，本轮暂未自动截止。",
		"qual_batch_missing": "批次日期范围内找不到唯一对应的 ERPNext 产出批次，请核对",
		"qual_baseline_missing": "这件产出缺少确认表档位，请核对",
		"qual_weight_missing": "这件产出缺少可核的克重或规格，请核对",
		"qual_group_round": "按年度轮次",
		"qual_group_batch": "按批号",
		"qual_group_station": "按工位",
		"qual_group_size": "按规格",
		"qual_count_label": "批次数",
		"qual_delta_count_label": "批次数差异",
		"qual_batch_col": "核对批次",
		"qual_reference_col": "参考表",
		"qual_reference_rate_col": "参考表合格率",
		"qual_archive_mismatch": "核对决定原档正在更新或内容不符，请重新读取",
		"qual_end_before_prev": "截止日落在上一批范围内，请核对截止日期。",
		"qual_batch_company_mismatch": "核对批次或公司对不上，请核对",
		"qual_opening_exists": "这批已经有期初核对决定，请核对批次",
		"qual_decision_range_mismatch": "批次起止日期或年度轮次与当前核对决定不符，请核对",
		"qual_round_taken": "该年度轮次已有另一份核对决定，请核对批次",
		"qual_no_decisions": "尚未读到有权查看的核对决定。",
	},
}


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any] | None) -> dict[str, Any]:
	if not isinstance(override, Mapping):
		return base
	for key, value in override.items():
		if isinstance(value, Mapping) and isinstance(base.get(key), dict):
			_deep_merge(base[key], value)
		else:
			base[key] = deepcopy(value)
	return base


def enterprise_profile_hooks() -> tuple[str, ...]:
	"""本站装了的企业生产配置钩子；没有就是纯通用站。"""
	if frappe is None:
		return ()
	return tuple(frappe.get_hooks("bizhub_production_profile") or ())


def _hook_profiles() -> list[Mapping[str, Any]]:
	"""企业装了生产配置钩子却读不出来时直接报错，不悄悄退回通用口径（状态词、防线、报表都依赖它）。"""
	result = []
	for path in enterprise_profile_hooks():
		item = frappe.get_attr(path)
		data = item() if callable(item) else item
		if not isinstance(data, Mapping):
			raise TypeError(f"企业生产配置 {path} 读出来不是配置表")
		result.append(data)
	return result


def require_enterprise_config(config, message: str):
	"""装了企业生产配置的站，报表要的站点配置缺了就报错；只有纯通用站才按通用默认口径算。"""
	if not config and enterprise_profile_hooks():
		frappe.throw(message)
	return config


def _site_profile_pack() -> Mapping[str, Any]:
	if frappe is None:
		return {}
	try:
		conf = getattr(frappe, "conf", None)
		pack = conf.get("bizhub_profile_pack") if conf else None
		return pack if isinstance(pack, Mapping) else {}
	except Exception:
		return {}


def _compute_status_roles(cfg: Mapping[str, Any]) -> dict[str, Any]:
	raw = cfg.get("statusRoles") or DEFAULT_PROFILE["statusRoles"]

	def _seq(key: str, fallback: list[str]) -> tuple[str, ...]:
		val = raw.get(key)
		if isinstance(val, str) and val:
			return (val,)
		if isinstance(val, (list, tuple)) and val:
			return tuple(str(v) for v in val if v)
		return tuple(fallback)

	planned = _seq("planned", ["计划"])
	active = _seq("active", ["进行中"])
	completed = _seq("completed", ["已完成"])
	stopped = _seq("stopped", ["已中止", "失败"])
	discarded = _seq("discarded", ["已弃用"])
	stop = str(raw.get("stop") or stopped[0])
	failed = str(raw.get("failed") or (stopped[-1] if len(stopped) > 1 else "失败"))
	return {
		"planned": frozenset(planned),
		"active": frozenset(active),
		"completed": frozenset(completed),
		"stopped": frozenset(stopped),
		"closed": frozenset((*completed, *stopped)),
		"discarded": frozenset(discarded),
		# 不是实际开过炉的轮次：计划和弃用草稿。读“实际轮次”一律排除这两类。
		"not_actual": frozenset((*planned, *discarded)),
		"planned_value": planned[0],
		"discarded_value": discarded[0],
		"active_value": active[0],
		"completed_value": completed[0],
		"stop_value": stop,
		"failed_value": failed,
	}


_DEFAULT_STATUS_ROLES = _compute_status_roles(DEFAULT_PROFILE)


def _merge_pack_status_roles(merged: dict[str, Any], pack: Mapping[str, Any] | None) -> None:
	if not isinstance(pack, Mapping):
		return
	prod = pack.get("production")
	if isinstance(prod, Mapping) and isinstance(prod.get("statusRoles"), Mapping):
		_deep_merge(merged["statusRoles"], prod["statusRoles"])
	growth_page = (pack.get("productionPages") or {}).get("growth")
	if isinstance(growth_page, Mapping) and isinstance(growth_page.get("statusRoles"), Mapping):
		_deep_merge(merged["statusRoles"], growth_page["statusRoles"])


def _cached_site_profile() -> tuple[dict[str, Any], dict[str, Any]]:
	"""Cache merged base profile + status roles per Frappe request/site to avoid repeated deepcopy in report loops."""
	if frappe is None:
		return DEFAULT_PROFILE, _DEFAULT_STATUS_ROLES
	local = getattr(frappe, "local", None)
	pack = _site_profile_pack()
	prod_roles = pack.get("production").get("statusRoles") if isinstance(pack.get("production"), Mapping) else None
	growth_page = (pack.get("productionPages") or {}).get("growth") if isinstance(pack, Mapping) else None
	growth_roles = growth_page.get("statusRoles") if isinstance(growth_page, Mapping) else None
	cache_key = (
		getattr(local, "site", None) if local is not None else None,
		id(pack) if pack else 0,
		id(prod_roles) if prod_roles is not None else 0,
		id(growth_roles) if growth_roles is not None else 0,
	)
	if local is not None:
		cached = getattr(local, "_bizhub_production_profile_cache", None)
		if cached is not None and cached[0] == cache_key:
			return cached[1], cached[2]
	merged = deepcopy(DEFAULT_PROFILE)
	for hook_data in _hook_profiles():
		_deep_merge(merged, hook_data)
	_merge_pack_status_roles(merged, pack)
	roles = _compute_status_roles(merged)
	if local is not None:
		local._bizhub_production_profile_cache = (cache_key, merged, roles)
	return merged, roles


def production_profile(
	*,
	override: Mapping[str, Any] | None = None,
	profile_pack: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
	"""Return merged production profile: generic defaults < app hook < site config < explicit override."""
	if override is None and profile_pack is None:
		return _cached_site_profile()[0]
	if profile_pack is None:
		merged = deepcopy(_cached_site_profile()[0])
	else:
		merged = deepcopy(DEFAULT_PROFILE)
		for hook_data in _hook_profiles():
			_deep_merge(merged, hook_data)
		_merge_pack_status_roles(merged, profile_pack)
	if override:
		_deep_merge(merged, override)
	return merged


def status_roles(
	*,
	profile: Mapping[str, Any] | None = None,
	profile_pack: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
	"""Return normalized status-role sets and canonical values."""
	if profile_pack is None:
		base, base_roles = _cached_site_profile()
		if profile is None or profile is base:
			return base_roles
	cfg = profile if isinstance(profile, Mapping) and "statusRoles" in profile else production_profile(
		override=profile, profile_pack=profile_pack,
	)
	return _compute_status_roles(cfg)


def is_planned_status(status: str | None, *, profile: Mapping[str, Any] | None = None) -> bool:
	return bool(status) and status in status_roles(profile=profile)["planned"]


def is_discarded_status(status: str | None, *, profile: Mapping[str, Any] | None = None) -> bool:
	return bool(status) and status in status_roles(profile=profile)["discarded"]


def is_active_status(status: str | None, *, profile: Mapping[str, Any] | None = None) -> bool:
	return bool(status) and status in status_roles(profile=profile)["active"]


def is_completed_status(status: str | None, *, profile: Mapping[str, Any] | None = None) -> bool:
	return bool(status) and status in status_roles(profile=profile)["completed"]


def is_stopped_status(status: str | None, *, profile: Mapping[str, Any] | None = None) -> bool:
	return bool(status) and status in status_roles(profile=profile)["stopped"]


def normalize_attention_config(
	config: Mapping[str, Any] | None,
	*,
	profile: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
	"""Map enterprise-specific attention config keys onto generic keys without mutating the input."""
	if not isinstance(config, Mapping) or not config:
		return {}
	prof = profile if isinstance(profile, Mapping) and "attentionKeyMap" in profile else production_profile(
		override=profile,
	)
	result = dict(config)
	key_map = prof.get("attentionKeyMap") or {}
	for generic_key, enterprise_key in key_map.items():
		if generic_key not in result and enterprise_key in result:
			result[generic_key] = result[enterprise_key]
	roles = status_roles(profile=prof)
	result.setdefault("planStatus", roles["planned_value"])
	result.setdefault("activeStatus", roles["active_value"])
	result.setdefault("liftedStatus", roles["completed_value"])
	result.setdefault("forecastStatuses", [roles["active_value"], roles["stop_value"]])
	result.setdefault("liftStage", (prof.get("stages") or {}).get("complete") or "完工")
	return result


def term(key: str, *, profile: Mapping[str, Any] | None = None) -> Any:
	prof = profile if isinstance(profile, Mapping) and "terms" in profile else production_profile(override=profile)
	return (prof.get("terms") or DEFAULT_PROFILE["terms"]).get(key, DEFAULT_PROFILE["terms"].get(key))


def code_of(key: str, *, profile: Mapping[str, Any] | None = None) -> str:
	prof = profile if isinstance(profile, Mapping) and "codes" in profile else production_profile(override=profile)
	return str((prof.get("codes") or DEFAULT_PROFILE["codes"]).get(key, DEFAULT_PROFILE["codes"].get(key, key)))


def msg(key: str, *, profile: Mapping[str, Any] | None = None, **kwargs: Any) -> str:
	prof = profile if isinstance(profile, Mapping) and "messages" in profile else production_profile(override=profile)
	template = (prof.get("messages") or DEFAULT_PROFILE["messages"]).get(
		key, DEFAULT_PROFILE["messages"].get(key, ""),
	)
	return template.format(**kwargs) if kwargs else template


def anomaly_messages(*, profile: Mapping[str, Any] | None = None) -> dict[str, tuple[str, str]]:
	prof = profile if isinstance(profile, Mapping) and "anomalyMessages" in profile else production_profile(
		override=profile,
	)
	codes = prof.get("codes") or DEFAULT_PROFILE["codes"]
	raw = prof.get("anomalyMessages") or DEFAULT_PROFILE["anomalyMessages"]
	out: dict[str, tuple[str, str]] = {}
	for key, pair in raw.items():
		mapped_key = codes.get(key, key)
		out[mapped_key] = (pair[0], pair[1])
	return out
