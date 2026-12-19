"""Dashboard views of numbered ToDos and read-only anomaly history."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.schemas.dashboard import ControlRoomResidentObservation

from .attention_rule_catalog import (
    SEVERITY_RANK,
    module_hosted_by,
    module_hosts,
    module_label,
    module_route,
)

NOTIFICATION_CLASS_RANK = {
    "dashboard_only": 0,
    "review_required": 1,
    "urgent_attention": 2,
    "system_critical": 3,
}
ANOMALY_SAMPLE_LIMIT = 3


def _severity(value: Any, *, default: str = "warning") -> str:
    text = str(value or "").strip().lower()
    return text if text in SEVERITY_RANK else default


def _highest_severity(items: list[dict[str, Any]], *, default: str = "warning") -> str:
    if not items:
        return "ok"
    return max((_severity(item.get("severity"), default=default) for item in items), key=lambda item: SEVERITY_RANK[item])


def _to_int(value: Any) -> int:
    try:
        return int(float(value or 0))
    except (TypeError, ValueError):
        return 0


def anomaly_sample_reason_signature(row: Mapping[str, Any]) -> str:
    value = " ".join(str(row.get("subject") or "异常项").split())
    subject = value if len(value) <= 28 else f"{value[:27]}…"
    return f"{subject}：" if subject else ""


async def build_dashboard_anomaly_summary(*, db: AsyncSession, attention_rules: frozenset[str] = frozenset()) -> dict[str, Any]:
    """Current business anomalies for the real-time dashboard."""

    from .native_todo_reader import NativeAttentionUnavailable, read_native_attention
    from .read_scope import allowed_read_modules

    allowed = allowed_read_modules()
    try:
        todos = await read_native_attention()
    except NativeAttentionUnavailable:
        return {"ledger_status": "unavailable", "total": None, "modules": []}
    by_module: dict[str, list[dict[str, Any]]] = {}
    display_type_counts: dict[str, dict[str, Counter[str]]] = {}
    for todo in todos:
        kind = todo["kind"]
        module = todo["module"]
        if kind not in {"anomaly", "attention"} or (allowed is not None and module not in allowed):
            continue
        # 文案和卡片异常数用完整待办的分类计数，专项关注另进入下方模块待办汇总。
        counts = display_type_counts.setdefault(module, {
            "anomaly_type_counts": Counter(), "attention_type_counts": Counter(),
        })
        counts[f"{kind}_type_counts"][todo["code"]] += 1
        if kind == "attention" and todo["rule_id"] not in attention_rules:
            continue
        row = todo["rows"][0]
        by_module.setdefault(module, []).append({
            "occurrence_key": todo["key"], "subject_label": todo["label"], "subject": todo["label"],
            "reason": todo["reason"], "anomaly_type": todo["code"], "kind": todo["kind"],
            "notification_class": "urgent_attention" if todo["push"] else "dashboard_only",
            "severity": ("info" if kind == "attention" else
                         "critical" if any(copy["priority"] == "High" for copy in todo["rows"]) else "warning"),
            "doctype": row.get("reference_type") or "ToDo",
            "name": row.get("reference_name") or row["name"],
        })
    modules = [{
        "key": module,
        "title": module_label(module) + "与".join(
            label for kind, label in (("anomaly", "异常"), ("attention", "关注"))
            if any(row["kind"] == kind for row in items)
        ),
        # 按模块跳到该模块的页面（与工作队列同一做法），没登记页面的才去 ERPNext 全部待办。
        "route": module_route(module) or "/desk/todo",
        "total": len(items), "highest_severity": _highest_severity(items),
        "type_counts": dict(Counter(row["anomaly_type"] for row in items)),
        "subject_refs": [row["subject_label"] for row in items],
        "sample_items": items[:ANOMALY_SAMPLE_LIMIT],
    } for module, items in by_module.items()]
    return {
        "ledger_status": "ok", "total": sum(row["total"] for row in modules),
        "highest_severity": _highest_severity([item for rows in by_module.values() for item in rows], default="ok"),
        "modules": modules, "active_modules": modules, "display_type_counts": display_type_counts,
    }


_FOLD_SUM_KEYS = (
    "total",
    "formal_subject_count",
    "current_anomaly_count",
    "retained_anomaly_count",
    "lifecycle_total",
)
_FOLD_COUNTER_KEYS = ("severity_counts", "type_counts", "anomaly_type_counts", "attention_type_counts")
_FOLD_LIST_KEYS = (
    "subject_refs",
    "retained_subject_refs",
    "lifecycle_subject_refs",
    "sample_items",
    "lifecycle_sample_items",
)


def _merge_anomaly_rows(base: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = dict(base)
    for key in _FOLD_SUM_KEYS:
        merged[key] = _to_int(base.get(key)) + _to_int(extra.get(key))
    for key in _FOLD_COUNTER_KEYS:
        counter: dict[str, int] = {}
        for source in (base.get(key), extra.get(key)):
            if isinstance(source, Mapping):
                for name, count in source.items():
                    counter[str(name)] = counter.get(str(name), 0) + _to_int(count)
        merged[key] = counter
    for key in _FOLD_LIST_KEYS:
        rows: list[Any] = []
        for source in (base.get(key), extra.get(key)):
            if isinstance(source, list):
                rows.extend(item for item in source if item not in rows)
        merged[key] = rows
    severities = [
        str(value or "ok")
        for value in (base.get("highest_severity"), extra.get("highest_severity"))
    ]
    merged["highest_severity"] = max(severities, key=lambda item: SEVERITY_RANK.get(item, 0))
    classes = [
        str(value or "dashboard_only")
        for value in (base.get("notification_class"), extra.get("notification_class"))
    ]
    merged["notification_class"] = max(classes, key=lambda item: NOTIFICATION_CLASS_RANK.get(item, 0))
    watched: dict[str, str] = {}
    for source in (base.get("watched_reason_by_ref"), extra.get("watched_reason_by_ref")):
        if isinstance(source, Mapping):
            watched.update({str(key): str(value) for key, value in source.items()})
    if watched:
        merged["watched_reason_by_ref"] = watched
    return merged


def fold_anomaly_modules(anomaly_by_key: Mapping[str, Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """Return the module map with hosted modules merged into their host card.

    Todos and lifecycle candidates keep reading the unfolded map, so the
    folded module still has its own todo row and observation candidates.
    """

    folded: dict[str, Mapping[str, Any]] = dict(anomaly_by_key)
    for folded_key in [key for key in module_hosts() if key in anomaly_by_key]:
        extra = anomaly_by_key[folded_key]
        if not isinstance(extra, Mapping):
            continue
        for host_key in module_hosts()[folded_key]:
            base = folded.get(host_key)
            folded[host_key] = _merge_anomaly_rows(
                base if isinstance(base, Mapping) else {"key": host_key},
                extra,
            )
    return folded


# --- 模块异常历史（唯一读点）：观察表里已结束的关注 + 发生记录台账里已关闭的异常 ---


class ModuleAnomalyHistoryItem(ControlRoomResidentObservation):
    anomaly_reason: str
    resolution_reason: str
    first_seen_at: str | None
    resolved_at: str | None


async def get_module_anomaly_history(db, *, module: str | None, offset: int = 0, limit: int = 26):
    """模块已结束的异常和关注：只读 ERPNext 已关闭、已取消的编号待办（旧 SQLite 观察历史表已封存，不再读）。"""
    _ = db
    rows = sorted(await read_native_anomaly_history(module), key=lambda row: str(row.get("resolved_at") or ""), reverse=True)
    return rows[offset:offset + limit]

async def read_native_anomaly_history(module: str | None) -> list[dict[str, Any]]:

    from .native_todo_reader import NativeAttentionUnavailable, read_native_attention
    from .read_scope import allowed_read_modules

    allowed = allowed_read_modules()
    owners = {module, *module_hosted_by(module)} if module else None
    try:
        todos = await read_native_attention(status=("Closed", "Cancelled"))
    except NativeAttentionUnavailable:
        return []
    rows = []
    for item in todos:
        owner = item["module"]
        if item["kind"] not in {"anomaly", "attention"} or (allowed is not None and owner not in allowed) or (
            owners is not None and owner not in owners
        ):
            continue
        row = item["rows"][0]
        cancelled = all(copy["status"] == "Cancelled" for copy in item["rows"])
        rows.append({
            "observation_key": item["key"], "occurrence_key": item["key"], "rule_id": item["rule_id"],
            "module": owner, "source_module": owner, "source_module_label": module_label(owner),
            "category": item["kind"], "severity": "critical" if row["priority"] == "High" else "warning",
            "status": "resolved", "lifecycle_status": "resolved",
            "lifecycle_label": "待办已取消" if cancelled else "待办已关闭",
            "title": item["label"], "body": item["reason"], "anomaly_reason": item["reason"],
            "resolution_reason": next((line for line in item["reason"].splitlines()
                                       if line.startswith(("关闭依据：", "关闭原因："))), ""),
            "route": module_route(owner) or "/desk/todo", "first_seen_at": item["opened_at"],
            "incident_started_at": item["opened_at"], "resolved_at": item["modified"],
            "close_evidence_type": "erpnext_todo_cancelled" if cancelled else "erpnext_todo_closed",
            "related_record_links": [],
            "watch_note_zh": item["watch_reason"], "source_trace": None,
            "evidence": {"doctype": row.get("reference_type"), "name": row.get("reference_name"), "todo": row["name"]},
            "recent_manual_edits": [],
        })
    return rows
