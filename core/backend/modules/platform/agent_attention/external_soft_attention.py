"""External bounded soft-attention patrol moved out of ERPNext document hooks (Clean Core 3C).

Why this lives in the platform health/duty loop instead of ERPNext doc_events/daily:
- In-transaction hard guards (duplicate receipts/deliveries/payments, VAT cancel lock,
  subcontract over-billing lock, byproduct rough issue, workstation status, cancellation ToDo
  closure, ToDo kind tagging) stay inside ``bizhub_erp``.
- Non-blocking soft reminders (subcontracting, stock/sales/stocktake, processing watches,
  production forecast/linkage/current-run watches) run here over bounded paginated ERPNext
  DocType reads (never ``limit_page_length=0`` and never invoking enterprise script reports)
  and write ToDos only through formal ``sync_todos`` / ``resolve_todo`` ledger ops, keeping
  exact ``bizhub_todo_key`` parity and zero enterprise hardcoding.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape, unescape
from itertools import groupby
import logging
import re
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from backend.kernel.runtime.public import (
    PROCESSING_WATCH,
    batch_label as _raw_batch_label,
    processing_watch_subject,
    todo_key,
)

logger = logging.getLogger(__name__)

_DEFAULT_PAGE_SIZE = 500
_DEFAULT_MAX_PAGES = 100
_CHUNK_SIZE = 150
_RECENT_LOOKBACK_DAYS = 3
_ROUND_TRIP_CODE = "stock_same_day_round_trip"
_INTERNAL_ROUND_TRIP_VOUCHERS = ("Stock Entry", "Stock Reconciliation")
_ROUND_TRIP_COUNTERPART_PURPOSES = frozenset({
    "Material Transfer for Manufacture",
    "Material Consumption for Manufacture",
    "Manufacture",
    "Repack",
    "Disassemble",
    "Send to Subcontractor",
})
_PICKUP_RULES = ("not_started_overdue", "cutting_idle")
_CURRENT_ISSUE_CODES = frozenset({
    "invalid_timeline",
    "early_terminal_restart_overdue",
    "early_terminal",
    "restart_overdue",
    "terminal_conflict",
    "stage_mismatch",
    "terminal_stage_missing",
    "chemical_followup_missing",
})
_LEGACY_SOURCES = frozenset({"migration", "migration_only"})
_SALE_REDUCTION_RE = re.compile(
    r"(?:sheet_note=)?原重\s*(\d+(?:\.\d+)?)\s*(?:g|克)?\s*[,，]\s*"
    r"减重\s*(\d+(?:\.\d+)?)\s*(?:g|克)",
    re.IGNORECASE,
)
_LATE_BASIS_RE = re.compile(r"(?:^|；)延后日：(\d{4}-\d{2}-\d{2})(?:；|$)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_OPEN_TODO_KEYS_CTX: ContextVar[set[str] | None] = ContextVar("_external_soft_open_todo_keys", default=None)

_DEFAULT_PROFILE: dict[str, Any] = {
    "statusRoles": {
        "planned": ["计划"],
        "active": ["进行中"],
        "completed": ["已完成"],
        "stopped": ["已中止", "失败"],
        "stop": "已中止",
        "failed": "失败",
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
        "size_suffix": "",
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
    },
    "attentionKeyMap": {},
    "anomalyMessages": {
        "restart_overdue": ["终态后超过宽限仍未开工", "核对后续开工安排；中止未完工时核对完工记录"],
        "early_terminal_restart_overdue": ["提前结束且超过宽限仍未开工", "核对提前结束原因和下一批开工"],
        "terminal_conflict": ["终态工序早于轮次开始", "核对轮次与终态记录"],
        "stage_mismatch": ["实际工序偏离计划窗口", "核对实际工序及工序日期"],
        "early_terminal": ["观察到本轮生产提前结束", "核实提前中止或完工的原因"],
        "chemical_followup_missing": ["开工后迟迟未见后续工序", "核对后续工序是否遗漏"],
        "invalid_timeline": ["当前轮次工序时间线倒挂", "核对工序日期及原始记录"],
        "terminal_stage_missing": ["当前工序与轮次终态不一致", "核对工作站的当前轮次"],
    },
    "messages": {
        "forecast_overdue": "预计完工日 {expected}，自 {deadline} 起逾期。请核对正式完工或预测依据。",
        "cycle_lag": "当前轮次 {run_no}，同工位已正式入库到 {prefix}{highest}。",
        "primary_inventory_without_completion": "已于 {inbound} 入库，未见本轮正式完工。",
        "primary_completion_unknown": "{lift_day} 已完工，尚未联动产出批次。",
        "primary_completion_stale_exact": "按编号关联的入库日 {inbound} 明显早于本轮完工 {lift_day}。",
        "primary_completion_ambiguous": "同工位相邻批次有入库，暂不能归到本轮：{nearby}",
        "invalid_secondary_station": "{event_date} 的工作站 {station} 归属与本轮品类不符。",
        "secondary_inbound_without_recent": "{inbound} 入库，未见本轮对应时段内的正式完工。",
        "secondary_station_conflict": "入库批次 {label} 与正式轮次工作站 {station} 不一致。",
        "secondary_batch_mismatch": "入库批次 {label} 与正式轮次批次 {expected} 不一致。",
        "receipt_without_completion": "{label} 已于 {inbound} 入库，未见正式完工。",
        "secondary_ambiguous": "{lifted} 完工的收货关系不唯一。候选：{choices}。",
        "secondary_missing": "{lifted} 完工，尚无同工位 {days} 天内的正式收货。",
        "receipt_invalid_station": "{label} 在 {inbound} 所用工位的归属不是 {system}。",
        "receipt_batch_mismatch": "同工位上一批为 {prior}，本次 {label} 应核对是否为 {expected}。",
        "receipt_station_conflict": "{label} 对应工位 {station}，相邻 {neighbor} 号工位有尚未联动的正式完工。",
        "receipt_inbound_without_recent": "{label} 已于 {inbound} 入库，未见本工位对应时段内的正式完工。",
        "restarted_lifted_prefix": "该轮次已完工，",
        "restarted_close_note": "{lifted}同工位已于 {melt} 登记下一轮{stage}，旧轮次提前中止观察自动结束。",
        "batch_gap_alert": "{label} 与 {station} 号工位最近正式轮次 {prediction} 相差至少 {gap} 批。",
        "processing_merge_warning": "同批次同规格跨 {gap_days} 天再次出现，已停止自动合并，请人工复核。",
        "early_terminal_detail": "{actual_date} 登记{stage}，比原预计最早日期 {expected} 提前 {days} 天。",
        "early_terminal_restart_overdue_detail": (
            "{actual_date} 登记{stage}（比原预计最早日期 {expected} 提前 {days} 天），且已超宽限仍未登记下一轮{start_stage}。"
        ),
        "wrong_terminal_note": "{item}：{lift_day} 完工、{inbound} 已入库，那次完工是真的；{later_day} 又写的{later_stage}多半是提前写的计划没改，请人工确认后划掉。",
    },
}


# ---------------------------------------------------------------------------
# Generic pure helpers (profile-driven, zero enterprise hardcoding)
# ---------------------------------------------------------------------------


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value or 0))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def _day(value: Any) -> date | None:
    text = str(value or "").strip()[:10]
    if len(text) != 10:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _due(today: date, value: Any, days: int) -> bool:
    parsed = _day(value)
    return bool(parsed and parsed + timedelta(days=int(days)) <= today)


def _due_window(pack: Mapping[str, Any], today: date, rule: Mapping[str, Any] | None = None) -> tuple[date, date] | None:
    if rule and rule.get("unlimitedLookback") is True:
        start = _day(rule.get("from"))
        return (start, today) if start else None
    days = pack.get("attentionDailyLookbackDays")
    if isinstance(days, int) and days > 0:
        return today - timedelta(days=days - 1), today
    return None


def _daily_event_range(window: tuple[date, date], start: date, delay: int = 0) -> tuple[date, date]:
    offset = timedelta(days=int(delay))
    return max(start, window[0] - offset), window[1] - offset


def _start_day(config: Mapping[str, Any], code: str) -> date | None:
    rule = (config.get("rules") or {}).get(code)
    return _day(rule.get("from")) if isinstance(rule, Mapping) else None


def _first_day(config: Mapping[str, Any]) -> date | None:
    starts = [_day(rule.get("from")) for rule in (config.get("rules") or {}).values() if isinstance(rule, Mapping)]
    valid = [d for d in starts if d is not None]
    return min(valid) if valid else None


def _doc_key(row: Mapping[str, Any]) -> tuple[str, str, str, str]:
    clock = str(row.get("posting_time") or "").zfill(8)
    return (
        str(row.get("posting_date") or ""),
        clock,
        str(row.get("creation") or ""),
        str(row.get("name") or ""),
    )


def _strip_html(raw: str) -> str:
    lines = re.sub(r"<br\s*/?>|</(?:p|div)>", "\n", raw or "", flags=re.I)
    return unescape(_HTML_TAG_RE.sub("", lines))


def _profile_section(profile: Mapping[str, Any], section: str) -> Mapping[str, Any]:
    merged = dict(_DEFAULT_PROFILE.get(section) or {})
    if isinstance(profile.get(section), Mapping):
        merged.update(profile[section])
    return merged


def _code_of(key: str, profile: Mapping[str, Any]) -> str:
    codes = _profile_section(profile, "codes")
    return str(codes.get(key, key))


def _term(key: str, profile: Mapping[str, Any]) -> Any:
    return _profile_section(profile, "terms").get(key, "")


def _msg(key: str, profile: Mapping[str, Any], **kwargs: Any) -> str:
    messages = _profile_section(profile, "messages")
    template = str(messages.get(key) or "")
    return template.format(**kwargs) if kwargs and template else template


def _anomaly_message(code: str, profile: Mapping[str, Any]) -> str:
    codes = _profile_section(profile, "codes")
    raw = _profile_section(profile, "anomalyMessages")
    mapped: dict[str, Any] = {}
    for key, pair in raw.items():
        mapped[str(codes.get(key, key))] = pair
    pair = mapped.get(code)
    if isinstance(pair, (list, tuple)) and pair:
        return str(pair[0])
    return code


def _status_roles(profile: Mapping[str, Any]) -> dict[str, Any]:
    roles = _profile_section(profile, "statusRoles")
    planned = list(roles.get("planned") or ["计划"])
    active = list(roles.get("active") or ["进行中"])
    completed = list(roles.get("completed") or ["已完成"])
    stopped = list(roles.get("stopped") or ["已中止", "失败"])
    discarded = list(roles.get("discarded") or ["已弃用"])
    stop = str(roles.get("stop") or stopped[0])
    failed = str(roles.get("failed") or stopped[-1])
    return {
        "planned": frozenset(planned),
        "active": frozenset(active),
        "completed": frozenset(completed),
        "stopped": frozenset(stopped),
        "closed": frozenset((*completed, *stopped)),
        "planned_value": planned[0],
        "discarded_value": discarded[0],
        "active_value": active[0],
        "completed_value": completed[0],
        "stop_value": stop,
        "failed_value": failed,
    }


def _normalize_attention_config(config: Mapping[str, Any] | None, profile: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(config, Mapping) or not config:
        return {}
    result = dict(config)
    key_map = _profile_section(profile, "attentionKeyMap")
    for generic_key, enterprise_key in key_map.items():
        if generic_key not in result and enterprise_key in result:
            result[generic_key] = result[enterprise_key]
    roles = _status_roles(profile)
    stages = _profile_section(profile, "stages")
    result.setdefault("planStatus", roles["planned_value"])
    result.setdefault("discardedStatus", roles["discarded_value"])
    result.setdefault("activeStatus", roles["active_value"])
    result.setdefault("liftedStatus", roles["completed_value"])
    result.setdefault("forecastStatuses", [roles["active_value"], roles["stop_value"]])
    result.setdefault("liftStage", str(stages.get("complete") or "完工"))
    return result


def _batch_label_text(batch: str, batch_ids: Mapping[str, str], profile: Mapping[str, Any]) -> str:
    raw = batch_ids.get(batch) or batch
    prefix = str(_profile_section(profile, "keys").get("batch_label_prefix") or "")
    text = str(raw or "")
    if prefix and text.startswith(prefix):
        return text.removeprefix(prefix)
    return _raw_batch_label(text)


def _is_opening_record(doc: Mapping[str, Any]) -> bool:
    return bool(doc.get("is_opening") == "Yes" or str(doc.get("bizhub_source_key") or "").startswith("opening:"))


def _is_growth_receipt(receipt: Mapping[str, Any]) -> bool:
    source = str(receipt.get("bizhub_source") or "")
    if source == "sales_return_remigration" or source.startswith("sales_return"):
        return False
    return not str(receipt.get("bizhub_source_key") or "").startswith("sales_return_remigration:")


def _is_finished_receipt(doc: Mapping[str, Any]) -> bool:
    return str(doc.get("bizhub_source") or "").startswith("finished_product:")


def _format_description(
    rule: Mapping[str, Any],
    code: str,
    reason: str,
    event_date: date | None,
    details: Mapping[str, Any] | None = None,
) -> str:
    lines: list[tuple[str, Any]] = [(str(rule.get("label") or code), reason)]
    if details:
        lines = [
            *details.items(),
            ("异常类型", code),
            ("类别", rule.get("kind") or "异常"),
            ("业务时间", event_date.isoformat() if event_date else ""),
            ("原因", reason),
        ]
    return "<br>".join(f"{escape(str(label))}：{escape(str(value))}" for label, value in lines)


# ---------------------------------------------------------------------------
# Bounded ERPNext query helpers (ZERO limit_page_length=0)
# ---------------------------------------------------------------------------


async def bounded_list(
    client: Any,
    doctype: str,
    *,
    fields: list[str],
    filters: Any = None,
    or_filters: Any = None,
    order_by: str = "name asc",
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_pages: int = _DEFAULT_MAX_PAGES,
    parent: str | None = None,
) -> list[dict[str, Any]]:
    """Bounded paginated ERPNext list read — strictly positive page size, never limit_page_length=0."""
    size = max(1, min(int(page_size), 500))
    limit_pages = max(1, min(int(max_pages), 200))
    rows: list[dict[str, Any]] = []
    reached_limit = False
    for page in range(limit_pages):
        kwargs: dict[str, Any] = {
            "doctype": doctype,
            "fields": fields,
            "limit_start": page * size,
            "limit_page_length": size,
            "order_by": order_by,
        }
        if filters is not None:
            kwargs["filters"] = filters
        if or_filters is not None:
            kwargs["or_filters"] = or_filters
        if parent is not None:
            kwargs["parent"] = parent
        batch = await client.read_method("frappe.client.get_list", **kwargs)
        if not isinstance(batch, list):
            raise RuntimeError(f"ERPNext 列表返回异常：{doctype}")
        if not batch:
            break
        rows.extend(batch)
        if len(batch) < size:
            break
        if page == limit_pages - 1:
            reached_limit = True
    if reached_limit:
        probe_kwargs: dict[str, Any] = {
            "doctype": doctype,
            "fields": ["name"],
            "limit_start": limit_pages * size,
            "limit_page_length": 1,
            "order_by": order_by,
        }
        if filters is not None:
            probe_kwargs["filters"] = filters
        if or_filters is not None:
            probe_kwargs["or_filters"] = or_filters
        if parent is not None:
            probe_kwargs["parent"] = parent
        extra = await client.read_method("frappe.client.get_list", **probe_kwargs)
        if isinstance(extra, list) and extra:
            raise RuntimeError(f"{doctype} 巡检记录超过分页上限（{len(rows)} 条）")
    return rows


async def fetch_top(
    client: Any,
    doctype: str,
    *,
    fields: list[str],
    filters: Any = None,
    order_by: str = "name desc",
    limit: int = 1,
    parent: str | None = None,
) -> list[dict[str, Any]]:
    """Bounded top-N query (e.g. latest single SLE before date) without overflow rejection."""
    size = max(1, min(int(limit), 500))
    kwargs: dict[str, Any] = {
        "doctype": doctype,
        "fields": fields,
        "limit_start": 0,
        "limit_page_length": size,
        "order_by": order_by,
    }
    if filters is not None:
        kwargs["filters"] = filters
    if parent is not None:
        kwargs["parent"] = parent
    rows = await client.read_method("frappe.client.get_list", **kwargs)
    if not isinstance(rows, list):
        raise RuntimeError(f"ERPNext 列表返回异常：{doctype}")
    return rows


async def fetch_in_chunks(
    client: Any,
    doctype: str,
    field: str,
    values: Iterable[str],
    *,
    fields: list[str],
    extra_filters: list[list[Any]] | None = None,
    order_by: str = "name asc",
    parent: str | None = None,
    chunk_size: int = _CHUNK_SIZE,
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_pages: int = _DEFAULT_MAX_PAGES,
) -> list[dict[str, Any]]:
    unique = sorted({str(v) for v in values if v})
    if not unique:
        return []
    out: list[dict[str, Any]] = []
    for offset in range(0, len(unique), chunk_size):
        chunk = unique[offset : offset + chunk_size]
        filters: list[list[Any]] = [[field, "in", chunk]]
        if extra_filters:
            filters.extend(extra_filters)
        out.extend(
            await bounded_list(
                client,
                doctype,
                fields=fields,
                filters=filters,
                order_by=order_by,
                page_size=page_size,
                max_pages=max_pages,
                parent=parent,
            )
        )
    return out


async def _existing_todo_keys(client: Any, keys: Iterable[str]) -> set[str]:
    rows = await fetch_in_chunks(
        client,
        "ToDo",
        "bizhub_todo_key",
        keys,
        fields=["bizhub_todo_key"],
        extra_filters=[["status", "in", ["Open", "Closed"]]],
        page_size=200,
        max_pages=10,
    )
    return {str(row["bizhub_todo_key"]) for row in rows if row.get("bizhub_todo_key")}


async def _sync_doc_findings(
    client: Any,
    pack: Mapping[str, Any],
    scope: str,
    doctype: str,
    doc_name: str,
    doc_event_day: date | None,
    assessed: Mapping[str, str | None],
    today: date,
    *,
    subject: str | None = None,
    dates: Mapping[str, date | None] | None = None,
    due_dates: Mapping[str, date | None] | None = None,
    discovery: bool = False,
    details: Mapping[str, Any] | None = None,
) -> int:
    native = pack.get("nativeAttention") or {}
    config = native.get(scope) or {}
    roles = config.get("roles") or []
    rules = config.get("rules") or {}
    if not assessed or not roles:
        return 0
    subj = subject or doc_name
    findings: list[dict[str, Any]] = []
    event_dates: dict[str, date | None] = {}
    for code, reason in assessed.items():
        rule = rules.get(code)
        if not isinstance(rule, Mapping):
            continue
        ev_date = dates.get(code, doc_event_day) if dates is not None else doc_event_day
        rule_from = _day(rule.get("from"))
        if reason and (not ev_date or (rule_from and ev_date < rule_from)):
            continue
        key = todo_key(scope, code, subj)
        desc = _format_description(rule, code, reason, ev_date, details=details) if reason else None
        due_ev = (due_dates or {}).get(code) or ev_date
        window = _due_window(pack, today, rule)
        if desc and rule.get("kind") != "拦" and window:
            if not due_ev or not (window[0] <= due_ev <= window[1]):
                continue
        findings.append({
            "key": key,
            "code": code,
            "kind": rule.get("kind") or "异常",
            "push": bool(rule.get("push")),
            "description": desc,
        })
        event_dates[key] = due_ev
    if not findings:
        return 0
    if discovery:
        existing = await _existing_todo_keys(
            client, [row["key"] for row in findings if row["description"]]
        )
        findings = [row for row in findings if row["description"] and row["key"] not in existing]
        if not findings:
            return 0
    items = [
        {
            "key": row["key"],
            "description": row["description"],
            "reference_doctype": doctype,
            "reference_name": doc_name,
        }
        for row in findings
        if row["description"]
    ]
    all_keys = [row["key"] for row in findings]
    open_keys_ctx = _OPEN_TODO_KEYS_CTX.get()
    if not items and open_keys_ctx is not None and not any(k in open_keys_ctx for k in all_keys):
        return 0
    alerts = [
        row["key"]
        for row in findings
        if row["description"] and row["kind"] == "异常" and row["push"]
    ]
    reopen_after = {
        row["key"]: event_dates[row["key"]].isoformat()
        for row in findings
        if not discovery and row["description"] and event_dates.get(row["key"]) is not None
    }
    await client.apply([
        {
            "op": "sync_todos",
            "scope": scope,
            "roles": roles,
            "keys": all_keys,
            "items": items,
            "alert_keys": alerts,
            "priority": config.get("priority", "Medium"),
            "reopen_closed": False,
            "reopen_after": reopen_after,
        }
    ])
    if open_keys_ctx is not None:
        if not items:
            open_keys_ctx.difference_update(all_keys)
        else:
            open_keys_ctx.update(it["key"] for it in items)
    return len(items)


async def _resolve_open_todo(
    client: Any,
    key: str,
    ref_doctype: str,
    ref_name: str,
    note: str,
) -> int:
    rows = await bounded_list(
        client,
        "ToDo",
        fields=["name", "modified", "reference_type", "reference_name"],
        filters=[["bizhub_todo_key", "=", key], ["status", "=", "Open"]],
        page_size=50,
        max_pages=2,
    )
    if not rows or any(
        (row.get("reference_type"), row.get("reference_name")) != (ref_doctype, ref_name)
        for row in rows
    ):
        return 0
    await client.apply([
        {
            "op": "resolve_todo",
            "key": key,
            "outcome": "close",
            "note": note,
            "expected": {str(row["name"]): str(row["modified"]) for row in rows},
        }
    ])
    return 1


async def _load_bundle_batches(client: Any, bundle_ids: Iterable[str]) -> dict[str, list[str]]:
    rows = await fetch_in_chunks(
        client,
        "Serial and Batch Entry",
        "parent",
        bundle_ids,
        parent="Serial and Batch Bundle",
        fields=["parent", "batch_no", "qty"],
        extra_filters=[["batch_no", "is", "set"]],
    )
    grouped: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        parent = str(row.get("parent") or "")
        batch = str(row.get("batch_no") or "")
        if parent and batch and batch not in grouped[parent]:
            grouped[parent].append(batch)
    return grouped


def _row_batches(row: Mapping[str, Any], bundle_map: Mapping[str, list[str]]) -> list[str]:
    if row.get("batch_no"):
        return [str(row["batch_no"])]
    bundle = str(row.get("serial_and_batch_bundle") or "")
    return list(bundle_map.get(bundle) or []) if bundle else []


async def _load_batch_meta(client: Any, batches: Iterable[str]) -> dict[str, dict[str, Any]]:
    rows = await fetch_in_chunks(
        client,
        "Batch",
        "name",
        batches,
        fields=["name", "batch_id", "description", "reference_doctype", "reference_name", "bizhub_crystal_size"],
    )
    return {str(row["name"]): row for row in rows if row.get("name")}


async def _stock_entries_for_batches(
    client: Any,
    batch_names: Iterable[str],
    company: str,
    *,
    entry_types: Iterable[str] | None = None,
) -> dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]:
    """Bounded lookup of submitted Stock Entry headers + lines referencing any of ``batch_names``."""
    unique = sorted({str(b) for b in batch_names if b})
    if not unique:
        return {}
    sbe_rows = await fetch_in_chunks(
        client,
        "Serial and Batch Entry",
        "batch_no",
        unique,
        parent="Serial and Batch Bundle",
        fields=["parent", "batch_no"],
    )
    bundle_to_batches: dict[str, set[str]] = defaultdict(set)
    for row in sbe_rows:
        if row.get("parent") and row.get("batch_no"):
            bundle_to_batches[str(row["parent"])].add(str(row["batch_no"]))

    detail_fields = [
        "name", "parent", "item_code", "s_warehouse", "t_warehouse", "qty", "transfer_qty",
        "batch_no", "serial_and_batch_bundle", "bizhub_line_key",
    ]
    direct_rows = await fetch_in_chunks(
        client,
        "Stock Entry Detail",
        "batch_no",
        unique,
        parent="Stock Entry",
        fields=detail_fields,
    )
    bundle_rows = await fetch_in_chunks(
        client,
        "Stock Entry Detail",
        "serial_and_batch_bundle",
        bundle_to_batches.keys(),
        parent="Stock Entry",
        fields=detail_fields,
    )
    rows_by_name: dict[str, dict[str, Any]] = {}
    for row in (*direct_rows, *bundle_rows):
        if row.get("name"):
            rows_by_name[str(row["name"])] = row

    parent_names = sorted({str(row["parent"]) for row in rows_by_name.values() if row.get("parent")})
    if not parent_names:
        return {}
    extra: list[list[Any]] = [["company", "=", company], ["docstatus", "=", 1]]
    if entry_types:
        extra.append(["stock_entry_type", "in", list(entry_types)])
    headers = await fetch_in_chunks(
        client,
        "Stock Entry",
        "name",
        parent_names,
        fields=[
            "name", "company", "docstatus", "posting_date", "posting_time", "creation",
            "stock_entry_type", "purpose", "bizhub_source", "bizhub_source_key",
            "bizhub_input_stock_entry",
        ],
        extra_filters=extra,
    )
    header_map = {str(h["name"]): h for h in headers if h.get("name")}
    result: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    target_set = set(unique)
    for row in rows_by_name.values():
        header = header_map.get(str(row.get("parent") or ""))
        if not header:
            continue
        matched: set[str] = set()
        if row.get("batch_no") and str(row["batch_no"]) in target_set:
            matched.add(str(row["batch_no"]))
        bundle = str(row.get("serial_and_batch_bundle") or "")
        if bundle and bundle in bundle_to_batches:
            matched.update(bundle_to_batches[bundle] & target_set)
        for batch in matched:
            result[batch].append((header, row))
    return result


async def _deliveries_for_batches(
    client: Any,
    batch_names: Iterable[str],
    company: str,
) -> dict[str, list[dict[str, Any]]]:
    unique = sorted({str(b) for b in batch_names if b})
    if not unique:
        return {}
    sbe_rows = await fetch_in_chunks(
        client,
        "Serial and Batch Entry",
        "batch_no",
        unique,
        parent="Serial and Batch Bundle",
        fields=["parent", "batch_no"],
    )
    bundle_to_batches: dict[str, set[str]] = defaultdict(set)
    for row in sbe_rows:
        if row.get("parent") and row.get("batch_no"):
            bundle_to_batches[str(row["parent"])].add(str(row["batch_no"]))

    direct = await fetch_in_chunks(
        client, "Delivery Note Item", "batch_no", unique, parent="Delivery Note",
        fields=["name", "parent", "batch_no", "serial_and_batch_bundle"],
    )
    bundled = await fetch_in_chunks(
        client, "Delivery Note Item", "serial_and_batch_bundle", bundle_to_batches.keys(),
        parent="Delivery Note", fields=["name", "parent", "batch_no", "serial_and_batch_bundle"],
    )
    rows_by_name = {str(r["name"]): r for r in (*direct, *bundled) if r.get("name")}
    parents = sorted({str(r["parent"]) for r in rows_by_name.values() if r.get("parent")})
    if not parents:
        return {}
    headers = await fetch_in_chunks(
        client,
        "Delivery Note",
        "name",
        parents,
        fields=["name", "company", "docstatus", "posting_date", "posting_time", "creation", "is_return"],
        extra_filters=[["company", "=", company], ["docstatus", "=", 1]],
    )
    header_map = {str(h["name"]): h for h in headers if h.get("name")}
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen: set[tuple[str, str]] = set()
    target_set = set(unique)
    for row in rows_by_name.values():
        header = header_map.get(str(row.get("parent") or ""))
        if not header:
            continue
        matched: set[str] = set()
        if row.get("batch_no") and str(row["batch_no"]) in target_set:
            matched.add(str(row["batch_no"]))
        bundle = str(row.get("serial_and_batch_bundle") or "")
        if bundle and bundle in bundle_to_batches:
            matched.update(bundle_to_batches[bundle] & target_set)
        for batch in matched:
            pair = (batch, str(header["name"]))
            if pair not in seen:
                seen.add(pair)
                out[batch].append(header)
    return out


# ---------------------------------------------------------------------------
# 1. Subcontracting soft patrol (including changed Receipt & Purchase Invoice)
# ---------------------------------------------------------------------------


async def _patrol_subcontracting(
    client: Any,
    pack: Mapping[str, Any],
    company: str,
    today: date,
    recent_since: str,
) -> int:
    config = (pack.get("nativeAttention") or {}).get("procurement") or {}
    if not config or not config.get("from"):
        return 0
    covered = set(config.get("coveredSuppliers") or [])
    rule_from = _day(config.get("from"))

    open_todos = await bounded_list(
        client,
        "ToDo",
        fields=["reference_name", "bizhub_todo_key"],
        filters=[["status", "=", "Open"], ["reference_type", "=", "Subcontracting Order"]],
        or_filters=[
            ["bizhub_todo_key", "like", "procurement:settlement_outstanding:%"],
            ["bizhub_todo_key", "like", "procurement:subcontract_fee_duplicated:%"],
        ],
        page_size=200,
        max_pages=10,
    )
    open_order_names = {str(r["reference_name"]) for r in open_todos if r.get("reference_name")}

    recent_orders = await bounded_list(
        client,
        "Subcontracting Order",
        fields=["name"],
        filters=[["company", "=", company], ["docstatus", "in", [1, 2]], ["modified", ">=", recent_since]],
        page_size=200,
        max_pages=10,
    )
    recent_names = {str(r["name"]) for r in recent_orders if r.get("name")}

    # Also include Subcontracting Orders referenced by recently modified Receipts or Purchase Invoices.
    recent_receipts = await bounded_list(
        client,
        "Subcontracting Receipt",
        fields=["name"],
        filters=[["company", "=", company], ["docstatus", "in", [1, 2]], ["modified", ">=", recent_since]],
        page_size=200,
        max_pages=10,
    )
    if recent_receipts:
        scr_items = await fetch_in_chunks(
            client,
            "Subcontracting Receipt Item",
            "parent",
            [str(r["name"]) for r in recent_receipts if r.get("name")],
            parent="Subcontracting Receipt",
            fields=["subcontracting_order"],
        )
        recent_names.update(str(r["subcontracting_order"]) for r in scr_items if r.get("subcontracting_order"))

    recent_invoices = await bounded_list(
        client,
        "Purchase Invoice",
        fields=["name"],
        filters=[["company", "=", company], ["docstatus", "in", [1, 2]], ["modified", ">=", recent_since]],
        page_size=200,
        max_pages=10,
    )
    if recent_invoices:
        pi_items = await fetch_in_chunks(
            client,
            "Purchase Invoice Item",
            "parent",
            [str(r["name"]) for r in recent_invoices if r.get("name")],
            parent="Purchase Invoice",
            fields=["purchase_order"],
        )
        pi_pos = sorted({str(r["purchase_order"]) for r in pi_items if r.get("purchase_order")})
        if pi_pos:
            linked_scos = await fetch_in_chunks(
                client,
                "Subcontracting Order",
                "purchase_order",
                pi_pos,
                fields=["name"],
                extra_filters=[["company", "=", company]],
            )
            recent_names.update(str(r["name"]) for r in linked_scos if r.get("name"))

    discovery_names: set[str] = set()
    if config.get("outstandingEnabled"):
        window = _due_window(pack, today)
        start = _start_day(config, "settlement_outstanding")
        if window and start:
            low, high = _daily_event_range(window, start, int(config.get("outstandingDays") or 0))
            if low <= high:
                due_orders = await bounded_list(
                    client,
                    "Subcontracting Order",
                    fields=["name"],
                    filters=[
                        ["company", "=", company],
                        ["docstatus", "=", 1],
                        ["transaction_date", "between", [low.isoformat(), high.isoformat()]],
                    ],
                    page_size=200,
                    max_pages=10,
                )
                discovery_names = {str(r["name"]) for r in due_orders if r.get("name")}

    target_names = sorted(open_order_names | recent_names | discovery_names)
    if not target_names:
        return 0

    company_rows = await bounded_list(
        client, "Company", fields=["name", "abbr"], filters=[["name", "=", company]], page_size=5, max_pages=1
    )
    abbr = str(company_rows[0].get("abbr") or "") if company_rows else ""
    suffix = f" - {abbr}" if abbr else ""

    orders = await fetch_in_chunks(
        client,
        "Subcontracting Order",
        "name",
        target_names,
        fields=["name", "company", "docstatus", "supplier", "transaction_date", "purchase_order"],
        extra_filters=[["company", "=", company]],
    )
    if not orders:
        return 0
    order_items = await fetch_in_chunks(
        client,
        "Subcontracting Order Item",
        "parent",
        [str(o["name"]) for o in orders],
        parent="Subcontracting Order",
        fields=["name", "parent", "item_code", "warehouse", "purchase_order_item"],
    )
    items_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in order_items:
        if row.get("parent"):
            items_by_order[str(row["parent"])].append(row)

    all_item_ids = sorted({str(r["name"]) for r in order_items if r.get("name")})
    all_pos = sorted({str(o["purchase_order"]) for o in orders if o.get("purchase_order")})

    received_by_item_wh: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    scr_rows = await fetch_in_chunks(
        client,
        "Subcontracting Receipt Item",
        "subcontracting_order_item",
        all_item_ids,
        parent="Subcontracting Receipt",
        fields=["subcontracting_order_item", "warehouse", "qty"],
        extra_filters=[["docstatus", "=", 1]],
    )
    for row in scr_rows:
        received_by_item_wh[(str(row.get("subcontracting_order_item") or ""), str(row.get("warehouse") or ""))] += _dec(row.get("qty"))

    billed_by_po_detail: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    pi_rows = await fetch_in_chunks(
        client,
        "Purchase Invoice Item",
        "purchase_order",
        all_pos,
        parent="Purchase Invoice",
        fields=["purchase_order", "po_detail", "qty"],
        extra_filters=[["docstatus", "=", 1]],
    )
    for row in pi_rows:
        billed_by_po_detail[(str(row.get("purchase_order") or ""), str(row.get("po_detail") or ""))] += _dec(row.get("qty"))

    synced = 0
    extra_wh_map = config.get("extraBillableWarehouseNames") or {}
    outstanding_days = int(config.get("outstandingDays") or 0)
    for sco in orders:
        sco_name = str(sco["name"])
        tx_day = _day(sco.get("transaction_date"))
        assessed: dict[str, str | None] = {
            "subcontract_fee_duplicated": None,
            "settlement_outstanding": None,
        }
        uses_rule = bool(
            sco.get("docstatus") == 1
            and sco.get("purchase_order")
            and tx_day
            and (not rule_from or tx_day >= rule_from)
            and (not covered or sco.get("supplier") in covered)
        )
        if uses_rule:
            supplier = str(sco.get("supplier") or "")
            extras = {str(wh) + suffix for wh in (extra_wh_map.get(supplier) or [])}
            over: list[str] = []
            outstanding: list[str] = []
            po_name = str(sco.get("purchase_order") or "")
            for row in items_by_order.get(sco_name, ()):
                po_detail = str(row.get("purchase_order_item") or "")
                if not po_detail:
                    continue
                billable_whs = {str(row.get("warehouse") or ""), *extras} - {""}
                if not billable_whs:
                    continue
                row_id = str(row.get("name") or "")
                received = sum((received_by_item_wh.get((row_id, wh), Decimal(0)) for wh in billable_whs), Decimal(0))
                billed = billed_by_po_detail.get((po_name, po_detail), Decimal(0))
                if billed > received:
                    over.append(f"{row.get('item_code')} 已计费 {billed}，可计费回收 {received}。")
                if config.get("outstandingEnabled") and received > billed and _due(today, tx_day, outstanding_days):
                    outstanding.append(f"{row.get('item_code')} 可计费回收 {received}，尚有 {received - billed} 未登记。")
            assessed["subcontract_fee_duplicated"] = "；".join(over) or None
            assessed["settlement_outstanding"] = "；".join(outstanding) or None

        is_discovery_only = sco_name in discovery_names and sco_name not in recent_names and sco_name not in open_order_names
        if is_discovery_only:
            assessed = {"settlement_outstanding": assessed.get("settlement_outstanding")}
        deadline = (tx_day + timedelta(days=outstanding_days)) if (tx_day and assessed.get("settlement_outstanding")) else None
        synced += await _sync_doc_findings(
            client,
            pack,
            "procurement",
            "Subcontracting Order",
            sco_name,
            tx_day,
            assessed,
            today,
            due_dates={"settlement_outstanding": deadline},
            discovery=is_discovery_only,
        )
    return synced


# ---------------------------------------------------------------------------
# 2. Stock / Sales / Stocktake soft patrol (full 5-group parity)
# ---------------------------------------------------------------------------


def _crystal_identity(label: str, config: Mapping[str, Any]) -> tuple[str, int, int] | None:
    pattern = config.get("crystalIdPattern")
    prefixes = {str(p).upper() for p in (config.get("numberedPrefixes") or [])}
    if not pattern or not prefixes:
        return None
    base = str(label or "").partition("@")[0]
    match = re.fullmatch(pattern, base, re.IGNORECASE)
    if match and match["prefix"].upper() in prefixes:
        return match["prefix"].upper(), int(match["batch"]), int(match["number"])
    return None


def _confirmed_sale_reduction(doc: Mapping[str, Any], items: list[dict[str, Any]], original: Decimal, shipped: Decimal, tolerance: Decimal) -> bool:
    if len(items) != 1:
        return False
    notes = re.split(r"[;；]", str(doc.get("instructions") or ""))
    matches = [m for note in notes if (m := _SALE_REDUCTION_RE.fullmatch(note.strip()))]
    if len(matches) != 1:
        return False
    stated, reduction = map(Decimal, matches[0].groups())
    return (
        0 < reduction < stated
        and shipped > 0
        and abs(stated - original) <= tolerance
        and abs(original - reduction - shipped) <= tolerance
    )


async def _check_same_day_round_trip(
    client: Any,
    doc: Mapping[str, Any],
    items: list[dict[str, Any]],
) -> dict[str, str | None]:
    if doc.get("docstatus") != 1 or not doc.get("posting_date"):
        return {_ROUND_TRIP_CODE: None}
    posting_date = str(doc["posting_date"])[:10]
    places: set[tuple[str, str]] = set()
    for row in items:
        item_code = str(row.get("item_code") or "")
        if not item_code:
            continue
        for wh_field in ("warehouse", "s_warehouse", "t_warehouse"):
            wh = str(row.get(wh_field) or "")
            if wh:
                places.add((item_code, wh))
    if not places:
        return {_ROUND_TRIP_CODE: None}

    found: list[str] = []
    for item_code, warehouse in sorted(places):
        entries = await bounded_list(
            client,
            "Stock Ledger Entry",
            fields=[
                "name", "actual_qty", "qty_after_transaction", "voucher_type",
                "voucher_no", "batch_no", "serial_and_batch_bundle",
            ],
            filters=[
                ["item_code", "=", item_code],
                ["warehouse", "=", warehouse],
                ["is_cancelled", "=", 0],
                ["posting_date", "=", posting_date],
            ],
            order_by="posting_datetime asc, creation asc, name asc",
            page_size=200,
            max_pages=10,
        )
        if not entries:
            continue
        # Use fetch_top(limit=1) so historical SLEs never trigger bounded_list overflow!
        before = await fetch_top(
            client,
            "Stock Ledger Entry",
            fields=["qty_after_transaction"],
            filters=[
                ["item_code", "=", item_code],
                ["warehouse", "=", warehouse],
                ["is_cancelled", "=", 0],
                ["posting_date", "<", posting_date],
            ],
            order_by="posting_datetime desc, creation desc, name desc",
            limit=1,
        )
        balance = _dec(before[0].get("qty_after_transaction")) if before else Decimal(0)

        sr_vouchers = sorted({str(e["voucher_no"]) for e in entries if e.get("voucher_type") == "Stock Reconciliation" and e.get("voucher_no")})
        revalued: set[str] = set()
        if sr_vouchers:
            sr_items = await fetch_in_chunks(
                client,
                "Stock Reconciliation Item",
                "parent",
                sr_vouchers,
                parent="Stock Reconciliation",
                fields=["parent", "qty", "current_qty"],
                extra_filters=[["item_code", "=", item_code], ["warehouse", "=", warehouse]],
            )
            by_parent: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for row in sr_items:
                by_parent[str(row["parent"])].append(row)
            revalued = {
                parent for parent, rows in by_parent.items()
                if rows and all(row.get("current_qty") is not None and _dec(row.get("qty")) == _dec(row.get("current_qty")) for row in rows)
            }

        se_vouchers = sorted({str(e["voucher_no"]) for e in entries if e.get("voucher_type") == "Stock Entry" and e.get("voucher_no")})
        with_counterpart: set[str] = set()
        if se_vouchers:
            se_headers = await fetch_in_chunks(
                client, "Stock Entry", "name", se_vouchers, fields=["name", "purpose"],
            )
            with_counterpart = {str(h["name"]) for h in se_headers if h.get("purpose") in _ROUND_TRIP_COUNTERPART_PURPOSES}

        internal_entries: list[tuple[dict[str, Any], Decimal]] = []
        for entry in entries:
            after_qty = _dec(entry.get("qty_after_transaction"))
            change = after_qty - balance
            balance = after_qty
            if (
                entry.get("voucher_type") in _INTERNAL_ROUND_TRIP_VOUCHERS
                and str(entry.get("voucher_no") or "") not in revalued
                and str(entry.get("voucher_no") or "") not in with_counterpart
                and change != 0
            ):
                internal_entries.append((entry, change))
        if not internal_entries:
            continue
        if all(e.get("voucher_type") != "Stock Reconciliation" for e, _ in internal_entries):
            bundles = {str(e.get("serial_and_batch_bundle") or "") for e, _ in internal_entries if e.get("serial_and_batch_bundle")}
            bundle_map = await _load_bundle_batches(client, bundles) if bundles else {}

            def _entry_batches(subset: list[dict[str, Any]]) -> set[str]:
                res: set[str] = set()
                for e in subset:
                    if e.get("batch_no"):
                        res.add(str(e["batch_no"]))
                    elif e.get("serial_and_batch_bundle"):
                        res.update(bundle_map.get(str(e["serial_and_batch_bundle"]), ()))
                return res

            if _entry_batches([e for e, c in internal_entries if c < 0]) != _entry_batches([e for e, c in internal_entries if c > 0]):
                continue
        moves = [c for _, c in internal_entries]
        running = Decimal(0)
        min_running = Decimal(0)
        for amount in moves:
            running += amount
            if running < min_running:
                min_running = running
        out_amt = -sum((a for a in moves if a < 0), Decimal(0))
        back_amt = sum((a for a in moves if a > 0), Decimal(0))
        if out_amt > 0 and out_amt == back_amt and min_running < 0:
            found.append(f"{item_code}（{warehouse}）出 {out_amt}、又入 {back_amt}")
    if not found:
        return {_ROUND_TRIP_CODE: None}
    more = f" 等 {len(found)} 处" if len(found) > 10 else ""
    return {_ROUND_TRIP_CODE: f"{posting_date} 同一天先出再照原数记回：" + "；".join(found[:10]) + more + "。"}


async def _batch_balance_in_warehouse(
    client: Any,
    batch: str,
    warehouse: str,
    posting_date: str,
) -> Decimal:
    """Bounded SLE sum for one batch in one warehouse through ``posting_date``."""
    sbe_rows = await bounded_list(
        client,
        "Serial and Batch Entry",
        parent="Serial and Batch Bundle",
        fields=["parent", "qty"],
        filters=[["batch_no", "=", batch]],
        page_size=200,
        max_pages=10,
    )
    bundle_qty = {str(r["parent"]): _dec(r.get("qty")) for r in sbe_rows if r.get("parent")}
    sle_direct = await bounded_list(
        client,
        "Stock Ledger Entry",
        fields=["name", "actual_qty"],
        filters=[
            ["warehouse", "=", warehouse],
            ["batch_no", "=", batch],
            ["is_cancelled", "=", 0],
            ["posting_date", "<=", posting_date],
        ],
        page_size=200,
        max_pages=10,
    )
    total = sum((_dec(r.get("actual_qty")) for r in sle_direct), Decimal(0))
    if bundle_qty:
        sle_bundled = await fetch_in_chunks(
            client,
            "Stock Ledger Entry",
            "serial_and_batch_bundle",
            bundle_qty.keys(),
            fields=["name", "serial_and_batch_bundle"],
            extra_filters=[
                ["warehouse", "=", warehouse],
                ["is_cancelled", "=", 0],
                ["posting_date", "<=", posting_date],
            ],
        )
        seen_names = {str(r["name"]) for r in sle_direct if r.get("name")}
        for row in sle_bundled:
            if str(row.get("name") or "") in seen_names:
                continue
            total += bundle_qty.get(str(row.get("serial_and_batch_bundle") or ""), Decimal(0))
    return total


async def _patrol_stock_sales_stocktake(
    client: Any,
    pack: Mapping[str, Any],
    profile: Mapping[str, Any],
    company: str,
    today: date,
    recent_since: str,
) -> int:
    native = pack.get("nativeAttention") or {}
    inv_cfg = native.get("inventory") or {}
    sales_cfg = native.get("sales") or {}
    st_cfg = native.get("stocktake") or {}
    synced = 0

    company_rows = await bounded_list(
        client, "Company", fields=["name", "abbr"], filters=[["name", "=", company]], page_size=5, max_pages=1
    )
    abbr = str(company_rows[0].get("abbr") or "") if company_rows else ""
    suffix = f" - {abbr}" if abbr else ""

    # Item group ancestor cache for _item_in_group
    item_groups = await bounded_list(
        client, "Item Group", fields=["name", "parent_item_group"], page_size=500, max_pages=10
    )
    parent_group_map = {str(r["name"]): str(r.get("parent_item_group") or "") for r in item_groups if r.get("name")}

    def _group_in_root(group: str | None, root: str | None) -> bool:
        if not group or not root:
            return False
        cur = str(group)
        seen: set[str] = set()
        while cur and cur not in seen:
            if cur == root:
                return True
            seen.add(cur)
            cur = parent_group_map.get(cur, "")
        return False

    item_cache: dict[str, dict[str, Any]] = {}

    async def _ensure_items(codes: Iterable[str]) -> None:
        missing = sorted({str(c) for c in codes if c and str(c) not in item_cache})
        if not missing:
            return
        rows = await fetch_in_chunks(
            client, "Item", "name", missing, fields=["name", "item_name", "item_group", "stock_uom"]
        )
        for row in rows:
            item_cache[str(row["name"])] = row

    hist_inbound_cache: dict[str, date | None] = {}

    async def _historical_inbound(batch: str) -> date | None:
        if batch in hist_inbound_cache:
            return hist_inbound_cache[batch]
        rows = await fetch_top(
            client,
            "Production Run",
            fields=["historical_inbound_date"],
            filters=[
                ["crystal_batch", "=", batch],
                ["docstatus", "<", 2],
                ["historical_inbound_date", "is", "set"],
            ],
            order_by="start_date desc, name desc",
            limit=1,
        )
        val = _day(rows[0].get("historical_inbound_date")) if rows else None
        hist_inbound_cache[batch] = val
        return val

    # ---- A. Stock Entry (scope: inventory) ----
    if inv_cfg and _first_day(inv_cfg):
        inv_first = _first_day(inv_cfg)
        open_inv = await bounded_list(
            client,
            "ToDo",
            fields=["reference_name"],
            filters=[
                ["status", "=", "Open"],
                ["reference_type", "=", "Stock Entry"],
                ["bizhub_todo_key", "like", "inventory:%"],
            ],
            page_size=200,
            max_pages=10,
        )
        open_se_names = {str(r["reference_name"]) for r in open_inv if r.get("reference_name")}
        recent_se = await bounded_list(
            client,
            "Stock Entry",
            fields=["name"],
            filters=[
                ["company", "=", company],
                ["docstatus", "in", [1, 2]],
                ["posting_date", ">=", inv_first.isoformat()],
                ["modified", ">=", recent_since],
            ],
            page_size=200,
            max_pages=20,
        )
        se_names = sorted(open_se_names | {str(r["name"]) for r in recent_se if r.get("name")})
        if se_names:
            se_docs = await fetch_in_chunks(
                client,
                "Stock Entry",
                "name",
                se_names,
                fields=[
                    "name", "company", "docstatus", "posting_date", "posting_time", "creation",
                    "stock_entry_type", "purpose", "bizhub_source", "bizhub_source_key",
                ],
                extra_filters=[["company", "=", company]],
            )
            se_items_all = await fetch_in_chunks(
                client,
                "Stock Entry Detail",
                "parent",
                [str(d["name"]) for d in se_docs],
                parent="Stock Entry",
                fields=[
                    "name", "parent", "item_code", "s_warehouse", "t_warehouse", "qty",
                    "transfer_qty", "batch_no", "serial_and_batch_bundle", "bizhub_line_key",
                ],
            )
            se_items_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
            all_bundles: set[str] = set()
            all_batches: set[str] = set()
            for row in se_items_all:
                se_items_map[str(row["parent"])].append(row)
                if row.get("batch_no"):
                    all_batches.add(str(row["batch_no"]))
                if row.get("serial_and_batch_bundle"):
                    all_bundles.add(str(row["serial_and_batch_bundle"]))
            bundle_map = await _load_bundle_batches(client, all_bundles) if all_bundles else {}
            for blist in bundle_map.values():
                all_batches.update(blist)
            batch_meta = await _load_batch_meta(client, all_batches)
            batch_ids = {b: str(m.get("batch_id") or b) for b, m in batch_meta.items()}

            receipt_types = set(inv_cfg.get("receiptTypes") or [])
            pickup_types = set(inv_cfg.get("pickupTypes") or [])
            return_receipt_types = set(inv_cfg.get("returnReceiptTypes") or [])
            gap_prefix = str(inv_cfg.get("gapPrefix") or "")
            gap_system = str(inv_cfg.get("gapSystem") or "")
            gap_batches = int(inv_cfg.get("gapBatches") or 0)
            station_names = inv_cfg.get("stationNames") or {}
            dup_places = int(inv_cfg.get("duplicateWeightPlaces") or 2)

            # Preload batch stock/delivery histories for rough batches in pickup/receipt docs
            rough_batches = [
                b for b in all_batches
                if _crystal_identity(_batch_label_text(b, batch_ids, profile), inv_cfg)
            ]
            batch_stock_history = await _stock_entries_for_batches(
                client, rough_batches, company,
                entry_types=sorted(receipt_types | pickup_types | return_receipt_types),
            )
            batch_dn_history = await _deliveries_for_batches(client, rough_batches, company)

            for doc in se_docs:
                doc_name = str(doc["name"])
                pdate = _day(doc.get("posting_date"))
                if not pdate or pdate < inv_first:
                    continue
                items = se_items_map.get(doc_name, [])
                rt = await _check_same_day_round_trip(client, doc, items)
                synced += await _sync_doc_findings(
                    client, pack, "inventory", "Stock Entry", doc_name, pdate, rt, today
                )
                se_type = str(doc.get("stock_entry_type") or "")

                if se_type in receipt_types:
                    assessed: dict[str, str | None] = dict.fromkeys(
                        ("duplicate_active_stock", "batch_gap_alert", "inbound_source_drift")
                    )
                    if doc.get("docstatus") == 1:
                        # Same-day receipt peers for duplicate_active_stock
                        same_day_se = await bounded_list(
                            client,
                            "Stock Entry",
                            fields=["name"],
                            filters=[
                                ["company", "=", company],
                                ["docstatus", "=", 1],
                                ["posting_date", "=", pdate.isoformat()],
                                ["stock_entry_type", "in", sorted(receipt_types)],
                            ],
                            page_size=200,
                            max_pages=5,
                        )
                        same_day_names = [str(r["name"]) for r in same_day_se if r.get("name")]
                        same_day_rows = await fetch_in_chunks(
                            client,
                            "Stock Entry Detail",
                            "parent",
                            same_day_names,
                            parent="Stock Entry",
                            fields=["name", "parent", "item_code", "t_warehouse", "transfer_qty", "batch_no", "serial_and_batch_bundle"],
                        )
                        sd_bundles = {str(r["serial_and_batch_bundle"]) for r in same_day_rows if r.get("serial_and_batch_bundle")}
                        sd_bundle_map = await _load_bundle_batches(client, sd_bundles) if sd_bundles else {}
                        sd_batches = {
                            b for r in same_day_rows
                            for b in _row_batches(r, sd_bundle_map)
                            if b not in batch_ids
                        }
                        if sd_batches:
                            extra_meta = await _load_batch_meta(client, sd_batches)
                            batch_meta.update(extra_meta)
                            for b, m in extra_meta.items():
                                batch_ids[b] = str(m.get("batch_id") or b)

                        for row in items:
                            if not row.get("t_warehouse"):
                                continue
                            r_batches = _row_batches(row, bundle_map)
                            for batch in r_batches:
                                label = _batch_label_text(batch, batch_ids, profile)
                                ident = _crystal_identity(label, inv_cfg)
                                if not ident:
                                    continue
                                prefix, number, furnace = ident
                                # batch_gap_alert
                                if gap_prefix and prefix == gap_prefix and gap_system and gap_batches > 0:
                                    st_name = str(station_names.get(str(furnace), str(furnace)))
                                    pred_rows = await fetch_top(
                                        client,
                                        "Production Run",
                                        fields=["run_no"],
                                        filters=[
                                            ["workstation", "=", st_name],
                                            ["crystal_system", "=", gap_system],
                                            ["docstatus", "<", 2],
                                            ["start_date", "<=", pdate.isoformat()],
                                        ],
                                        order_by="start_date desc, creation desc",
                                        limit=1,
                                    )
                                    prediction = str(pred_rows[0].get("run_no") or "") if pred_rows else ""
                                    target = re.fullmatch(r"([A-Z]+)(\d+)(?:-\d+)?", prediction)
                                    if target and target[1] == prefix and abs(int(target[2]) - number) >= gap_batches:
                                        assessed["batch_gap_alert"] = _msg(
                                            "batch_gap_alert", profile,
                                            label=label, station=furnace, prediction=prediction, gap=gap_batches,
                                        )
                                # inbound_source_drift
                                meta = batch_meta.get(batch) or {}
                                if meta.get("reference_doctype") == "Production Run" and meta.get("reference_name"):
                                    linked_run = str(meta["reference_name"])
                                    run_rows = await fetch_top(
                                        client,
                                        "Production Run",
                                        fields=["crystal_batch"],
                                        filters=[["name", "=", linked_run]],
                                        limit=1,
                                    )
                                    rec_batch = str(run_rows[0].get("crystal_batch") or "") if run_rows else ""
                                    if rec_batch and rec_batch != batch:
                                        if rec_batch not in batch_ids:
                                            rm = await _load_batch_meta(client, [rec_batch])
                                            batch_meta.update(rm)
                                            for rb, rmeta in rm.items():
                                                batch_ids[rb] = str(rmeta.get("batch_id") or rb)
                                        assessed["inbound_source_drift"] = (
                                            f"{label} 的批次来源轮次 {linked_run} 登记的是 {_batch_label_text(rec_batch, batch_ids, profile)}。"
                                        )
                                # duplicate_active_stock (same furnace, same day, same rounded weight, active stock > 0)
                                row_wt = round(_dec(row.get("transfer_qty")), dup_places)
                                for cand in same_day_rows:
                                    if not cand.get("t_warehouse") or cand.get("item_code") != row.get("item_code"):
                                        continue
                                    possible = _row_batches(cand, sd_bundle_map)
                                    if len(possible) != 1 or possible[0] == batch:
                                        continue
                                    if round(_dec(cand.get("transfer_qty")), dup_places) != row_wt:
                                        continue
                                    other_label = _batch_label_text(possible[0], batch_ids, profile)
                                    other_ident = _crystal_identity(other_label, inv_cfg)
                                    if other_ident and other_ident[0] == prefix and other_ident[2] == furnace:
                                        bal = await _batch_balance_in_warehouse(
                                            client, possible[0], str(cand["t_warehouse"]), pdate.isoformat()
                                        )
                                        if bal > 0:
                                            assessed["duplicate_active_stock"] = (
                                                f"{label} 和 {other_label} 同炉、同日、同重，请核对是否重复入库。"
                                            )
                    synced += await _sync_doc_findings(
                        client, pack, "inventory", "Stock Entry", doc_name, pdate, assessed, today
                    )

                elif se_type in pickup_types:
                    assessed = dict.fromkeys(("pickup_without_inbound", "date_inversion", "duplicate_outbound"))
                    if doc.get("docstatus") == 1:
                        for row in items:
                            if not row.get("s_warehouse"):
                                continue
                            for batch in _row_batches(row, bundle_map):
                                label = _batch_label_text(batch, batch_ids, profile)
                                if not _crystal_identity(label, inv_cfg):
                                    continue
                                history = batch_stock_history.get(batch, [])
                                receipts = [
                                    (h, r) for h, r in history
                                    if h["name"] != doc_name and h.get("stock_entry_type") in receipt_types and r.get("t_warehouse")
                                ]
                                first_receipt = min(receipts, key=lambda pair: _doc_key(pair[0]), default=(None, None))[0]
                                received = _day(first_receipt.get("posting_date")) if first_receipt else await _historical_inbound(batch)
                                if not received:
                                    assessed["pickup_without_inbound"] = f"{batch} 未找到正式批次入库。"
                                elif pdate < received:
                                    assessed["date_inversion"] = f"{batch} 领料日 {pdate.isoformat()} 早于入库日 {received.isoformat()}。"
                                if gap_prefix and label.startswith(gap_prefix):
                                    if _has_earlier_outbound(doc, batch, batch_dn_history.get(batch, []), history, pickup_types, return_receipt_types):
                                        assessed["duplicate_outbound"] = f"{batch} 前次出库与本次领料之间没有正式退货回库。"
                    synced += await _sync_doc_findings(
                        client, pack, "inventory", "Stock Entry", doc_name, pdate, assessed, today
                    )

                elif _is_finished_receipt(doc):
                    assessed = {"date_inversion": None}
                    if doc.get("docstatus") == 1:
                        crystals = sorted({
                            str(row.get("bizhub_line_key") or "").rpartition("#")[2].partition("~")[0]
                            for row in items if row.get("bizhub_line_key")
                        } - {""})
                        errors: list[str] = []
                        for crystal in crystals:
                            if not _crystal_identity(crystal, inv_cfg):
                                continue
                            b_rows = await bounded_list(
                                client, "Batch", fields=["name"], filters=[["description", "=", crystal]],
                                page_size=100, max_pages=2,
                            )
                            b_names = [str(r["name"]) for r in b_rows if r.get("name")]
                            if not b_names:
                                continue
                            b_hist = await _stock_entries_for_batches(client, b_names, company)
                            completions = {
                                _day(entry.get("posting_date"))
                                for b in b_names
                                for entry, r in b_hist.get(b, [])
                                if r.get("s_warehouse")
                                and entry.get("purpose") == "Repack"
                                and str(entry.get("bizhub_source") or "").startswith("processing_slice_count:")
                                and _day(entry.get("posting_date")) is not None
                            }
                            latest = max(completions, default=None)
                            if latest and pdate < latest:
                                errors.append(f"{crystal} 成品日 {pdate.isoformat()} 早于正式加工完成日 {latest.isoformat()}。")
                        assessed["date_inversion"] = "；".join(errors) or None
                    synced += await _sync_doc_findings(
                        client, pack, "inventory", "Stock Entry", doc_name, pdate, assessed, today
                    )

    # ---- B. Delivery Note (scope: sales) ----
    if sales_cfg and _first_day(sales_cfg):
        sales_first = _first_day(sales_cfg)
        open_sales = await bounded_list(
            client,
            "ToDo",
            fields=["reference_name"],
            filters=[
                ["status", "=", "Open"],
                ["reference_type", "=", "Delivery Note"],
                ["bizhub_todo_key", "like", "sales:%"],
            ],
            page_size=200,
            max_pages=10,
        )
        open_dn_names = {str(r["reference_name"]) for r in open_sales if r.get("reference_name")}
        recent_dn = await bounded_list(
            client,
            "Delivery Note",
            fields=["name"],
            filters=[
                ["company", "=", company],
                ["docstatus", "in", [0, 1, 2]],
                ["posting_date", ">=", sales_first.isoformat()],
                ["modified", ">=", recent_since],
            ],
            page_size=200,
            max_pages=20,
        )
        dn_names = sorted(open_dn_names | {str(r["name"]) for r in recent_dn if r.get("name")})
        if dn_names:
            dn_docs = await fetch_in_chunks(
                client,
                "Delivery Note",
                "name",
                dn_names,
                fields=[
                    "name", "company", "docstatus", "posting_date", "posting_time", "creation",
                    "is_return", "return_against", "instructions",
                ],
                extra_filters=[["company", "=", company]],
            )
            orig_dn_names = sorted({
                str(d["return_against"]) for d in dn_docs
                if d.get("is_return") and d.get("return_against")
            })
            all_dn_fetch = sorted({str(d["name"]) for d in dn_docs} | set(orig_dn_names))
            dn_items_all = await fetch_in_chunks(
                client,
                "Delivery Note Item",
                "parent",
                all_dn_fetch,
                parent="Delivery Note",
                fields=[
                    "name", "parent", "idx", "item_code", "stock_qty", "batch_no",
                    "serial_and_batch_bundle", "against_sales_order", "so_detail", "dn_detail",
                ],
            )
            dn_items_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
            dn_bundles: set[str] = set()
            dn_batches: set[str] = set()
            dn_item_codes: set[str] = set()
            for row in dn_items_all:
                dn_items_map[str(row["parent"])].append(row)
                if row.get("item_code"):
                    dn_item_codes.add(str(row["item_code"]))
                if row.get("batch_no"):
                    dn_batches.add(str(row["batch_no"]))
                if row.get("serial_and_batch_bundle"):
                    dn_bundles.add(str(row["serial_and_batch_bundle"]))
            await _ensure_items(dn_item_codes)
            dn_bundle_map = await _load_bundle_batches(client, dn_bundles) if dn_bundles else {}
            for blist in dn_bundle_map.values():
                dn_batches.update(blist)
            dn_batch_meta = await _load_batch_meta(client, dn_batches)
            dn_batch_ids = {b: str(m.get("batch_id") or b) for b, m in dn_batch_meta.items()}

            s_receipt_types = set(sales_cfg.get("receiptTypes") or [])
            s_pickup_types = set(sales_cfg.get("pickupTypes") or [])
            s_return_types = set(sales_cfg.get("returnReceiptTypes") or [])
            s_gap_prefix = str(sales_cfg.get("gapPrefix") or "")
            s_rough_group = str(sales_cfg.get("roughGroup") or "")
            s_slice_group = str(sales_cfg.get("sliceGroup") or "")
            wt_tol = _dec(sales_cfg.get("weightToleranceGrams"))
            ret_wt_tol = _dec(sales_cfg.get("returnWeightToleranceGrams"))

            rough_dn_batches = [
                b for b in dn_batches
                if _crystal_identity(_batch_label_text(b, dn_batch_ids, profile), sales_cfg)
            ]
            dn_stock_hist = await _stock_entries_for_batches(
                client, rough_dn_batches, company,
                entry_types=sorted(s_receipt_types | s_pickup_types | s_return_types),
            )
            dn_deliv_hist = await _deliveries_for_batches(client, rough_dn_batches, company)

            for doc in dn_docs:
                doc_name = str(doc["name"])
                pdate = _day(doc.get("posting_date"))
                if not pdate or pdate < sales_first:
                    continue
                items = dn_items_map.get(doc_name, [])
                assessed: dict[str, str | None] = dict.fromkeys((
                    "rough_sale_without_inbound",
                    "sales_return_without_inbound",
                    "sales_return_weight_mismatch",
                    "rough_sale_detail_pending",
                    "duplicate_outbound",
                    "rough_sale_weight_mismatch",
                    "document_link_missing",
                ))
                docstatus = int(doc.get("docstatus") or 0)
                is_return = bool(doc.get("is_return"))
                rough_rows = [
                    r for r in items
                    if _group_in_root((item_cache.get(str(r.get("item_code") or "")) or {}).get("item_group"), s_rough_group)
                ]
                if docstatus == 0:
                    if rough_rows and not is_return and any(not r.get("batch_no") and not r.get("serial_and_batch_bundle") for r in rough_rows):
                        assessed["rough_sale_detail_pending"] = "请补齐逐件货品的批次。"
                elif docstatus == 1:
                    orig_items: dict[str, dict[str, Any]] = {}
                    if is_return and doc.get("return_against"):
                        orig_items = {str(r["name"]): r for r in dn_items_map.get(str(doc["return_against"]), []) if r.get("name")}
                    for row in rough_rows:
                        r_batches = _row_batches(row, dn_bundle_map)
                        for batch in r_batches:
                            label = _batch_label_text(batch, dn_batch_ids, profile)
                            if not _crystal_identity(label, sales_cfg):
                                continue
                            hist = dn_stock_hist.get(batch, [])
                            receipts = [
                                (h, r) for h, r in hist
                                if h["name"] != doc_name and h.get("stock_entry_type") in s_receipt_types and r.get("t_warehouse")
                            ]
                            receipt, origin = min(receipts, key=lambda pair: _doc_key(pair[0]), default=(None, None))
                            if not receipt and not await _historical_inbound(batch):
                                code = "sales_return_without_inbound" if is_return else "rough_sale_without_inbound"
                                assessed[code] = f"{batch} 未找到正式批次入库。"
                            if not is_return:
                                if s_gap_prefix and label.startswith(s_gap_prefix):
                                    if _has_earlier_outbound(doc, batch, dn_deliv_hist.get(batch, []), hist, s_pickup_types, s_return_types):
                                        assessed["duplicate_outbound"] = f"{batch} 前次出库与本次销售之间没有正式退货回库。"
                                if origin is not None:
                                    origin_batches = [origin["batch_no"]] if origin.get("batch_no") else []
                                    if not origin_batches and origin.get("serial_and_batch_bundle"):
                                        ob_map = await _load_bundle_batches(client, [str(origin["serial_and_batch_bundle"])])
                                        origin_batches = ob_map.get(str(origin["serial_and_batch_bundle"]), [])
                                    if len(r_batches) == 1 and len(origin_batches) == 1:
                                        orig_w = _dec(origin.get("transfer_qty"))
                                        ship_w = abs(_dec(row.get("stock_qty")))
                                        if abs(ship_w - orig_w) > wt_tol and not _confirmed_sale_reduction(doc, items, orig_w, ship_w, wt_tol):
                                            assessed["rough_sale_weight_mismatch"] = f"{batch} 入库 {orig_w} 克，销售 {ship_w} 克。"
                        prior = orig_items.get(str(row.get("dn_detail") or ""))
                        if prior:
                            p_batches = _row_batches(prior, dn_bundle_map)
                            if len(r_batches) == 1 and len(p_batches) == 1 and r_batches == p_batches:
                                old_w = abs(_dec(prior.get("stock_qty")))
                                new_w = abs(_dec(row.get("stock_qty")))
                                if abs(old_w - new_w) > ret_wt_tol:
                                    assessed["sales_return_weight_mismatch"] = f"{r_batches[0]} 原发货 {old_w} 克，退货 {new_w} 克。"

                    # check_delivery_links
                    relevant = [
                        r for r in items
                        if is_return and any(
                            _group_in_root((item_cache.get(str(r.get("item_code") or "")) or {}).get("item_group"), grp)
                            for grp in (s_rough_group, s_slice_group) if grp
                        )
                    ]
                    if relevant and not doc.get("return_against"):
                        assessed["document_link_missing"] = "库存退货须关联原发货单。请先核对原发货单和发货行。"
                    else:
                        for row in items:
                            if bool(row.get("against_sales_order")) != bool(row.get("so_detail")):
                                assessed["document_link_missing"] = f"发货明细 {row.get('idx')} 须同时关联销售订单和原明细行。"
                                break
                            if row in relevant and not row.get("dn_detail"):
                                assessed["document_link_missing"] = f"退货明细 {row.get('idx')} 须关联原发货行。"
                                break

                synced += await _sync_doc_findings(
                    client, pack, "sales", "Delivery Note", doc_name, pdate, assessed, today
                )

    # ---- C. Stock Reconciliation (scope: stocktake) ----
    if st_cfg and _first_day(st_cfg):
        st_first = _first_day(st_cfg)
        open_st = await bounded_list(
            client,
            "ToDo",
            fields=["reference_name"],
            filters=[
                ["status", "=", "Open"],
                ["reference_type", "=", "Stock Reconciliation"],
                ["bizhub_todo_key", "like", "stocktake:%"],
            ],
            page_size=200,
            max_pages=10,
        )
        open_sr_names = {str(r["reference_name"]) for r in open_st if r.get("reference_name")}
        recent_sr = await bounded_list(
            client,
            "Stock Reconciliation",
            fields=["name"],
            filters=[
                ["company", "=", company],
                ["docstatus", "in", [1, 2]],
                ["posting_date", ">=", st_first.isoformat()],
                ["modified", ">=", recent_since],
            ],
            page_size=200,
            max_pages=20,
        )
        sr_names = sorted(open_sr_names | {str(r["name"]) for r in recent_sr if r.get("name")})
        if sr_names:
            sr_docs = await fetch_in_chunks(
                client,
                "Stock Reconciliation",
                "name",
                sr_names,
                fields=["name", "company", "docstatus", "posting_date", "purpose"],
                extra_filters=[["company", "=", company]],
            )
            sr_items_all = await fetch_in_chunks(
                client,
                "Stock Reconciliation Item",
                "parent",
                [str(d["name"]) for d in sr_docs],
                parent="Stock Reconciliation",
                fields=[
                    "name", "parent", "item_code", "warehouse", "qty", "current_qty",
                    "batch_no", "serial_and_batch_bundle", "current_serial_and_batch_bundle",
                ],
            )
            sr_items_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
            sr_item_codes: set[str] = set()
            sr_bundles: set[str] = set()
            for row in sr_items_all:
                sr_items_map[str(row["parent"])].append(row)
                if row.get("item_code"):
                    sr_item_codes.add(str(row["item_code"]))
                for bf in ("serial_and_batch_bundle", "current_serial_and_batch_bundle"):
                    if row.get(bf):
                        sr_bundles.add(str(row[bf]))
            await _ensure_items(sr_item_codes)
            sr_sbe_rows = await fetch_in_chunks(
                client,
                "Serial and Batch Entry",
                "parent",
                sr_bundles,
                parent="Serial and Batch Bundle",
                fields=["parent", "batch_no", "qty"],
                extra_filters=[["batch_no", "is", "set"], ["qty", "!=", 0]],
            ) if sr_bundles else []
            sr_bundle_batches: dict[str, set[str]] = defaultdict(set)
            for row in sr_sbe_rows:
                if row.get("parent") and row.get("batch_no"):
                    sr_bundle_batches[str(row["parent"])].add(str(row["batch_no"]))

            size_cache: dict[str, str | None] = {}
            size_suffix = str(_term("size_suffix", profile) or "")

            async def _batch_crystal_size(batch: str) -> str | None:
                if batch in size_cache:
                    return size_cache[batch]
                run_rows = await fetch_top(
                    client,
                    "Production Run",
                    fields=["run_size"],
                    filters=[["crystal_batch", "=", batch], ["docstatus", "<", 2]],
                    order_by="start_date desc, creation desc, name desc",
                    limit=1,
                )
                if run_rows and run_rows[0].get("run_size"):
                    val = str(run_rows[0]["run_size"])
                    size_cache[batch] = val
                    return val
                bm = await _load_batch_meta(client, [batch])
                meta = bm.get(batch) or {}
                if meta.get("reference_doctype") == "Production Run" and meta.get("reference_name"):
                    r2 = await fetch_top(
                        client,
                        "Production Run",
                        fields=["run_size"],
                        filters=[["name", "=", str(meta["reference_name"])], ["docstatus", "<", 2]],
                        limit=1,
                    )
                    if r2 and r2[0].get("run_size"):
                        val = str(r2[0]["run_size"])
                        size_cache[batch] = val
                        return val
                raw_sz = str(meta.get("bizhub_crystal_size") or "")
                val = raw_sz.removesuffix(size_suffix) if (raw_sz and size_suffix) else (raw_sz or None)
                size_cache[batch] = val
                return val

            limits_cfg = st_cfg.get("limits") or []
            for doc in sr_docs:
                doc_name = str(doc["name"])
                pdate = _day(doc.get("posting_date"))
                if not pdate or pdate < st_first:
                    continue
                items = sr_items_map.get(doc_name, [])
                rt = await _check_same_day_round_trip(client, doc, items)
                diff_reason: str | None = None
                if doc.get("docstatus") == 1 and doc.get("purpose") == "Stock Reconciliation" and limits_cfg:
                    totals: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
                    limit_by_group: dict[tuple[str, str], Decimal] = {}
                    counted: dict[tuple[str, str], set[str]] = defaultdict(set)
                    baseline: dict[tuple[str, str], set[str]] = defaultdict(set)
                    unknown: set[tuple[str, str]] = set()
                    for row in items:
                        if row.get("current_qty") is None:
                            continue
                        item = item_cache.get(str(row.get("item_code") or ""))
                        if not item:
                            continue
                        raw_wh = str(row.get("warehouse") or "")
                        wh = raw_wh.removesuffix(suffix) if suffix else raw_wh
                        for rule in limits_cfg:
                            units = rule.get("units") or {}
                            if (
                                item.get("item_group") != rule.get("itemGroup")
                                or item.get("stock_uom") not in units
                                or (rule.get("warehouses") and wh not in rule["warehouses"])
                                or (rule.get("itemNames") and item.get("item_name") not in rule["itemNames"])
                                or item.get("item_name") in (rule.get("exceptItemNames") or [])
                            ):
                                continue
                            label = str(rule["label"])
                            if rule.get("perItem"):
                                wh_group = next((g[0] for g in (rule.get("warehouseGroups") or []) if wh in g), None)
                                if wh_group is None:
                                    continue
                                label = f"{item.get('item_name')} {wh_group}"
                            bucket = (label, str(units[item["stock_uom"]]))
                            limit_by_group[bucket] = _dec(rule["limit"])
                            if rule.get("countBatches") and item.get("stock_uom") == rule["countBatches"]:
                                before_b = _sr_counted_batches(row, sr_bundle_batches, before=True)
                                after_b = _sr_counted_batches(row, sr_bundle_batches, before=False)
                                if before_b is None or after_b is None:
                                    unknown.add(bucket)
                                else:
                                    if sz := rule.get("crystalSize"):
                                        before_f = {b for b in before_b if await _batch_crystal_size(b) == sz}
                                        after_f = {b for b in after_b if await _batch_crystal_size(b) == sz}
                                        baseline[bucket].update(before_f)
                                        counted[bucket].update(after_f)
                                    else:
                                        baseline[bucket].update(before_b)
                                        counted[bucket].update(after_b)
                                if rule.get("crystalSize"):
                                    continue
                            elif rule.get("estimateFrom"):
                                grams = _dec(rule.get("estimatedGramsPerPiece"))
                                before_q, after_q = _dec(row.get("current_qty")), _dec(row.get("qty"))
                                if not grams or before_q % grams or after_q % grams:
                                    unknown.add(bucket)
                                else:
                                    totals[bucket] += (after_q - before_q) / grams
                            else:
                                totals[bucket] += _dec(row.get("qty")) - _dec(row.get("current_qty"))
                            break
                    for bucket in baseline.keys() | counted.keys():
                        totals[bucket] += Decimal(len(counted[bucket]) - len(baseline[bucket]))
                    over = [
                        (group, delta, limit_by_group[(group, unit)], unit)
                        for (group, unit), delta in sorted(totals.items())
                        if (group, unit) not in unknown and abs(delta) > limit_by_group[(group, unit)]
                    ]
                    diff_reason = "；".join(
                        f"{group}差额 {delta} {unit}，超过 {limit} {unit}"
                        for group, delta, limit, unit in over
                    ) or None
                assessed = {"stocktake_difference_limit": diff_reason, **rt}
                synced += await _sync_doc_findings(
                    client, pack, "stocktake", "Stock Reconciliation", doc_name, pdate, assessed, today
                )
    return synced


def _has_earlier_outbound(
    doc: Mapping[str, Any],
    batch: str,
    deliveries: list[dict[str, Any]],
    stock_entries: list[tuple[dict[str, Any], dict[str, Any]]],
    pickup_types: set[str],
    return_receipt_types: set[str],
) -> bool:
    entries: dict[tuple[tuple[str, str, str, str], str], bool] = {
        (_doc_key(note), str(note["name"])): bool(note.get("is_return"))
        for note in deliveries
    }
    for entry, _ in stock_entries:
        etype = str(entry.get("stock_entry_type") or "")
        if etype in pickup_types or etype in return_receipt_types:
            entries[(_doc_key(entry), str(entry["name"]))] = etype in return_receipt_types
    doc_k = _doc_key(doc)
    prior = next(
        (is_ret for (moment, _), is_ret in sorted(entries.items(), reverse=True) if moment < doc_k),
        None,
    )
    return prior is False


def _sr_counted_batches(
    row: Mapping[str, Any],
    bundle_batches: Mapping[str, set[str]],
    *,
    before: bool,
) -> set[str] | None:
    qty_field = "current_qty" if before else "qty"
    if not _dec(row.get(qty_field)):
        return set()
    bundle = str(row.get("current_serial_and_batch_bundle" if before else "serial_and_batch_bundle") or "")
    if bundle:
        found = bundle_batches.get(bundle)
        return set(found) if found else None
    return {str(row["batch_no"])} if row.get("batch_no") else None


# ---------------------------------------------------------------------------
# 3. Processing patrol (direct bounded DocType reads — ZERO report calls)
# ---------------------------------------------------------------------------


def _processing_segments(dates: list[date], max_gap_days: int) -> list[list[date]]:
    segments: list[list[date]] = []
    segment: list[date] = []
    prev: date | None = None
    for d in sorted(dates):
        if prev is not None and (d.year != prev.year or (d - prev).days > max_gap_days):
            segments.append(segment)
            segment = []
        segment.append(d)
        prev = d
    if segment:
        segments.append(segment)
    return segments


async def _processing_stocked_batches(
    client: Any,
    warehouses: set[str],
) -> set[str]:
    """Compute live positive-balance batches in processing warehouses via bounded SLE pagination.

    Any failure raises so the caller aborts before an empty balance could falsely close watches.
    """
    if not warehouses:
        return set()
    sle_rows = await bounded_list(
        client,
        "Stock Ledger Entry",
        fields=["name", "batch_no", "serial_and_batch_bundle", "actual_qty"],
        filters=[
            ["warehouse", "in", sorted(warehouses)],
            ["is_cancelled", "=", 0],
        ],
        order_by="name asc",
        page_size=500,
        max_pages=100,
    )
    balances: dict[str, Decimal] = defaultdict(Decimal)
    bundle_ids: set[str] = set()
    for row in sle_rows:
        if row.get("batch_no"):
            balances[str(row["batch_no"])] += _dec(row.get("actual_qty"))
        elif row.get("serial_and_batch_bundle"):
            bundle_ids.add(str(row["serial_and_batch_bundle"]))
    if bundle_ids:
        sbe_rows = await fetch_in_chunks(
            client,
            "Serial and Batch Entry",
            "parent",
            bundle_ids,
            parent="Serial and Batch Bundle",
            fields=["parent", "batch_no", "qty"],
            extra_filters=[["batch_no", "is", "set"]],
        )
        for row in sbe_rows:
            if row.get("batch_no"):
                balances[str(row["batch_no"])] += _dec(row.get("qty"))
    return {batch for batch, qty in balances.items() if qty > 0}


async def _patrol_processing(
    client: Any,
    pack: Mapping[str, Any],
    profile: Mapping[str, Any],
    company: str,
    today: date,
    recent_since: str,
) -> int:
    native = pack.get("nativeAttention") or {}
    config = native.get("processing") or {}
    watch = native.get(PROCESSING_WATCH) or {}
    if not config:
        return 0
    synced = 0

    company_rows = await bounded_list(
        client, "Company", fields=["name", "abbr"], filters=[["name", "=", company]], page_size=5, max_pages=1
    )
    abbr = str(company_rows[0].get("abbr") or "") if company_rows else ""
    suffix = f" - {abbr}" if abbr else ""
    warehouses = {str(wh) + suffix for wh in (config.get("warehouseNames") or [])}
    if not warehouses:
        return 0
    existing_whs = await bounded_list(
        client,
        "Warehouse",
        fields=["name"],
        filters=[["company", "=", company], ["name", "in", sorted(warehouses)]],
        page_size=100,
        max_pages=2,
    )
    if {str(r["name"]) for r in existing_whs} != warehouses:
        return 0

    # ---- A. Processing Watch (not_started_overdue / cutting_idle) ----
    if watch:
        # Abort before closing anything if stock balance read fails.
        stocked = await _processing_stocked_batches(client, warehouses)

        open_todos = await bounded_list(
            client,
            "ToDo",
            fields=["name", "reference_name", "bizhub_todo_key"],
            filters=[
                ["status", "=", "Open"],
                ["reference_type", "=", "Stock Entry"],
                ["bizhub_todo_key", "like", f"{PROCESSING_WATCH}:%"],
            ],
            page_size=200,
            max_pages=10,
        )
        open_by_pickup_all: dict[str, set[str]] = defaultdict(set)
        for row in open_todos:
            key = str(row.get("bizhub_todo_key") or "")
            parts = key.split(":", 2)
            if len(parts) == 3 and parts[1] in _PICKUP_RULES and row.get("reference_name"):
                open_by_pickup_all[str(row["reference_name"])].add(key)

        # Restrict open pickups to THIS company only!
        company_open_pickups: dict[str, dict[str, Any]] = {}
        if open_by_pickup_all:
            open_se_headers = await fetch_in_chunks(
                client,
                "Stock Entry",
                "name",
                open_by_pickup_all.keys(),
                fields=["name", "company", "docstatus", "posting_date", "posting_time", "creation", "stock_entry_type", "is_opening", "bizhub_source_key"],
                extra_filters=[["company", "=", company]],
            )
            company_open_pickups = {str(h["name"]): h for h in open_se_headers if h.get("name")}

        open_pickup_items = await fetch_in_chunks(
            client,
            "Stock Entry Detail",
            "parent",
            company_open_pickups.keys(),
            parent="Stock Entry",
            fields=["name", "parent", "s_warehouse", "t_warehouse", "batch_no", "serial_and_batch_bundle"],
        ) if company_open_pickups else []
        open_bundles = {str(r["serial_and_batch_bundle"]) for r in open_pickup_items if r.get("serial_and_batch_bundle")}
        open_bundle_map = await _load_bundle_batches(client, open_bundles) if open_bundles else {}
        open_batches = {
            b for r in open_pickup_items
            if r.get("s_warehouse") and str(r.get("t_warehouse") or "") in warehouses
            for b in _row_batches(r, open_bundle_map)
        }

        candidate_batches = sorted(stocked | open_batches)
        if candidate_batches:
            pickup_types = list(config.get("pickupTypes") or [])
            batch_meta = await _load_batch_meta(client, candidate_batches)
            batch_ids = {b: str(m.get("batch_id") or b) for b, m in batch_meta.items()}

            # All submitted pickups + cutting Repack entries for candidate_batches in THIS company
            all_se_hist = await _stock_entries_for_batches(client, candidate_batches, company)

            # Build per-batch pickup cycles and cutting completions
            pickups_by_batch: dict[str, list[dict[str, Any]]] = defaultdict(list)
            pickup_headers: dict[str, dict[str, Any]] = dict(company_open_pickups)
            pickup_batches_map: dict[str, list[str]] = defaultdict(list)
            cutting_by_batch: dict[str, list[dict[str, Any]]] = defaultdict(list)

            for batch in candidate_batches:
                seen_pickup: set[str] = set()
                seen_repack: set[str] = set()
                for entry, row in all_se_hist.get(batch, []):
                    ename = str(entry["name"])
                    pdate = _day(entry.get("posting_date"))
                    if not pdate or pdate > today:
                        continue
                    if (
                        entry.get("stock_entry_type") in pickup_types
                        and row.get("s_warehouse")
                        and str(row.get("t_warehouse") or "") in warehouses
                    ):
                        if ename not in seen_pickup:
                            seen_pickup.add(ename)
                            pickup_headers[ename] = entry
                            pickups_by_batch[batch].append({
                                "reference_name": ename,
                                "batch": batch,
                                "day": pdate,
                                "doc": entry,
                            })
                    elif (
                        entry.get("purpose") == "Repack"
                        and str(entry.get("bizhub_source") or "").startswith("processing_slice_count:")
                        and row.get("s_warehouse")
                    ):
                        if ename not in seen_repack:
                            seen_repack.add(ename)
                            cutting_by_batch[batch].append({
                                "name": ename,
                                "day": pdate,
                                "pickup": entry.get("bizhub_input_stock_entry"),
                            })
                pickups_by_batch[batch].sort(key=lambda p: (_doc_key(p["doc"]), p["reference_name"]))

            # Load full batch list per involved pickup so multi-batch subject uniqueness matches origin/main
            all_pickup_names = sorted(pickup_headers.keys())
            if all_pickup_names:
                all_p_items = await fetch_in_chunks(
                    client,
                    "Stock Entry Detail",
                    "parent",
                    all_pickup_names,
                    parent="Stock Entry",
                    fields=["parent", "s_warehouse", "t_warehouse", "batch_no", "serial_and_batch_bundle"],
                )
                p_bundles = {str(r["serial_and_batch_bundle"]) for r in all_p_items if r.get("serial_and_batch_bundle")}
                p_bundle_map = await _load_bundle_batches(client, p_bundles) if p_bundles else {}
                extra_b = {
                    b for r in all_p_items
                    if r.get("s_warehouse") and str(r.get("t_warehouse") or "") in warehouses
                    for b in _row_batches(r, p_bundle_map)
                    if b not in batch_ids
                }
                if extra_b:
                    extra_meta = await _load_batch_meta(client, extra_b)
                    for b, m in extra_meta.items():
                        batch_ids[b] = str(m.get("batch_id") or b)
                for row in all_p_items:
                    if row.get("s_warehouse") and str(row.get("t_warehouse") or "") in warehouses:
                        for b in _row_batches(row, p_bundle_map):
                            if b not in pickup_batches_map[str(row["parent"])]:
                                pickup_batches_map[str(row["parent"])].append(b)

            # Bounded Processing Task query for candidate_batches
            tasks = await fetch_in_chunks(
                client,
                "Processing Task",
                "batch",
                candidate_batches,
                fields=[
                    "name", "batch", "business_date", "operation", "pickup_stock_entry",
                    "seed_quantity", "seed_quantity_confirmed_date",
                ],
                extra_filters=[
                    ["docstatus", "<", 2],
                    ["voided", "=", 0],
                    ["business_date", "<=", today.isoformat()],
                ],
                order_by="business_date asc, creation asc",
            )
            tasks_by_batch: dict[str, list[dict[str, Any]]] = defaultdict(list)
            seeds_by_pickup_batch: dict[tuple[str, str], list[date]] = defaultdict(list)
            for t in tasks:
                tb = str(t.get("batch") or "")
                if not tb:
                    continue
                tasks_by_batch[tb].append(t)
                if int(t.get("seed_quantity") or 0) > 0 and t.get("pickup_stock_entry"):
                    fin = _day(t.get("seed_quantity_confirmed_date")) or _day(t.get("business_date"))
                    if fin and fin <= today:
                        seeds_by_pickup_batch[(str(t["pickup_stock_entry"]), tb)].append(fin)

            # Compute (pickup_name, batch) -> (last_task_day, finished_bool)
            cycles: dict[tuple[str, str], tuple[date | None, bool]] = {}
            latest_pickup_for_batch: dict[str, str] = {}
            for batch, plist in pickups_by_batch.items():
                if plist:
                    latest_pickup_for_batch[batch] = plist[-1]["reference_name"]
                b_tasks = tasks_by_batch.get(batch, [])
                b_cut = cutting_by_batch.get(batch, [])
                for idx, p in enumerate(plist):
                    pname = p["reference_name"]
                    start = p["day"]
                    later_days = [other["day"] for other in plist if other["day"] > start]
                    end = min(later_days) if later_days else None
                    own_cut = [
                        c for c in b_cut
                        if c.get("pickup") == pname
                        or (not c.get("pickup") and start <= c["day"] and (end is None or c["day"] < end))
                    ]
                    own_seeds = seeds_by_pickup_batch.get((pname, batch), [])
                    finished = bool(own_cut or own_seeds)
                    step_days: list[date] = []
                    for t in b_tasks:
                        td = _day(t.get("business_date"))
                        if not td:
                            continue
                        t_pickup = t.get("pickup_stock_entry")
                        if t_pickup:
                            if t_pickup == pname:
                                step_days.append(td)
                        elif start <= td and (end is None or td < end):
                            step_days.append(td)
                    last_day = max(step_days) if step_days else None
                    cycles[(pname, batch)] = (last_day, finished)

            not_started_days = int(config.get("notStartedDays") or 7)
            idle_days = int(config.get("idleDays") or 14)
            ns_start = _start_day(watch, "not_started_overdue")
            ci_start = _start_day(watch, "cutting_idle")

            def _watch_subject(batch: str) -> str:
                # Exact formal Batch.batch_id key (matches bizhub_erp.attention_keys.processing_watch_subject)
                return processing_watch_subject(_batch_label_text(batch, batch_ids, profile))

            def _eval_pickup(pname: str, batch: str) -> tuple[dict[str, str | None], dict[str, date | None]]:
                pdoc = pickup_headers.get(pname)
                picked = _day(pdoc.get("posting_date")) if pdoc else None
                dates_map: dict[str, date | None] = {"not_started_overdue": picked, "cutting_idle": picked}
                if not pdoc or pdoc.get("docstatus") != 1 or not picked or picked > today:
                    return {}, dates_map
                cycle = cycles.get((pname, batch))
                if cycle is None:
                    return {}, dates_map
                last_day, finished = cycle
                dates_map["cutting_idle"] = last_day or picked
                subject = _watch_subject(batch)
                assessed: dict[str, str | None] = {}
                if last_day or finished:
                    assessed["not_started_overdue"] = None
                elif ns_start and picked >= ns_start and _due(today, picked, not_started_days):
                    assessed["not_started_overdue"] = f"{subject} 领料后已满 {not_started_days} 天，未见加工记录。"
                if finished:
                    assessed["cutting_idle"] = None
                elif last_day and ci_start and last_day >= ci_start and _due(today, last_day, idle_days):
                    assessed["cutting_idle"] = f"{subject} 自 {last_day.isoformat()} 起已满 {idle_days} 天，未见正式成品数量。"
                return assessed, dates_map

            # Open / refresh overdue watches for stocked incomplete cycles (current pickup only)
            for (pname, batch), (_, finished) in sorted(cycles.items()):
                if batch not in stocked or finished or latest_pickup_for_batch.get(batch) != pname:
                    continue
                pdoc = pickup_headers.get(pname)
                if not pdoc:
                    continue
                pdate = _day(pdoc.get("posting_date"))
                if _is_opening_record(pdoc) and (pdate is None or pdate < date(2026, 1, 1)):
                    continue
                p_batches = pickup_batches_map.get(pname, [batch])
                subj_counts = Counter(_watch_subject(b) for b in p_batches)
                subject = _watch_subject(batch)
                if subj_counts[subject] != 1:
                    continue
                assessed, dates_map = _eval_pickup(pname, batch)
                eligible = {code: reason for code, reason in assessed.items() if reason}
                if not eligible:
                    continue
                due_dates = {
                    "not_started_overdue": (pdate + timedelta(days=not_started_days)) if pdate else None,
                    "cutting_idle": (dates_map["cutting_idle"] + timedelta(days=idle_days)) if dates_map.get("cutting_idle") else None,
                }
                synced += await _sync_doc_findings(
                    client, pack, PROCESSING_WATCH, "Stock Entry", pname, pdate, eligible, today,
                    subject=subject, dates=dates_map, due_dates=due_dates, discovery=True,
                )

            # Recheck and close ONLY company-scoped open watches with verified zero stock or formal progress
            for pname, pdoc in sorted(company_open_pickups.items()):
                open_keys = open_by_pickup_all.get(pname) or set()
                pdate = _day(pdoc.get("posting_date"))
                if (
                    pdoc.get("docstatus") != 1
                    or (_is_opening_record(pdoc) and (pdate is None or pdate < date(2026, 1, 1)))
                    or not pdate or pdate > today
                    or pdoc.get("stock_entry_type") not in pickup_types
                ):
                    continue
                p_batches = pickup_batches_map.get(pname, [])
                subj_counts = Counter(_watch_subject(b) for b in p_batches)
                for batch in p_batches:
                    subject = _watch_subject(batch)
                    codes = [
                        c for c in _PICKUP_RULES
                        if c in (watch.get("rules") or {}) and todo_key(PROCESSING_WATCH, c, subject) in open_keys
                    ]
                    if subj_counts[subject] != 1 or not codes:
                        continue
                    assessed, _ = _eval_pickup(pname, batch)
                    for code in codes:
                        if batch not in stocked:
                            note = f"批次 {batch} 已无加工仓结存；领料凭证 {pname}"
                        elif code in assessed and assessed[code] is None:
                            note = f"批次 {batch} 已有正式加工进展；领料凭证 {pname}"
                        else:
                            continue
                        synced += await _resolve_open_todo(
                            client, todo_key(PROCESSING_WATCH, code, subject), "Stock Entry", pname, note
                        )

    # ---- B. Processing Task manual_review_warning ----
    mrw_start = _start_day(config, "manual_review_warning")
    if mrw_start and config.get("mergeGapDays"):
        max_gap = int(config["mergeGapDays"])
        open_mrw = await bounded_list(
            client,
            "ToDo",
            fields=["reference_name"],
            filters=[
                ["status", "=", "Open"],
                ["reference_type", "=", "Processing Task"],
                ["bizhub_todo_key", "like", "processing:manual_review_warning:%"],
            ],
            page_size=200,
            max_pages=10,
        )
        open_task_names = {str(r["reference_name"]) for r in open_mrw if r.get("reference_name")}
        recent_tasks = await bounded_list(
            client,
            "Processing Task",
            fields=["name"],
            filters=[["docstatus", "<", 2], ["modified", ">=", recent_since]],
            page_size=200,
            max_pages=10,
        )
        task_names = sorted(open_task_names | {str(r["name"]) for r in recent_tasks if r.get("name")})
        if task_names:
            t_docs = await fetch_in_chunks(
                client,
                "Processing Task",
                "name",
                task_names,
                fields=["name", "batch", "spec", "business_date", "voided", "docstatus", "pickup_stock_entry"],
            )
            pairs = sorted({(str(t["batch"]), str(t["spec"])) for t in t_docs if t.get("batch") and t.get("spec")})
            pair_batches = sorted({b for b, _ in pairs})
            peer_tasks = await fetch_in_chunks(
                client,
                "Processing Task",
                "batch",
                pair_batches,
                fields=["name", "batch", "spec", "business_date", "pickup_stock_entry"],
                extra_filters=[["voided", "=", 0], ["docstatus", "<", 2]],
            ) if pair_batches else []
            by_pair: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for pt in peer_tasks:
                if pt.get("batch") and pt.get("spec"):
                    by_pair[(str(pt["batch"]), str(pt["spec"]))].append(pt)
            for t in t_docs:
                tname = str(t["name"])
                bday = _day(t.get("business_date"))
                reason: str | None = None
                if (
                    not t.get("voided")
                    and int(t.get("docstatus") or 0) < 2
                    and t.get("batch")
                    and t.get("spec")
                    and bday
                    and bday >= mrw_start
                ):
                    by_pickup: dict[str | None, list[date]] = defaultdict(list)
                    for peer in by_pair.get((str(t["batch"]), str(t["spec"])), ()):
                        pd = _day(peer.get("business_date"))
                        if pd:
                            by_pickup[peer.get("pickup_stock_entry") or None].append(pd)
                    seg_ends = [
                        seg[-1]
                        for dlist in by_pickup.values()
                        for seg in _processing_segments(dlist, max_gap)
                    ]
                    if len(seg_ends) > 1:
                        gap_days = (max(seg_ends) - min(seg_ends)).days
                        if gap_days > max_gap:
                            reason = _msg("processing_merge_warning", profile, gap_days=gap_days)
                synced += await _sync_doc_findings(
                    client, pack, "processing", "Processing Task", tname, bday,
                    {"manual_review_warning": reason}, today,
                )
    return synced


# ---------------------------------------------------------------------------
# 4. Production / Growth patrol (direct bounded DocType reads — 100% parity)
# ---------------------------------------------------------------------------


def _run_crystal_id(run: Mapping[str, Any]) -> str:
    suffix = f"-{run.get('workstation')}"
    run_no = str(run.get("run_no") or "")
    return run_no if run_no.endswith(suffix) else run_no + suffix


def _formal_lift(stages: list[dict[str, Any]], lift_stage: str) -> dict[str, Any] | None:
    return max(
        (
            row for row in stages
            if row.get("stage") == lift_stage
            and row.get("stage_date")
            and not row.get("voided")
            and row.get("source_kind") not in _LEGACY_SOURCES
        ),
        key=lambda row: _day(row.get("stage_date")) or date.min,
        default=None,
    )


def _forecast_due_date(run: Mapping[str, Any], cfg: Mapping[str, Any]) -> date | None:
    system = run.get("crystal_system")
    expected = _day(run.get("expected_lift_date"))
    if not expected or system not in (cfg.get("systems") or ()):
        return None
    if cfg.get("secondarySystem") and system == cfg["secondarySystem"]:
        basis = _LATE_BASIS_RE.search(str(run.get("forecast_basis") or ""))
        start = _day(run.get("start_date"))
        deadline = _day(basis[1]) if basis else (start + timedelta(days=int(cfg["secondaryForecastDays"])) if start else None)
    else:
        deadline = expected + timedelta(days=int(cfg.get("primaryForecastWindowDays") or 0) + int(cfg.get("primaryForecastGraceDays") or 0))
    return deadline + timedelta(days=1) if deadline else None


def _forecast_event_day(run: Mapping[str, Any]) -> date | None:
    return _day(run.get("start_date") or run.get("expected_lift_date"))


def _neighbor_stations(station: str) -> set[str]:
    return {
        station[:i] + digit + station[i + 1 :]
        for i in range(len(station))
        for digit in "0123456789"
        if digit != station[i] and (i != 0 or digit != "0")
    }


def _growth_inbound_date(run: Mapping[str, Any], receipt_dates: Iterable[Any], today: date) -> date | None:
    valid = [d for d in (_day(v) for v in receipt_dates) if d and d <= today]
    if valid:
        return min(valid)
    hist = _day(run.get("historical_inbound_date"))
    return hist if (hist and hist <= today) else None


def _secondary_identity(label: str, cfg: Mapping[str, Any]) -> re.Match[str] | None:
    prefix = cfg.get("secondaryPrefix")
    if not prefix:
        return None
    return re.fullmatch(rf"{re.escape(str(prefix))}(\d+)-(\d+)(?:@.*)?", label)


def _secondary_details(station: str, item: str, profile: Mapping[str, Any]) -> dict[str, str]:
    return {str(_term("station_id", profile) or "工位号"): station, "对象": item}


def _run_secondary_details(run: Mapping[str, Any], profile: Mapping[str, Any]) -> dict[str, str]:
    station = str(run.get("workstation") or "")
    label = str(run.get("run_no") or "")
    item = f"{label}-{station}" if label and not label.endswith(f"-{station}") else (label or station)
    return _secondary_details(station, item, profile)


def _run_still_terminated(
    run: Mapping[str, Any],
    stages: list[dict[str, Any]],
    pack: Mapping[str, Any],
    cfg: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> bool:
    if not run or int(run.get("docstatus") or 0) == 2:
        return False
    status = str(run.get("status") or "")
    system_cfg = ((pack.get("production") or {}).get("crystalSystems") or {}).get(str(run.get("crystal_system") or "")) or {}
    board_cfg = system_cfg.get("board") or {}
    terminal_statuses = {str(x) for x in (board_cfg.get("terminalStatuses") or ()) if x}
    if board_cfg.get("failedStatus"):
        terminal_statuses.add(str(board_cfg["failedStatus"]))
    if not terminal_statuses:
        terminal_statuses = set(_status_roles(profile)["closed"])
    if not status or status not in terminal_statuses or not run.get("end_date"):
        return False
    end_stages = {str(s) for s in (system_cfg.get("endStages") or ()) if s}
    if not end_stages:
        stage_cfg = _profile_section(profile, "stages")
        end_stages = {str(s) for s in (stage_cfg.get("defaultEndStages") or ()) if s}
        for k in ("complete", "stop"):
            if stage_cfg.get(k):
                end_stages.add(str(stage_cfg[k]))
        if cfg.get("liftStage"):
            end_stages.add(str(cfg["liftStage"]))
    return any(not r.get("voided") and r.get("stage") in end_stages and r.get("stage_date") for r in stages)


def _is_early_terminal_watch_row(row: Mapping[str, Any], cfg: Mapping[str, Any]) -> bool:
    codes = {str(c) for c in (cfg.get("earlyTerminalCodes") or ()) if str(c)}
    scope, _, suffix = str(row.get("bizhub_todo_key") or "").partition(":")
    code, sep, _ = suffix.partition(":")
    if sep:
        return scope in {"growth", "growth-watch"} and code in codes
    if scope != "growth-watch":
        return False
    patterns = [str(p) for p in (cfg.get("earlyTerminalReasonPatterns") or ()) if str(p)]
    if not patterns:
        return False
    text = _strip_html(str(row.get("description") or ""))
    return any(re.search(pat, text) for pat in patterns)


def _growth_timeline_order(
    rows: Iterable[dict[str, Any]],
    ordered_stages: list[str],
    same_day_swap_pairs: frozenset[frozenset[str]],
) -> list[dict[str, Any]]:
    """Exact mirror of bizhub_erp.production_rules.growth_timeline_order."""
    order = {stage: idx for idx, stage in enumerate(ordered_stages)}
    ordered = sorted(rows, key=lambda r: (str(r.get("stage_date") or ""), int(r.get("idx") or 0)))
    out: list[dict[str, Any]] = []
    for _, grp in groupby(ordered, key=lambda r: str(r.get("stage_date") or "")):
        day_rows = list(grp)
        present = {str(r.get("stage") or "") for r in day_rows}
        swappable = set().union(*(pair for pair in same_day_swap_pairs if pair <= present))
        steps = iter(sorted(
            (r for r in day_rows if str(r.get("stage") or "") in swappable),
            key=lambda r: order.get(str(r.get("stage") or ""), 10**6),
        ))
        out.extend(next(steps) if str(r.get("stage") or "") in swappable else r for r in day_rows)
    return out


def _growth_timeline_conflict(
    rows: Iterable[dict[str, Any]],
    ordered_stages: list[str],
    same_day_swap_pairs: frozenset[frozenset[str]],
    rework_pairs: frozenset[tuple[str, str]],
) -> dict[str, Any] | None:
    """Exact mirror of bizhub_erp.production_rules.growth_timeline_conflict."""
    order = {stage: idx for idx, stage in enumerate(ordered_stages)}
    previous: dict[str, Any] | None = None
    previous_order: int | None = None
    for row in _growth_timeline_order(rows, ordered_stages, same_day_swap_pairs):
        rank = order.get(str(row.get("stage") or ""))
        if previous is not None:
            pair = (str(previous.get("stage") or ""), str(row.get("stage") or ""))
            confirmed = "[human_confirmed_rework:" in str(row.get("remarks") or "")
            prev_date = str(previous.get("stage_date") or "")[:10]
            curr_date = str(row.get("stage_date") or "")[:10]
            if (
                confirmed
                or frozenset(pair) in same_day_swap_pairs
                or (pair in rework_pairs and prev_date < curr_date)
            ):
                previous_order = rank
            elif rank is not None and previous_order is not None and rank < previous_order:
                return row
        if rank is not None:
            previous_order = rank
        previous = row
    return None


def _eval_current_board_issues(
    run: Mapping[str, Any],
    stages: list[dict[str, Any]],
    system_cfg: Mapping[str, Any],
    board_cfg: Mapping[str, Any],
    profile: Mapping[str, Any],
    today: date,
    overdue: bool,
    inbound: date | None,
    receipt_names: list[str],
) -> list[dict[str, Any]]:
    """Pure generic evaluation of current-run board issues matching growth_anomalies._current_issues."""
    stage_cfg = _profile_section(profile, "stages")
    seed_stage = str(stage_cfg.get("seed") or "")
    growing_stage = str(stage_cfg.get("growing") or "")
    ordered_stages = list(system_cfg.get("stages") or stage_cfg.get("defaultStages") or [])
    end_stages = set(system_cfg.get("endStages") or stage_cfg.get("defaultEndStages") or [])
    same_day_swap_pairs = frozenset(
        frozenset(str(x) for x in pair)
        for pair in (system_cfg.get("sameDaySwapPairs") or ())
        if isinstance(pair, (list, tuple)) and len(pair) == 2
    )
    rework_pairs = frozenset(
        (str(pair[0]), str(pair[1]))
        for pair in (system_cfg.get("reworkPairs") or ())
        if isinstance(pair, (list, tuple)) and len(pair) == 2
    )

    events = [r for r in stages if not r.get("voided") and r.get("stage_date")]
    events.sort(key=lambda r: (_day(r.get("stage_date")) or date.min, int(r.get("idx") or 0)))
    observed = _growth_timeline_order(
        (r for r in events if r.get("source_kind") != "migration"),
        ordered_stages,
        same_day_swap_pairs,
    )
    latest = observed[-1] if observed else None
    if not latest:
        return []

    # Anchor & plan windows (exact mirror of growth_anomalies._plan_dates + _project)
    offsets = (system_cfg.get("planDaysBySize") or {}).get(str(run.get("run_size") or "")) or {}
    windows_spec = {s: offsets[s] for s in ordered_stages if s in offsets}
    win_order = {s: i for i, s in enumerate(windows_spec)}

    def _anchor_for(allowed: set[str]) -> dict[str, Any] | None:
        return max(
            (e for e in observed if e.get("stage") in allowed),
            key=lambda e: (_day(e.get("stage_date")) or date.min, win_order.get(str(e.get("stage")), -1)),
            default=None,
        )

    non_last = set(list(windows_spec)[:-1])
    anchor = _anchor_for(non_last)
    plan_start = (_day(anchor.get("stage_date")) - timedelta(days=int(windows_spec[anchor["stage"]][0]))) if anchor else None
    windows = {
        s: (plan_start + timedelta(days=int(lo)), plan_start + timedelta(days=int(hi)))
        for s, (lo, hi) in windows_spec.items()
    } if plan_start else {}

    melt = next((_day(e.get("stage_date")) for e in observed if e.get("stage") == board_cfg.get("startStage")), None)
    start_anchor = melt or _day(run.get("start_date"))
    dates_win = {
        s: (start_anchor + timedelta(days=int(lo)), start_anchor + timedelta(days=int(hi)))
        for s, (lo, hi) in windows_spec.items()
    } if start_anchor else {}
    audit_anchor = _anchor_for(set(windows_spec.keys()) - end_stages)
    audit_start = (_day(audit_anchor.get("stage_date")) - timedelta(days=int(windows_spec[audit_anchor["stage"]][0]))) if audit_anchor else melt
    terminal_plan = {
        s: (audit_start + timedelta(days=int(lo)), audit_start + timedelta(days=int(hi)))
        for s, (lo, hi) in windows_spec.items()
    } if audit_start else {}

    through = (
        _day(latest.get("stage_date"))
        if latest.get("stage") in end_stages and run.get("status") in (board_cfg.get("terminalStatuses") or ())
        else today
    ) or today
    predicted = next((s for s, (lo, _) in reversed(list(windows.items())) if lo <= through), None)

    def _mk_issue(code: str, ev: Mapping[str, Any], *, desc: str | None = None) -> dict[str, Any]:
        return {
            "run": str(run["name"]),
            "code": code,
            "event_date": _day(ev.get("stage_date")) or _day(run.get("start_date")) or today,
            "description": desc or _anomaly_message(code, profile),
        }

    result: list[dict[str, Any]] = []
    start_d = _day(run.get("start_date"))
    end_d = _day(run.get("end_date"))
    if start_d and end_d and end_d < start_d:
        result.append(_mk_issue("invalid_timeline", latest))

    # Timeline order conflict (exact mirror of production_rules.growth_timeline_conflict)
    if not result:
        conflict_ev = _growth_timeline_conflict(events, ordered_stages, same_day_swap_pairs, rework_pairs)
        if conflict_ev is not None:
            note = None
            if conflict_ev.get("stage") in end_stages and inbound and receipt_names:
                lift = _formal_lift(stages, str(board_cfg.get("liftStage") or ""))
                if lift:
                    note = _msg(
                        "wrong_terminal_note", profile,
                        item=_run_crystal_id(run),
                        lift_day=_day(lift.get("stage_date")),
                        inbound=inbound,
                        later_day=_day(conflict_ev.get("stage_date")),
                        later_stage=conflict_ev.get("stage"),
                    )
            result.append(_mk_issue("invalid_timeline", conflict_ev, desc=note))

    latest_day = _day(latest.get("stage_date"))
    if not latest_day:
        return result
    if latest.get("stage") in end_stages:
        stop_stage = str(board_cfg.get("stopStage") or stage_cfg.get("stop") or "")
        lift_stage = str(board_cfg.get("liftStage") or stage_cfg.get("complete") or "")
        start_stage = str(board_cfg.get("startStage") or stage_cfg.get("start") or "")
        audit = next((e for e in reversed(observed) if e.get("stage") == stop_stage), None)
        if audit is None and latest.get("stage") == lift_stage and seed_stage:
            obs_names = [e.get("stage") for e in observed]
            if start_stage in obs_names and seed_stage in obs_names and obs_names.index(start_stage) < obs_names.index(seed_stage) < len(obs_names) - 1:
                audit = latest
        expected = terminal_plan.get(str(audit.get("stage") or ""), (None, None))[0] if audit else None
        actual_date = _day(audit.get("stage_date")) if audit else None
        days_early = (expected - actual_date).days if (expected and actual_date) else 0
        early = bool(expected and days_early > int(board_cfg.get("earlyDays") or 0))
        if early and overdue and audit is not None:
            note = _msg(
                "early_terminal_restart_overdue_detail", profile,
                actual_date=actual_date, stage=audit.get("stage"), expected=expected,
                days=days_early, start_stage=start_stage,
            )
            result.append(_mk_issue("early_terminal_restart_overdue", audit, desc=note))
        elif early and audit is not None:
            note = _msg(
                "early_terminal_detail", profile,
                actual_date=actual_date, stage=audit.get("stage"), expected=expected, days=days_early,
            )
            result.append(_mk_issue("early_terminal", audit, desc=note))
        elif overdue:
            result.append(_mk_issue("restart_overdue", latest))
        if start_d and start_d > latest_day:
            result.append(_mk_issue("terminal_conflict", latest))
    elif (
        latest.get("stage") in dates_win
        and latest.get("stage") in (board_cfg.get("driftStages") or ())
        and not (seed_stage and growing_stage and latest.get("stage") == seed_stage and predicted == growing_stage)
    ):
        lo, hi = dates_win[str(latest["stage"])]
        drift = max((lo - latest_day).days, (latest_day - hi).days)
        if drift > int(board_cfg.get("driftDays") or 0) and (today - latest_day).days <= int(board_cfg.get("recentDays") or 0) and not result:
            result.append(_mk_issue("stage_mismatch", latest))

    if (
        latest.get("stage") not in end_stages
        and run.get("status") in (board_cfg.get("terminalStatuses") or ())
        and not any(e.get("stage") in end_stages for e in events)
    ):
        result.append(_mk_issue("terminal_stage_missing", latest))

    if (
        latest.get("stage") == board_cfg.get("startStage")
        and (today - latest_day).days > int(board_cfg.get("followupDays") or 0)
        and predicted in {None, board_cfg.get("startStage")}
    ):
        result.append(_mk_issue("chemical_followup_missing", latest))
    return result


async def _patrol_production(
    client: Any,
    pack: Mapping[str, Any],
    profile: Mapping[str, Any],
    company: str,
    today: date,
    recent_since: str,
) -> int:
    native = pack.get("nativeAttention") or {}
    raw_cfg = native.get("growth") or {}
    cfg = _normalize_attention_config(raw_cfg, profile)
    if not cfg:
        return 0
    inv_cfg = native.get("inventory") or {}
    prod_pack = pack.get("production") or {}
    board_thresholds = (prod_pack.get("growthBoard") or {}).get("thresholds") or {}
    systems_cfg = prod_pack.get("crystalSystems") or {}
    sample_prefix = str(_profile_section(profile, "keys").get("sample_source_key_prefix") or "")
    migrated_prefixes = tuple(_profile_section(profile, "keys").get("migrated_receipt_prefixes") or ())
    synced = 0

    # Company-scoped Workstations via Plant Floor
    floors = await bounded_list(
        client, "Plant Floor", fields=["name"], filters=[["company", "=", company]], page_size=100, max_pages=2
    )
    floor_names = [str(f["name"]) for f in floors if f.get("name")]
    if not floor_names:
        return 0
    workstations = await bounded_list(
        client,
        "Workstation",
        fields=["name", "workstation_type", "disabled", "plant_floor"],
        filters=[["plant_floor", "in", floor_names]],
        page_size=200,
        max_pages=5,
    )
    station_map = {str(w["name"]): w for w in workstations if w.get("name")}
    if not station_map:
        return 0

    ws_systems = cfg.get("workstationSystems") or {}
    hist_furnaces = cfg.get("historicalFurnaces") or {}

    def _station_system(station: str, ev_date: date) -> str | None:
        assignment = hist_furnaces.get(str(station))
        if assignment and _day(assignment.get("from")) and ev_date < _day(assignment["from"]):
            return str(assignment.get("previous") or "")
        w = station_map.get(station)
        return str(ws_systems.get(w.get("workstation_type")) or "") if w else None

    # Load all non-cancelled actual Production Runs for THIS company's workstations (bounded!)
    run_filters: list[list[Any]] = [
        ["workstation", "in", sorted(station_map.keys())],
        ["docstatus", "<", 2],
        # 计划和弃用草稿都不是实际轮次（弃用只留痕不删，#4589）。
        ["status", "not in", [cfg["planStatus"], cfg["discardedStatus"]]],
    ]
    if sample_prefix:
        run_filters.append(["bizhub_source_key", "not like", f"{sample_prefix}%"])
    all_runs = await bounded_list(
        client,
        "Production Run",
        fields=[
            "name", "workstation", "run_no", "crystal_system", "run_size", "status", "docstatus",
            "start_date", "end_date", "expected_lift_date", "forecast_basis",
            "bizhub_forecast_attention_date", "crystal_batch", "historical_inbound_date",
            "bizhub_source_key", "creation", "modified",
        ],
        filters=run_filters,
        order_by="start_date desc, creation desc, name desc",
        page_size=500,
        max_pages=20,
    )
    run_map = {str(r["name"]): r for r in all_runs if r.get("name")}

    # Determine current run per workstation
    current_by_station: dict[str, dict[str, Any]] = {}
    runs_by_station: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in all_runs:
        st = str(r.get("workstation") or "")
        runs_by_station[st].append(r)
        if st not in current_by_station:
            current_by_station[st] = r

    # Open growth & growth-watch & inventory:cycle_lag ToDos (filtered to THIS company's runs!)
    open_growth_todos = await bounded_list(
        client,
        "ToDo",
        fields=["name", "modified", "bizhub_todo_key", "description", "reference_type", "reference_name"],
        filters=[["status", "=", "Open"], ["reference_type", "=", "Production Run"]],
        or_filters=[
            ["bizhub_todo_key", "like", "growth:%"],
            ["bizhub_todo_key", "like", "growth-watch:%"],
            ["bizhub_todo_key", "like", "inventory:cycle_lag:%"],
        ],
        page_size=200,
        max_pages=20,
    )
    # Include cancelled runs referenced by open ToDos in THIS company so they can be checked/closed
    extra_open_run_names = {
        str(t["reference_name"]) for t in open_growth_todos
        if t.get("reference_name") and str(t["reference_name"]) not in run_map
    }
    if extra_open_run_names:
        extra_runs = await fetch_in_chunks(
            client,
            "Production Run",
            "name",
            extra_open_run_names,
            fields=[
                "name", "workstation", "run_no", "crystal_system", "run_size", "status", "docstatus",
                "start_date", "end_date", "expected_lift_date", "forecast_basis",
                "bizhub_forecast_attention_date", "crystal_batch", "historical_inbound_date",
                "bizhub_source_key", "creation", "modified",
            ],
            extra_filters=[["workstation", "in", sorted(station_map.keys())]],
        )
        for r in extra_runs:
            run_map[str(r["name"])] = r

    company_open_todos = [t for t in open_growth_todos if str(t.get("reference_name") or "") in run_map]

    # Identify all runs needing stage rows (current runs, open-ToDo runs, recent runs, secondary lifts, forecast window)
    c_fc = _code_of("forecast_overdue", profile)
    c_inv = _code_of("primary_inventory_without_completion", profile)
    c_stale = _code_of("primary_completion_stale_exact", profile)
    c_unk = _code_of("primary_completion_unknown", profile)
    c_amb = _code_of("primary_completion_ambiguous", profile)
    c_s_amb = _code_of("secondary_ambiguous", profile)
    c_s_miss = _code_of("secondary_missing", profile)
    c_s_inv_st = _code_of("secondary_invalid_station", profile)
    c_s_bm = _code_of("secondary_batch_mismatch", profile)
    c_s_conf = _code_of("secondary_station_conflict", profile)
    c_s_no_lift = _code_of("secondary_inbound_without_recent", profile)

    sec_system = str(cfg.get("secondarySystem") or "")
    prim_system = str(cfg.get("primarySystem") or "")
    lift_stage = str(cfg.get("liftStage") or "完工")
    sec_match_days = timedelta(days=int(cfg.get("secondaryMatchDays") or 0))
    sec_near_days = timedelta(days=int(cfg.get("secondaryNearbyLiftDays") or 0))

    sec_codes = (c_s_amb, c_s_miss, c_s_inv_st, c_s_bm, c_s_conf, c_s_no_lift)
    sec_starts = [d for d in (_start_day(cfg, c) for c in sec_codes) if d is not None]
    sec_since = (min(sec_starts) - sec_match_days) if sec_starts else None

    stage_target_runs: set[str] = {str(r["name"]) for r in current_by_station.values()}
    stage_target_runs.update(str(t["reference_name"]) for t in company_open_todos if t.get("reference_name"))
    for r in all_runs:
        rname = str(r["name"])
        if str(r.get("modified") or "") >= recent_since:
            stage_target_runs.add(rname)
        elif sec_system and r.get("crystal_system") == sec_system and (not sec_since or (_day(r.get("start_date")) or date.max) >= sec_since - timedelta(days=60)):
            stage_target_runs.add(rname)
        elif r.get("bizhub_forecast_attention_date"):
            stage_target_runs.add(rname)

    # Also include successor runs after open early-terminal watches for close_restarted_watches
    for t in company_open_todos:
        if _is_early_terminal_watch_row(t, cfg):
            old_run = run_map.get(str(t["reference_name"]))
            if old_run:
                for peer in runs_by_station.get(str(old_run.get("workstation") or ""), ()):
                    if peer.get("run_no") != old_run.get("run_no"):
                        stage_target_runs.add(str(peer["name"]))

    stages_rows = await fetch_in_chunks(
        client,
        "Production Run Stage",
        "parent",
        stage_target_runs,
        parent="Production Run",
        fields=["name", "parent", "idx", "stage", "stage_date", "voided", "source_kind", "remarks"],
        order_by="idx asc, name asc",
    )
    stages_by_run: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in stages_rows:
        if row.get("parent"):
            stages_by_run[str(row["parent"])].append(row)

    # Load submitted growth receipts for THIS company (bounded!)
    receipt_types = list(cfg.get("receiptTypes") or [])
    receipt_docs = await bounded_list(
        client,
        "Stock Entry",
        fields=[
            "name", "company", "docstatus", "posting_date", "posting_time", "creation",
            "stock_entry_type", "purpose", "bizhub_source", "bizhub_source_key",
        ],
        filters=[
            ["company", "=", company],
            ["docstatus", "=", 1],
            ["stock_entry_type", "in", receipt_types],
            ["posting_date", "<=", today.isoformat()],
        ],
        order_by="posting_date asc, posting_time asc, creation asc, name asc",
        page_size=500,
        max_pages=40,
    ) if receipt_types else []
    growth_receipts = [d for d in receipt_docs if _is_growth_receipt(d) or (
        migrated_prefixes and d.get("purpose") == "Material Receipt"
        and str(d.get("bizhub_source_key") or "").startswith(migrated_prefixes)
    )]
    receipt_map = {str(d["name"]): d for d in growth_receipts}
    rec_items = await fetch_in_chunks(
        client,
        "Stock Entry Detail",
        "parent",
        receipt_map.keys(),
        parent="Stock Entry",
        fields=["parent", "t_warehouse", "batch_no", "serial_and_batch_bundle"],
    ) if receipt_map else []
    rec_bundles = {str(r["serial_and_batch_bundle"]) for r in rec_items if r.get("serial_and_batch_bundle")}
    rec_bundle_map = await _load_bundle_batches(client, rec_bundles) if rec_bundles else {}

    all_rec_batches: set[str] = {str(r["crystal_batch"]) for r in run_map.values() if r.get("crystal_batch")}
    receipts_by_batch: dict[str, list[dict[str, Any]]] = defaultdict(list)
    receipt_batches_map: dict[str, set[str]] = defaultdict(set)
    for row in rec_items:
        if not row.get("t_warehouse"):
            continue
        rdoc = receipt_map.get(str(row["parent"]))
        if not rdoc or not _is_growth_receipt(rdoc):
            continue
        for b in _row_batches(row, rec_bundle_map):
            all_rec_batches.add(b)
            receipt_batches_map[str(rdoc["name"])].add(b)
            if rdoc not in receipts_by_batch[b]:
                receipts_by_batch[b].append(rdoc)

    batch_meta = await _load_batch_meta(client, all_rec_batches) if all_rec_batches else {}
    batch_ids = {b: str(m.get("batch_id") or b) for b, m in batch_meta.items()}

    # ---- A. close_restarted_watches (company-scoped) ----
    for t in company_open_todos:
        if not _is_early_terminal_watch_row(t, cfg):
            continue
        rname = str(t["reference_name"])
        run = run_map.get(rname)
        if not run or int(run.get("docstatus") or 0) == 2:
            continue
        r_start, r_end = _day(run.get("start_date")), _day(run.get("end_date"))
        if not run.get("workstation") or not run.get("run_no") or not (r_start or r_end):
            continue
        anchor_day = max(d for d in (r_start, r_end) if d is not None)
        restart: tuple[str, date] | None = None
        for succ in sorted(
            runs_by_station.get(str(run["workstation"]), ()),
            key=lambda x: (_day(x.get("start_date")) or date.max, str(x.get("name") or "")),
        ):
            s_start = _day(succ.get("start_date"))
            if (
                succ.get("run_no") == run.get("run_no")
                or not s_start
                or s_start < anchor_day
                or s_start > today
                or (r_start and s_start <= r_start)
            ):
                continue
            start_stage = str(((systems_cfg.get(str(succ.get("crystal_system") or "")) or {}).get("board") or {}).get("startStage") or "")
            if not start_stage:
                continue
            melts = [
                _day(ev.get("stage_date"))
                for ev in stages_by_run.get(str(succ["name"]), ())
                if not ev.get("voided")
                and ev.get("source_kind") not in _LEGACY_SOURCES
                and ev.get("stage") == start_stage
                and _day(ev.get("stage_date")) is not None
                and s_start <= _day(ev.get("stage_date")) <= today
            ]
            if melts:
                restart = (start_stage, min(melts))
                break
        if restart:
            st_stage, melt_day = restart
            lifted_prefix = _msg("restarted_lifted_prefix", profile) if run.get("status") == cfg["liftedStatus"] else ""
            note = _msg("restarted_close_note", profile, lifted=lifted_prefix, melt=melt_day, stage=st_stage)
            synced += await _resolve_open_todo(client, str(t["bizhub_todo_key"]), "Production Run", rname, note)

    # ---- B. Current board issues (company-scoped, direct generic math) ----
    open_pairs: set[tuple[str, str]] = set()
    for t in company_open_todos:
        key = str(t.get("bizhub_todo_key") or "")
        parts = (key.split(":", 2) + ["", ""])[:3]
        if parts[0] == "growth" and parts[2] == str(t.get("reference_name") or ""):
            open_pairs.add((parts[2], parts[1]))

    flagged: set[tuple[str, str]] = set()
    for st_name, cur_run in sorted(current_by_station.items()):
        w = station_map.get(st_name)
        if not w or w.get("disabled"):
            continue
        sys_name = str(cur_run.get("crystal_system") or "")
        sys_cfg = systems_cfg.get(sys_name)
        if not isinstance(sys_cfg, Mapping):
            continue
        b_cfg = {**board_thresholds, **(sys_cfg.get("board") or {})}
        if b_cfg.get("receiptHandoffOnly"):
            continue
        r_stages = stages_by_run.get(str(cur_run["name"]), [])
        c_batch = str(cur_run.get("crystal_batch") or "")
        r_recs = receipts_by_batch.get(c_batch, []) if c_batch else []
        inbound = _growth_inbound_date(cur_run, (d.get("posting_date") for d in r_recs), today)
        # Compute overdue restart based on board thresholds
        observed = [ev for ev in r_stages if not ev.get("voided") and ev.get("stage_date") and ev.get("source_kind") not in _LEGACY_SOURCES]
        observed.sort(key=lambda r: (_day(r.get("stage_date")) or date.min, int(r.get("idx") or 0)))
        latest_ev = observed[-1] if observed else None
        end_stages_set = set(sys_cfg.get("endStages") or _profile_section(profile, "stages").get("defaultEndStages") or [])
        overdue = False
        if latest_ev and latest_ev.get("stage") in end_stages_set and not b_cfg.get("receiptHandoffOnly"):
            term_day = _day(latest_ev.get("stage_date"))
            grace = int(b_cfg.get("restartGraceDays") or b_cfg.get("idleDays") or 7)
            if term_day and (today - term_day).days > grace:
                overdue = True

        issues = _eval_current_board_issues(
            cur_run, r_stages, sys_cfg, b_cfg, profile, today, overdue, inbound, [str(d["name"]) for d in r_recs]
        )
        for issue in issues:
            pair = (issue["run"], issue["code"])
            flagged.add(pair)
            synced += await _sync_doc_findings(
                client,
                pack,
                "growth",
                "Production Run",
                issue["run"],
                issue["event_date"],
                {issue["code"]: issue["description"]},
                today,
                dates={issue["code"]: issue["event_date"]},
                discovery=pair not in open_pairs,
                details=_run_secondary_details(cur_run, profile),
            )

    early_codes = {str(c) for c in (cfg.get("earlyTerminalCodes") or ()) if str(c)}
    for t in company_open_todos:
        key = str(t.get("bizhub_todo_key") or "")
        parts = (key.split(":", 2) + ["", ""])[:3]
        if parts[0] != "growth":
            continue
        code, subj = parts[1], parts[2]
        rname = str(t.get("reference_name") or "")
        if code not in _CURRENT_ISSUE_CODES or subj != rname or (rname, code) in flagged:
            continue
        run = run_map.get(rname)
        if not run:
            continue
        if code in early_codes and _run_still_terminated(run, stages_by_run.get(rname, []), pack, cfg, profile):
            continue
        synced += await _sync_doc_findings(
            client, pack, "growth", "Production Run", rname, _day(run.get("start_date")),
            {code: None}, today,
        )

    # ---- C. Forecast overdue + Primary/Secondary linkage on Runs ----
    # Pre-index SecondaryLinkage structures when secondarySystem is configured
    sec_receipts_by_station: dict[str, list[tuple[dict[str, Any], str, str, int]]] = defaultdict(list)
    sec_lifts_by_station: dict[str, list[tuple[dict[str, Any], dict[str, Any], date]]] = defaultdict(list)
    if sec_system:
        for batch, vlist in receipts_by_batch.items():
            label = _batch_label_text(batch, batch_ids, profile)
            m = _secondary_identity(label, cfg)
            if not m:
                continue
            for rdoc in vlist:
                sec_receipts_by_station[m[2]].append((rdoc, batch, label, int(m[1])))
        for plist in sec_receipts_by_station.values():
            plist.sort(key=lambda peer: (_doc_key(peer[0]), peer[1]))

        for run in all_runs:
            if run.get("crystal_system") != sec_system:
                continue
            lift = _formal_lift(stages_by_run.get(str(run["name"]), []), lift_stage)
            if not lift:
                continue
            lday = _day(lift.get("stage_date"))
            if not lday or lday > today:
                continue
            if sec_since and lday < sec_since:
                continue
            st = str(run.get("workstation") or "")
            if _station_system(st, lday) == sec_system:
                sec_lifts_by_station[st].append((run, lift, lday))

    def _sec_candidates(station: str, lifted: date) -> list[tuple[dict[str, Any], str, str, int]]:
        return [
            peer for peer in sec_receipts_by_station.get(station, ())
            if (ib := _day(peer[0].get("posting_date"))) is not None
            and lifted - sec_match_days <= ib <= lifted + sec_match_days
            and _station_system(station, ib) == sec_system
        ]

    def _sec_receipt_lifts(station: str, inbound: date, item: str | None = None) -> list[tuple[dict[str, Any], dict[str, Any], date]]:
        lifts = [
            entry for entry in sec_lifts_by_station.get(station, ())
            if inbound - sec_match_days <= entry[2] <= inbound + sec_match_days
        ]
        if item is None:
            return lifts
        return [entry for entry in lifts if entry[0].get("run_no") and _run_crystal_id(entry[0]) == item]

    def _sec_wrong_station_lift(station: str, inbound: date) -> dict[str, Any] | None:
        c_conf_start = _start_day(cfg, c_s_conf)
        if (
            (c_conf_start and inbound < c_conf_start)
            or not _due(today, inbound, int(cfg.get("secondaryInboundGraceDays") or 0))
            or _station_system(station, inbound) != sec_system
            or _sec_receipt_lifts(station, inbound)
        ):
            return None
        nearby: list[dict[str, Any]] = []
        for nb in _neighbor_stations(station):
            for r, _, lday in sec_lifts_by_station.get(nb, ()):
                if inbound - sec_near_days <= lday <= inbound:
                    rb = str(r.get("crystal_batch") or "")
                    linked = _growth_inbound_date(r, (d.get("posting_date") for d in receipts_by_batch.get(rb, ())), today)
                    if not linked and not _sec_candidates(nb, lday):
                        nearby.append(r)
        return nearby[0] if len(nearby) == 1 else None

    sec_lift_grace = int(
        cfg.get("secondaryLiftGraceDays")
        if "secondaryLiftGraceDays" in cfg
        else ((systems_cfg.get(sec_system) or {}).get("board") or {}).get("missingAfterDays", 0)
    ) if sec_system else 0

    # Evaluate run_assessment (forecast + linkage) on current runs, open-ToDo runs, recent runs
    eval_run_names: set[str] = {str(r["name"]) for r in current_by_station.values()}
    eval_run_names.update(str(t["reference_name"]) for t in company_open_todos if t.get("reference_name"))
    for r in all_runs:
        if str(r.get("modified") or "") >= recent_since:
            eval_run_names.add(str(r["name"]))
        elif r.get("bizhub_forecast_attention_date") and (_day(r.get("bizhub_forecast_attention_date")) or date.max) <= today:
            eval_run_names.add(str(r["name"]))

    for rname in sorted(eval_run_names):
        run = run_map.get(rname)
        if not run:
            continue
        st = str(run.get("workstation") or "")
        is_current = bool(current_by_station.get(st) and str(current_by_station[st]["name"]) == rname)
        r_stages = stages_by_run.get(rname, [])
        c_batch = str(run.get("crystal_batch") or "")
        r_recs = receipts_by_batch.get(c_batch, []) if c_batch else []
        lift = _formal_lift(r_stages, lift_stage)
        lift_day = _day(lift.get("stage_date")) if lift else None
        inbound = _growth_inbound_date(run, (d.get("posting_date") for d in r_recs), today)
        fc_ev_day = _forecast_event_day(run)

        # Invalid station date (secondary)
        inv_st_date: date | None = None
        if sec_system and run.get("crystal_system") == sec_system and _start_day(cfg, c_s_inv_st):
            ev_dates = [
                _day(ev.get("stage_date")) for ev in r_stages
                if not ev.get("voided") and ev.get("source_kind") not in _LEGACY_SOURCES
            ]
            if not ev_dates:
                ev_dates.append(_day(run.get("start_date")))
            ev_dates.append(inbound)
            s_st = _start_day(cfg, c_s_inv_st)
            inv_st_date = next(
                (v for v in sorted({v for v in ev_dates if v and s_st <= v <= today}) if _station_system(st, v) != sec_system),
                None,
            )

        dates_map: dict[str, date | None] = {
            c_inv: inbound,
            c_stale: lift_day,
            c_unk: lift_day,
            c_amb: lift_day,
            c_s_bm: inbound,
            c_s_no_lift: inbound,
            c_s_conf: inbound,
            c_s_inv_st: inv_st_date,
            c_fc: fc_ev_day,
        }
        assessed: dict[str, str | None] = dict.fromkeys(
            (c_inv, c_stale, c_unk, c_amb, c_s_bm, c_s_no_lift, c_s_conf, c_s_inv_st, c_fc)
        )

        if int(run.get("docstatus") or 0) != 2 and run.get("status") not in (cfg["planStatus"], cfg["discardedStatus"]):
            def _elig(code: str) -> bool:
                v = dates_map.get(code)
                sd = _start_day(cfg, code)
                return bool(v and sd and sd <= v <= today)

            sys_name = str(run.get("crystal_system") or "")
            if prim_system and sys_name == prim_system:
                if _elig(c_inv) and not r_recs and not lift_day and _due(today, inbound, int(cfg.get("primaryInboundGraceDays") or 0)):
                    assessed[c_inv] = _msg("primary_inventory_without_completion", profile, inbound=inbound)
                if _elig(c_unk) and not c_batch and _due(today, lift_day, int(cfg.get("primaryVerifiedDays") or 0)):
                    assessed[c_unk] = _msg("primary_completion_unknown", profile, lift_day=lift_day)
                if _elig(c_stale) and inbound and lift_day and (lift_day - inbound).days > int(cfg.get("primaryStaleExactDays") or 0):
                    assessed[c_stale] = _msg("primary_completion_stale_exact", profile, inbound=inbound, lift_day=lift_day)
                if _elig(c_amb) and not inbound and lift_day:
                    earliest = lift_day - timedelta(days=int(cfg.get("primaryEarlyDays") or 0))
                    latest_d = min(lift_day + timedelta(days=int(cfg.get("primaryMatchDays") or 0)), today)
                    nearby_names: set[str] = set()
                    for peer in runs_by_station.get(st, ()):
                        if peer["name"] == rname or peer.get("crystal_system") != sys_name or not peer.get("crystal_batch"):
                            continue
                        pe = _day(peer.get("end_date"))
                        if pe and earliest <= pe <= latest_d:
                            if not _formal_lift(stages_by_run.get(str(peer["name"]), []), lift_stage):
                                for entry in receipts_by_batch.get(str(peer["crystal_batch"]), ()):
                                    ed = _day(entry.get("posting_date"))
                                    if ed and earliest <= ed <= latest_d:
                                        nearby_names.add(str(entry["name"]))
                    if nearby_names:
                        assessed[c_amb] = _msg("primary_completion_ambiguous", profile, nearby="、".join(sorted(nearby_names)))

            if sec_system and sys_name == sec_system:
                if _elig(c_s_inv_st):
                    assessed[c_s_inv_st] = _msg("invalid_secondary_station", profile, event_date=inv_st_date, station=st)
                if inbound and not r_recs:
                    if (
                        _elig(c_s_no_lift)
                        and _due(today, inbound, int(cfg.get("secondaryInboundGraceDays") or 0))
                        and (not lift_day or abs((inbound - lift_day).days) > sec_match_days.days)
                    ):
                        assessed[c_s_no_lift] = _msg("secondary_inbound_without_recent", profile, inbound=inbound)
                    if c_batch:
                        lbl = _batch_label_text(c_batch, batch_ids, profile)
                        sm = re.search(r"-(\d+)(?:@.*)?$", lbl)
                        if sm and sm[1] != st and _elig(c_s_conf):
                            assessed[c_s_conf] = _msg("secondary_station_conflict", profile, label=lbl, station=st)

            # Forecast check (current run only; non-current/lifted/received/cancelled closes old forecast ToDo!)
            if is_current:
                status = str(run.get("status") or "")
                following_sec = bool(sec_system and sys_name == sec_system and status == cfg["liftedStatus"])
                fc_eligible = following_sec or (
                    status in (cfg.get("forecastStatuses") or ()) and not inbound and not lift
                )
                deadline = _forecast_due_date(run, cfg)
                fc_start = _start_day(cfg, c_fc)
                if fc_eligible and deadline and deadline <= today and fc_ev_day and fc_start and fc_ev_day >= fc_start:
                    assessed[c_fc] = _msg("forecast_overdue", profile, expected=run.get("expected_lift_date"), deadline=deadline)

        deadline_fc = _forecast_due_date(run, cfg) if assessed.get(c_fc) else None
        is_sec = bool(sec_system and run.get("crystal_system") == sec_system)
        synced += await _sync_doc_findings(
            client,
            pack,
            "growth",
            "Production Run",
            rname,
            _day(run.get("start_date")),
            assessed,
            today,
            dates=dates_map,
            due_dates={c_fc: deadline_fc},
            details=_run_secondary_details(run, profile) if is_sec else None,
        )

        # Secondary lift check (composite key: growth:<c_s_amb|c_s_miss>:<run.name>:<lift.name>)
        if is_sec and lift and lift_day:
            subj = f"{rname}:{lift['name']}"
            lift_assessed: dict[str, str | None] = {c_s_amb: None, c_s_miss: None}
            if (
                not inbound
                and lift_day <= today
                and _station_system(st, lift_day) == sec_system
                and int(run.get("docstatus") or 0) != 2
                and run.get("status") not in (cfg["planStatus"], cfg["discardedStatus"])
            ):
                cands = _sec_candidates(st, lift_day)
                if run.get("run_no"):
                    cands = [peer for peer in cands if peer[2].partition("@")[0] == _run_crystal_id(run)]
                if cands:
                    s_amb_start = _start_day(cfg, c_s_amb)
                    if s_amb_start and lift_day >= s_amb_start and (
                        len(cands) > 1
                        or any(
                            len(_sec_receipt_lifts(st, _day(entry.get("posting_date")) or lift_day, lbl.partition("@")[0])) > 1
                            for entry, _, lbl, _ in cands
                        )
                    ):
                        choices = "、".join(f"{lbl}（{entry.get('posting_date')}，{entry['name']}）" for entry, _, lbl, _ in cands)
                        lift_assessed[c_s_amb] = _msg("secondary_ambiguous", profile, lifted=lift_day, choices=choices)
                else:
                    s_miss_start = _start_day(cfg, c_s_miss)
                    if s_miss_start and lift_day >= s_miss_start and _due(today, lift_day, sec_lift_grace):
                        explained = False
                        for nb in _neighbor_stations(st):
                            for rdoc, _, _, _ in sec_receipts_by_station.get(nb, ()):
                                posted = _day(rdoc.get("posting_date"))
                                if posted and lift_day <= posted <= lift_day + sec_near_days:
                                    other = _sec_wrong_station_lift(nb, posted)
                                    if other and str(other["name"]) == rname:
                                        explained = True
                                        break
                            if explained:
                                break
                        if not explained:
                            lift_assessed[c_s_miss] = _msg("secondary_missing", profile, lifted=lift_day, days=sec_match_days.days)
            synced += await _sync_doc_findings(
                client,
                pack,
                "growth",
                "Production Run",
                rname,
                lift_day,
                lift_assessed,
                today,
                subject=subj,
                dates={c_s_amb: lift_day, c_s_miss: lift_day},
                due_dates={c_s_miss: lift_day + timedelta(days=sec_lift_grace)},
                details=_run_secondary_details(run, profile),
            )

    # ---- D. Growth receipt linkage (check_receipt_link / check_secondary_receipt) ----
    open_rec_todos = await bounded_list(
        client,
        "ToDo",
        fields=["reference_name", "bizhub_todo_key"],
        filters=[
            ["status", "=", "Open"],
            ["reference_type", "=", "Stock Entry"],
            ["bizhub_todo_key", "like", "growth:%"],
        ],
        page_size=200,
        max_pages=10,
    )
    open_rec_names = {str(t["reference_name"]) for t in open_rec_todos if str(t.get("reference_name") or "") in receipt_map}
    window = _due_window(pack, today)
    rec_targets: set[str] = set(open_rec_names)
    for rdoc in growth_receipts:
        if str(rdoc.get("modified") or "") >= recent_since:
            rec_targets.add(str(rdoc["name"]))
        elif window and _day(rdoc.get("posting_date")):
            pd = _day(rdoc["posting_date"])
            if window[0] - timedelta(days=max(int(cfg.get("primaryInboundGraceDays") or 0), int(cfg.get("secondaryInboundGraceDays") or 0))) <= pd <= today:
                rec_targets.add(str(rdoc["name"]))

    prim_prefix = str(cfg.get("primaryPrefix") or "")
    sec_prefix = str(cfg.get("secondaryPrefix") or "")
    for rec_name in sorted(rec_targets):
        rdoc = receipt_map.get(rec_name)
        if not rdoc or not _is_growth_receipt(rdoc):
            continue
        inbound = _day(rdoc.get("posting_date"))
        if not inbound or inbound > today:
            continue
        for batch in sorted(receipt_batches_map.get(rec_name, ())):
            label = _batch_label_text(batch, batch_ids, profile)
            subj = f"{rec_name}:{batch}"
            if sec_prefix and label.startswith(sec_prefix):
                m = _secondary_identity(label, cfg)
                if not m:
                    continue
                st = m[2]
                assessed_r: dict[str, str | None] = dict.fromkeys((c_s_inv_st, c_s_bm, c_s_conf, c_s_no_lift))
                starts_r = [d for d in (_start_day(cfg, c) for c in assessed_r) if d is not None]
                if starts_r and inbound >= min(starts_r):
                    if _station_system(st, inbound) != sec_system:
                        s_iv = _start_day(cfg, c_s_inv_st)
                        if s_iv and inbound >= s_iv:
                            assessed_r[c_s_inv_st] = _msg("receipt_invalid_station", profile, label=label, inbound=inbound, system=sec_system)
                    else:
                        prior = next(
                            (
                                peer for peer in reversed(sec_receipts_by_station.get(st, ()))
                                if _doc_key(peer[0]) < _doc_key(rdoc)
                                and _station_system(st, _day(peer[0].get("posting_date")) or inbound) == sec_system
                            ),
                            None,
                        )
                        s_bm = _start_day(cfg, c_s_bm)
                        if prior and s_bm and inbound >= s_bm and int(m[1]) != prior[3] + 1:
                            expected = f"{sec_prefix}{prior[3] + 1}-{st}"
                            assessed_r[c_s_bm] = _msg("receipt_batch_mismatch", profile, prior=prior[2], label=label, expected=expected)
                        if _due(today, inbound, int(cfg.get("secondaryInboundGraceDays") or 0)):
                            matched_lift = False
                            for lrun, _, _ in _sec_receipt_lifts(st, inbound, label.partition("@")[0]):
                                linked_b = str(lrun.get("crystal_batch") or "")
                                if not linked_b or linked_b == batch or any(e["name"] == rec_name for e in receipts_by_batch.get(linked_b, ())):
                                    matched_lift = True
                                    break
                            if not matched_lift:
                                if nb_run := _sec_wrong_station_lift(st, inbound):
                                    assessed_r[c_s_conf] = _msg("receipt_station_conflict", profile, label=label, station=st, neighbor=nb_run.get("workstation"))
                                elif (_start_day(cfg, c_s_no_lift) and inbound >= _start_day(cfg, c_s_no_lift)):
                                    assessed_r[c_s_no_lift] = _msg("receipt_inbound_without_recent", profile, label=label, inbound=inbound)
                synced += await _sync_doc_findings(
                    client, pack, "growth", "Stock Entry", rec_name, inbound, assessed_r, today,
                    subject=subj, details=_secondary_details(st, label, profile),
                )
            elif prim_prefix and label.startswith(prim_prefix):
                p_assessed: dict[str, str | None] = {c_inv: None}
                p_start = _start_day(cfg, c_inv)
                if p_start and inbound >= p_start and _due(today, inbound, int(cfg.get("primaryInboundGraceDays") or 0)):
                    matching_runs = [
                        r for r in all_runs
                        if r.get("crystal_system") == prim_system
                        and r.get("crystal_batch")
                        and (_batch_label_text(str(r["crystal_batch"]), batch_ids, profile) == label or str(r["crystal_batch"]) == batch)
                    ]
                    missing_stage_runs = [str(r["name"]) for r in matching_runs if str(r["name"]) not in stages_by_run]
                    if missing_stage_runs:
                        extra_stages = await fetch_in_chunks(
                            client,
                            "Production Run Stage",
                            "parent",
                            missing_stage_runs,
                            parent="Production Run",
                            fields=["name", "parent", "idx", "stage", "stage_date", "voided", "source_kind", "remarks"],
                            order_by="idx asc, name asc",
                        )
                        for rn in missing_stage_runs:
                            stages_by_run.setdefault(rn, [])
                        for srow in extra_stages:
                            if srow.get("parent"):
                                stages_by_run[str(srow["parent"])].append(srow)
                    if not any(_formal_lift(stages_by_run.get(str(r["name"]), []), lift_stage) for r in matching_runs):
                        p_assessed[c_inv] = _msg("receipt_without_completion", profile, label=label, inbound=inbound)
                synced += await _sync_doc_findings(
                    client, pack, "growth", "Stock Entry", rec_name, inbound, p_assessed, today,
                    subject=subj,
                )

    # ---- E. Cycle lag (scope: inventory, key: inventory:cycle_lag:<run>) ----
    cl_start = _start_day(inv_cfg, "cycle_lag")
    if inv_cfg and cl_start and inv_cfg.get("gapPrefix") and inv_cfg.get("cycleLagBatches"):
        cl_prefix = str(inv_cfg["gapPrefix"])
        cl_gap = int(inv_cfg["cycleLagBatches"])
        active_st_val = str(inv_cfg.get("activeStatus") or cfg["activeStatus"])

        def _run_num(val: Any) -> int | None:
            m = re.fullmatch(r"([A-Z]+)(\d+)(?:-\d+)?", str(val or ""))
            return int(m[2]) if m and m[1] == cl_prefix else None

        # Close cycle_lag on non-current or cancelled runs of THIS company
        current_names = {str(r["name"]) for r in current_by_station.values()}
        for t in company_open_todos:
            key = str(t.get("bizhub_todo_key") or "")
            if not key.startswith("inventory:cycle_lag:"):
                continue
            rname = str(t.get("reference_name") or "")
            if rname not in current_names:
                run = run_map.get(rname)
                if run:
                    synced += await _sync_doc_findings(
                        client, pack, "inventory", "Production Run", rname, _day(run.get("start_date")),
                        {"cycle_lag": None}, today,
                    )

        for st, cur_run in sorted(current_by_station.items()):
            rname = str(cur_run["name"])
            r_start = _day(cur_run.get("start_date"))
            reason_cl: str | None = None
            if cur_run.get("status") == active_st_val and r_start and r_start >= cl_start:
                present = _run_num(cur_run.get("run_no"))
                highest: int | None = None
                for cand in runs_by_station.get(st, ()):
                    if cand.get("crystal_system") != cur_run.get("crystal_system"):
                        continue
                    cb = str(cand.get("crystal_batch") or "")
                    if _growth_inbound_date(cand, (d.get("posting_date") for d in receipts_by_batch.get(cb, ())), today):
                        n = _run_num(cand.get("run_no"))
                        if n is not None and (highest is None or n > highest):
                            highest = n
                if present is not None and highest is not None and highest - present >= cl_gap:
                    reason_cl = _msg("cycle_lag", profile, run_no=cur_run.get("run_no"), prefix=cl_prefix, highest=highest)
            synced += await _sync_doc_findings(
                client, pack, "inventory", "Production Run", rname, r_start,
                {"cycle_lag": reason_cl}, today,
            )

    return synced


# ---------------------------------------------------------------------------
# Entrypoint wired into supervisor_health_loop
# ---------------------------------------------------------------------------


# 四类巡检各自的中文名（系统异常里给人看）。
PATROL_LABELS = {
    "subcontracting": "委外",
    "stock_sales_stocktake": "库存、销售和盘点",
    "processing": "加工",
    "production": "生产",
}
# 巡检状态（每类最后一次跑成的时刻、连续几轮没跑成、最后的错）放进程共用缓存：它是运行状态不是业务事实，
# 重启、发版都还在；文件丢了就退回固定看最近 3 天（和以前一样）。
# 为什么要记（#4269，12-12 审查）：3C 把这四类提醒从账本扩展包搬到这里以后，某一类报错只写日志没人知道，
# 而且每轮只看最近 3 天改过的单，后端停机或某类连续出错超过 3 天，期间的单就再也不会被查到。
_PATROL_STATE_KEY = "external_soft_attention_patrol_state"
# 补查最多往回看这么多天：再久的窗口单据量可能超过分页上限，读不下来。
_MAX_CATCHUP_DAYS = 30
# 上次跑成的时刻再往前多看一天，盖住那一轮跑的过程中和时钟误差里改的单；同步本身重复跑结果不变。
_CATCHUP_OVERLAP = timedelta(days=1)


def read_external_soft_attention_patrol_state() -> dict[str, dict[str, Any]]:
    """各类巡检的运行状态：``{类: {label, last_success_at, consecutive_failures, first_failed_at, last_error}}``。"""
    from backend.kernel.runtime.public import read_shared_cache

    stored = read_shared_cache(_PATROL_STATE_KEY)
    payload = stored[0] if stored else None
    state: dict[str, dict[str, Any]] = {}
    for name, label in PATROL_LABELS.items():
        row = payload.get(name) if isinstance(payload, Mapping) else None
        row = row if isinstance(row, Mapping) else {}
        state[name] = {
            "label": label,
            "last_success_at": row.get("last_success_at") or None,
            "consecutive_failures": max(0, int(row.get("consecutive_failures") or 0)),
            "first_failed_at": row.get("first_failed_at") or None,
            "last_error": row.get("last_error") or None,
        }
    return state


def _write_patrol_state(state: Mapping[str, Mapping[str, Any]]) -> None:
    from backend.kernel.runtime.public import write_shared_cache

    try:
        write_shared_cache(_PATROL_STATE_KEY, {
            name: {key: value for key, value in row.items() if key != "label"} for name, row in state.items()
        })
    except OSError as exc:  # 状态写不进去不拦巡检本身，下一轮照固定窗口跑
        logger.warning("External soft attention patrol state not saved: %s", exc)


def _record_patrol_round(
    state: dict[str, dict[str, Any]], started_at: datetime, failed: Mapping[str, str],
) -> None:
    """一轮跑完记状态：跑成的那类把“最后跑成”推进到这一轮开始的时刻，没跑成的只累加轮数、不动“最后跑成”。"""
    stamp = started_at.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds")
    for name, row in state.items():
        error = failed.get(name)
        if error is None:
            row.update(last_success_at=stamp, consecutive_failures=0, first_failed_at=None, last_error=None)
        else:
            if not row["consecutive_failures"]:
                row["first_failed_at"] = stamp
            row.update(consecutive_failures=row["consecutive_failures"] + 1, last_error=str(error)[:500])
    _write_patrol_state(state)


def _patrol_since(row: Mapping[str, Any], now_local: datetime, lookback_days: int) -> tuple[datetime, datetime]:
    """这一类这一轮从哪看起，返回（平时的起点，这一轮的起点）。
    平时固定看最近 ``lookback_days`` 天；上次跑成离现在更久，就从上次跑成那刻（再多看一天）起补查，最多 30 天。"""
    usual = now_local - timedelta(days=max(1, int(lookback_days)))
    try:
        last = datetime.fromisoformat(str(row.get("last_success_at") or ""))
    except ValueError:
        return usual, usual
    if last.tzinfo is None:
        last = last.replace(tzinfo=ZoneInfo("UTC"))
    since = min(usual, last.astimezone(now_local.tzinfo) - _CATCHUP_OVERLAP)
    return usual, max(since, now_local - timedelta(days=_MAX_CATCHUP_DAYS))


async def sync_external_soft_attention_todos(
    db: Any = None,
    *,
    client: Any = None,
    lookback_days: int = _RECENT_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """Run one bounded pass of external soft-attention patrols across all enabled companies."""
    if client is None:
        return {"status": "skipped", "reason": "erpnext_client_required"}

    started_at = datetime.now(ZoneInfo("UTC"))
    state = read_external_soft_attention_patrol_state()
    try:
        result = await _run_external_soft_attention_patrols(client, state, lookback_days)
    except Exception as exc:
        # 还没轮到各类就出错（读不到开机配置、公司、待办）：四类这一轮都算没跑成，照旧往上抛给健康巡检记日志。
        _record_patrol_round(state, started_at, dict.fromkeys(state, f"{type(exc).__name__}: {exc}"))
        raise
    if result.get("status") != "skipped":
        _record_patrol_round(state, started_at, result["failed"])
    return result


async def _run_external_soft_attention_patrols(
    client: Any, state: Mapping[str, Mapping[str, Any]], lookback_days: int,
) -> dict[str, Any]:
    if hasattr(client, "read_method_get"):
        boot = await client.read_method_get("bizhub_erp.api.desktop_boot")
    else:
        boot = await client.read_method("bizhub_erp.api.desktop_boot")
    if not isinstance(boot, Mapping):
        raise RuntimeError("读不到账本开机配置（desktop_boot）")
    pack = boot.get("bizhub_profile_pack") or {}
    profile = boot.get("bizhub_production_profile") or {}
    if not isinstance(pack, Mapping) or not pack.get("nativeAttention"):
        return {"status": "skipped", "reason": "no_native_attention_config"}

    tz_name = str(boot.get("time_zone") or "Asia/Shanghai")
    try:
        now_local = datetime.now(ZoneInfo(tz_name))
    except Exception:
        now_local = datetime.now().astimezone()
    today = now_local.date()

    companies = await bounded_list(client, "Company", fields=["name"], page_size=50, max_pages=2)
    company_names = [str(c["name"]) for c in companies if c.get("name")]
    if not company_names:
        return {"status": "skipped", "reason": "no_companies"}

    # Preload currently Open numbered ToDo keys once so empty-items sync_todos calls skip unnecessary writes/locks.
    open_rows = await bounded_list(
        client,
        "ToDo",
        fields=["bizhub_todo_key"],
        filters=[["status", "=", "Open"], ["bizhub_todo_key", "is", "set"]],
        page_size=500,
        max_pages=20,
    )
    open_keys_set = {str(r["bizhub_todo_key"]) for r in open_rows if r.get("bizhub_todo_key")}
    token = _OPEN_TODO_KEYS_CTX.set(open_keys_set)

    patrols = {
        "subcontracting": lambda company, since: _patrol_subcontracting(client, pack, company, today, since),
        "stock_sales_stocktake": lambda company, since: _patrol_stock_sales_stocktake(
            client, pack, profile, company, today, since),
        "processing": lambda company, since: _patrol_processing(client, pack, profile, company, today, since),
        "production": lambda company, since: _patrol_production(client, pack, profile, company, today, since),
    }
    counts: dict[str, int] = dict.fromkeys(patrols, 0)
    errors: list[str] = []
    failed: dict[str, str] = {}

    def _text(moment: datetime) -> str:
        return moment.strftime("%Y-%m-%d %H:%M:%S")

    try:
        for company in company_names:
            for name, run in patrols.items():
                usual, since = _patrol_since(state.get(name) or {}, now_local, lookback_days)
                try:
                    counts[name] += await run(company, _text(since))
                    continue
                except Exception as exc:
                    logger.warning("External soft attention patrol %s failed for %s: %s", name, company, exc)
                    errors.append(f"{company}:{name}:{type(exc).__name__}")
                    failed[name] = f"{type(exc).__name__}: {exc}"
                if since >= usual:
                    continue
                # 补查那段读不下来（多半是那段时间单据太多超了分页上限）：这一轮先照平时的窗口把近几天的查了，
                # 不让新单跟着漏；“最后跑成”不推进，这一类仍算没跑成，系统异常里看得到。
                failed[name] = f"往回补查到 {_text(since)} 没跑通（{failed[name]}），这一轮只查了最近 {lookback_days} 天"
                try:
                    counts[name] += await run(company, _text(usual))
                except Exception as exc:
                    logger.warning("External soft attention patrol %s failed for %s: %s", name, company, exc)
                    failed[name] = f"{type(exc).__name__}: {exc}"
    finally:
        _OPEN_TODO_KEYS_CTX.reset(token)

    return {
        "status": "ok" if not errors else "partial",
        "today": today.isoformat(),
        "companies": company_names,
        "synced": counts,
        "errors": errors,
        "failed": failed,
    }
