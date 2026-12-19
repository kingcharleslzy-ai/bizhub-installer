from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any

from backend.kernel.runtime.public import find_crystal_ids, is_crystal_id
from backend.config import settings
from backend.timeutils import utc_now


USER_PRIORITY_EVIDENCE_SCHEMA = "resident_ai.user_priority.v1"


def resident_attention_execution_contract(module: str) -> dict[str, Any]:
    """Expose the existing ordinary-watch lifecycle without choosing for an answer."""
    conditions = {
        "growth": [
            {"value": "next_formal_melting", "description": "保留到同一物理炉下一批正式化料；不表示本轮仍在生长。"},
            {"value": "formal_growth_terminal", "description": "保留到本轮同炉次正式停炉或提炉记录；不补写工序。"},
        ],
        "processing": [
            {"value": "formal_processing_completion", "description": "保留到正式加工完成凭据；不补写加工事实。"},
        ],
    }.get(str(module or "").strip(), [])
    return {
        "ordinary_watch": {"close_condition_required": bool(conditions), "close_conditions": conditions},
        "exempt_operations": ["canonical_operation", "human_fact_confirmation", "business_action"],
        "default_close_condition": None,
    }


# 改变关注/异常可见分类（页面工作队列内容）的反馈类型：簿记类（useful/
# standing_policy/make_rule）不改分类，不推进冷页面快照（#1021）。





LIFECYCLE_STATUS_LABELS = {
    "open": "关注中",
    "pending_recheck": "用户已处理，待正式复查",
    "priority_by_user": "重点盯",
    "snoozed": "稍后提醒",
    "resolved_auto": "已复查",
    "resolved_manual": "已处理",
    "dismissed": "已忽略",
    "reopened": "重新打开",
    "expired": "已过期",
}

_MODULE_ANOMALY_ROUTES = {
    "growth": "/growth/anomalies",
    "processing": "/processing/anomalies",
    "inventory": "/inventory/anomalies",
    "sales": "/sales/anomalies",
    "logistics": "/logistics/anomalies",
}


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        payload = json.loads(str(value))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _clean(value: Any, *, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    clipped = text[:limit]
    stop = max(clipped.rfind("。"), clipped.rfind("；"), clipped.rfind("，"))
    return (clipped[: stop + 1] if stop >= 60 else clipped).strip()


def _observation_subject_refs(
    *,
    title: Any = "",
    fact_text: Any = "",
    detail_text: Any = "",
    suggested_action: Any = "",
    evidence: dict[str, Any] | None = None,
) -> list[str]:
    """Extract display-only business subject refs from a derived observation.

    These refs make a persisted user-retained item identifiable across module
    read surfaces.  They do not create or correct a formal business fact.
    """

    payload = evidence or {}
    user_priority = payload.get("user_priority") if isinstance(payload.get("user_priority"), dict) else {}
    if "active_subject_refs" in user_priority:
        return _normalize_subject_refs(user_priority.get("active_subject_refs"))
    explicit_priority_refs = _normalize_subject_refs(user_priority.get("subject_refs"))
    if explicit_priority_refs:
        return explicit_priority_refs
    explicit_observation_refs = _normalize_subject_refs(payload.get("subject_refs"))
    if explicit_observation_refs:
        return explicit_observation_refs
    explicit_observation_ref = _normalize_subject_refs([payload.get("subject_ref")])
    if explicit_observation_ref:
        return explicit_observation_ref
    values = (
        title,
        fact_text,
        detail_text,
        suggested_action,
        payload.get("display_summary"),
        payload.get("detail_text"),
        payload.get("fact_text"),
        user_priority.get("note"),
    )
    refs: list[str] = []
    for value in values:
        for match in find_crystal_ids(str(value or "")):
            normalized = match.upper()
            if normalized not in refs:
                refs.append(normalized)
    return refs


def _normalize_subject_refs(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    refs: list[str] = []
    for value in values:
        text = str(value or "").strip()
        crystal_ref = text.upper()
        if is_crystal_id(crystal_ref, exact=True):
            normalized = crystal_ref
        else:
            normalized_parts: list[str] = []
            for part in text.split("|"):
                key, separator, raw_value = part.partition(":")
                normalized_key = key.strip().upper()
                normalized_value = raw_value.strip()
                if (
                    not separator
                    or not normalized_value
                    or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", normalized_key)
                ):
                    normalized_parts = []
                    break
                if normalized_key in {"CRYSTAL_ID", "WAYBILL_NO", "PO_NUMBER"}:
                    normalized_value = normalized_value.upper()
                normalized_parts.append(f"{normalized_key}:{normalized_value}")
            normalized = "|".join(normalized_parts) if len(text) <= 240 else ""
        if normalized and normalized not in refs:
            refs.append(normalized)
    return refs


def _structured_subject_parts(value: Any) -> dict[str, str]:
    normalized_refs = _normalize_subject_refs([value])
    if not normalized_refs or ":" not in normalized_refs[0]:
        return {}
    normalized = normalized_refs[0]
    parts: dict[str, str] = {}
    for raw_part in normalized.split("|"):
        key, separator, raw_value = raw_part.partition(":")
        if (
            not separator
            or not raw_value.strip()
            or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", key)
        ):
            return {}
        parts[key.lower()] = raw_value.strip()
    return parts


def _compatible_lifecycle_status(status: Any) -> str:
    normalized = _clean(status, limit=40).lower()
    if normalized == "active":
        return "open"
    if normalized == "resolved":
        return "resolved_auto"
    if normalized == "dismissed":
        return "dismissed"
    if normalized == "muted":
        return "snoozed"
    return normalized or "open"


def _lifecycle_from_evidence(evidence: Any, status: Any) -> dict[str, str]:
    lifecycle = _json_object(_json_object(evidence).get("lifecycle"))
    lifecycle_status = _compatible_lifecycle_status(lifecycle.get("status") or status)
    return {
        "lifecycle_status": lifecycle_status,
        "lifecycle_label": LIFECYCLE_STATUS_LABELS.get(lifecycle_status, lifecycle_status),
    }


def _module_context_from_evidence(evidence: Any) -> dict[str, Any]:
    payload = _json_object(evidence)
    serialized_context = payload.get("module_context")
    if isinstance(serialized_context, dict):
        return serialized_context
    context = payload.get("platform_module_context")
    return context if isinstance(context, dict) else {}


def _compact_module_context(context: dict[str, Any]) -> dict[str, Any]:
    owner = context.get("owner") if isinstance(context.get("owner"), dict) else {}
    module_drift = context.get("module_drift") if isinstance(context.get("module_drift"), dict) else {}
    drift_summary = module_drift.get("summary") if isinstance(module_drift.get("summary"), dict) else {}
    return {
        "schema_version": context.get("schema_version"),
        "module_id": context.get("module_id"),
        "resolved": bool(context.get("resolved")),
        "display_name": context.get("display_name"),
        "category": context.get("category"),
        "owner": {
            "module_owner": owner.get("module_owner"),
            "business_write_mode": owner.get("business_write_mode"),
            "direct_mcp_sql_writer_enabled": bool(owner.get("direct_mcp_sql_writer_enabled")),
            "new_module_business_writer_enabled": bool(owner.get("new_module_business_writer_enabled")),
        },
        "routes": (context.get("routes") or [])[:3],
        "read_apis": (context.get("read_apis") or [])[:3],
        "contracts": context.get("contracts") or [],
        "module_drift": {
            "status": module_drift.get("status"),
            "drift_count": drift_summary.get("drift_count"),
            "high_count": drift_summary.get("high_count"),
            "medium_count": drift_summary.get("medium_count"),
            "drift_resolved": bool(context.get("drift_resolved") or module_drift.get("drift_resolved")),
            "drift_remaining": context.get("drift_remaining") or module_drift.get("drift_remaining"),
        },
    }


def _compact_module_drift(drift: Any) -> dict[str, Any]:
    payload = drift if isinstance(drift, dict) else {}
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    drift_count = int(summary.get("drift_count") or payload.get("drift_remaining") or 0)
    return {
        "schema_version": payload.get("schema_version"),
        "status": payload.get("status"),
        "summary": {
            "checked_count": summary.get("checked_count"),
            "drift_count": summary.get("drift_count"),
            "high_count": summary.get("high_count"),
            "medium_count": summary.get("medium_count"),
        },
        "drift_resolved": bool(payload.get("drift_resolved")) or drift_count == 0,
        "drift_remaining": payload.get("drift_remaining", drift_count),
        "drift_items": [
            {
                "component_type": item.get("component_type"),
                "ref": item.get("ref"),
                "severity": item.get("severity"),
                "message": item.get("message"),
            }
            for item in (payload.get("drift_items") or [])[:5]
            if isinstance(item, dict)
        ],
    }


def _compact_evidence_readback_plans(plans: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for plan in (plans or [])[:5]:
        if not isinstance(plan, dict):
            continue
        api = plan.get("api_readback") if isinstance(plan.get("api_readback"), dict) else {}
        db = plan.get("db_readback") if isinstance(plan.get("db_readback"), dict) else {}
        protected = plan.get("protected_content_policy") if isinstance(plan.get("protected_content_policy"), dict) else {}
        rows.append(
            {
                "schema_version": plan.get("schema_version"),
                "module_id": plan.get("module_id"),
                "evidence_ref": plan.get("evidence_ref"),
                "evidence_type": plan.get("evidence_type"),
                "api_readback": {
                    "available": bool(api.get("available")),
                    "endpoint": api.get("endpoint"),
                    "auth_required": bool(api.get("auth_required")),
                    "path_parameters": api.get("path_parameters") or [],
                },
                "db_readback": {
                    "available": bool(db.get("available")),
                    "mode": db.get("mode"),
                    "tables": [
                        {
                            "table": item.get("table"),
                            "primary_key_candidates": (item.get("primary_key_candidates") or [])[:5],
                            "time_fields": (item.get("time_fields") or [])[:5],
                            "business_fields": (item.get("business_fields") or [])[:8],
                        }
                        for item in (db.get("tables") or [])[:3]
                        if isinstance(item, dict)
                    ],
                    "write_sql_generated": bool(db.get("write_sql_generated")),
                },
                "protected_content_policy": {
                    "protected": bool(protected.get("protected")),
                    "inline_content_allowed": bool(protected.get("inline_content_allowed")),
                },
                "business_fact_write_enabled": bool(plan.get("business_fact_write_enabled")),
                "direct_sql_writer_enabled": bool(plan.get("direct_sql_writer_enabled")),
            }
        )
    return rows


def _compact_bounded_readback_previews(previews: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for preview in (previews or [])[:5]:
        if not isinstance(preview, dict):
            continue
        rows.append(
            {
                "schema_version": preview.get("schema_version"),
                "module_id": preview.get("module_id"),
                "evidence_ref": preview.get("evidence_ref"),
                "evidence_type": preview.get("evidence_type"),
                "executed": bool(preview.get("executed")),
                "status": preview.get("status"),
                "preview_limit": preview.get("preview_limit"),
                "table_count": preview.get("table_count"),
                "tables": [
                    {
                        "table": item.get("table"),
                        "exists": bool(item.get("exists")),
                        "row_count": item.get("row_count"),
                        "latest_timestamp_field": item.get("latest_timestamp_field"),
                        "latest_timestamp": item.get("latest_timestamp"),
                        "sample_fields": (item.get("sample_fields") or [])[:6],
                        "sample_row_count": item.get("sample_row_count"),
                    }
                    for item in (preview.get("tables") or [])[:3]
                    if isinstance(item, dict)
                ],
                "protected_content_policy": {
                    "protected": bool((preview.get("protected_content_policy") or {}).get("protected")),
                    "inline_content_allowed": bool(
                        (preview.get("protected_content_policy") or {}).get("inline_content_allowed")
                    ),
                },
                "business_fact_write_enabled": bool(preview.get("business_fact_write_enabled")),
                "direct_sql_writer_enabled": bool(preview.get("direct_sql_writer_enabled")),
                "write_sql_generated": bool(preview.get("write_sql_generated")),
            }
        )
    return rows


def _compact_evidence_refs(refs: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in (refs or [])[:5]:
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "ref": item.get("ref"),
                "evidence_type": item.get("evidence_type"),
                "owner": item.get("owner"),
                "read_api": item.get("read_api"),
                "tables": (item.get("tables") or [])[:5],
                "fields": (item.get("fields") or [])[:8],
                "access_method": item.get("access_method"),
            }
        )
    return rows


def _compact_owner_refs(owner: Any) -> dict[str, Any]:
    payload = owner if isinstance(owner, dict) else {}
    return {
        "module_owner": payload.get("module_owner"),
        "business_write_mode": payload.get("business_write_mode"),
        "direct_mcp_sql_writer_enabled": bool(payload.get("direct_mcp_sql_writer_enabled")),
        "new_module_business_writer_enabled": bool(payload.get("new_module_business_writer_enabled")),
        "writer_refs": [
            {
                "record_type": item.get("record_type"),
                "canonical_writer": item.get("canonical_writer"),
                "allowed_review_entrypoint": item.get("allowed_review_entrypoint"),
                "business_fact_tables": (item.get("business_fact_tables") or [])[:5],
                "direct_mcp_sql_writer_enabled": bool(item.get("direct_mcp_sql_writer_enabled")),
            }
            for item in (payload.get("writer_refs") or [])[:3]
            if isinstance(item, dict)
        ],
    }


def _compact_action_preview(preview: Any) -> dict[str, Any]:
    payload = preview if isinstance(preview, dict) else {}
    owner_preview = payload.get("owner_preview") if isinstance(payload.get("owner_preview"), dict) else {}
    return {
        "schema_version": payload.get("schema_version"),
        "module_id": payload.get("module_id"),
        "decision": payload.get("decision"),
        "execution_enabled": bool(payload.get("execution_enabled")),
        "business_fact_write_enabled": bool(payload.get("business_fact_write_enabled")),
        "direct_mcp_sql_writer_enabled": bool(payload.get("direct_mcp_sql_writer_enabled")),
        "owner_preview": {
            "status": owner_preview.get("status"),
            "preview_executed": bool(owner_preview.get("preview_executed")),
            "adapter": owner_preview.get("adapter"),
            "owner_decision": owner_preview.get("owner_decision"),
            "missing_requirements": owner_preview.get("missing_requirements") or [],
            "missing_context": owner_preview.get("missing_context") or [],
        },
        "owner_preview_status": payload.get("owner_preview_status") or owner_preview.get("status"),
        "missing_context": payload.get("missing_context") or owner_preview.get("missing_context") or [],
        "owner_preview_missing": payload.get("owner_preview_missing") or [],
        "allowed_next_tools": payload.get("allowed_next_tools") or [],
        "impact_scope": {
            "routes": ((payload.get("impact_scope") or {}).get("routes") or [])[:5],
            "read_apis": ((payload.get("impact_scope") or {}).get("read_apis") or [])[:5],
            "record_type": (payload.get("impact_scope") or {}).get("record_type") or "",
            "business_fact_tables": ((payload.get("impact_scope") or {}).get("business_fact_tables") or [])[:8],
        },
        "required_writer_gate": {
            "mode": (payload.get("required_writer_gate") or {}).get("mode"),
            "delegate_only": bool((payload.get("required_writer_gate") or {}).get("delegate_only")),
            "direct_sql_writer_forbidden": bool(
                (payload.get("required_writer_gate") or {}).get("direct_sql_writer_forbidden")
            ),
        },
    }


def serialize_observation(
    item: dict[str, Any],
    *,
    subject_items: list[dict[str, Any]] | None = None,
    formal_progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    del subject_items, formal_progress
    evidence = _json_object(item.get("evidence") or {})
    lifecycle = _lifecycle_from_evidence(evidence or item, item.get("status") or "active")
    full_module_context = _module_context_from_evidence(evidence or item)
    module_context = _compact_module_context(full_module_context) if full_module_context else {}
    return {
        "id": item.get("id"),
        "observation_key": item.get("observation_key") or "",
        "source_hash": item.get("source_hash") or "",
        "module": item.get("module") or "system",
        "category": item.get("category") or "attention",
        "severity": item.get("severity") or "info",
        "status": item.get("status") or "active",
        "lifecycle_status": item.get("lifecycle_status") or lifecycle["lifecycle_status"],
        "lifecycle_label": item.get("lifecycle_label") or lifecycle["lifecycle_label"],
        "title": item.get("title") or "",
        "fact_text": item.get("fact_text") or "",
        "detail_text": item.get("detail_text") or "",
        "suggested_action": item.get("suggested_action") or "",
        "display_summary": item.get("display_summary") or evidence.get("display_summary") or "",
        "anomaly_reason": item.get("anomaly_reason") or "",
        "anomaly_type": _clean(item.get("anomaly_type") or evidence.get("anomaly_type"), limit=80),
        "subject_refs": item.get("subject_refs")
        or _observation_subject_refs(
            title=item.get("title"),
            fact_text=item.get("fact_text"),
            detail_text=item.get("detail_text"),
            suggested_action=item.get("suggested_action"),
            evidence=evidence,
        ),
        "subject_items": item.get("subject_items") or [],
        "latest_formal_progress": item.get("latest_formal_progress") or {},
        "attention_recorded_at": item.get("attention_recorded_at") or "",
        "attention_source": item.get("attention_source") or "",
        "action_note": item.get("action_note") or "",
        "can_restore": bool(item.get("can_restore")),
        "route": _MODULE_ANOMALY_ROUTES.get(str(item.get("module") or ""), str(item.get("route") or settings.ops_attention_route))
        if item.get("feedback_status") == "priority_by_user"
        else item.get("route") or settings.ops_attention_route,
        "priority_score": int(item.get("priority_score") or 0),
        "feedback_status": item.get("feedback_status"),
        "user_priority": (
            evidence.get("user_priority")
            if isinstance(evidence.get("user_priority"), dict)
            else item.get("user_priority")
            if isinstance(item.get("user_priority"), dict)
            else {}
        ),
        "notification_class": str(
            item.get("notification_class") or evidence.get("notification_class") or "dashboard_only"
        ),
        "module_context": module_context,
        "evidence_refs": _compact_evidence_refs(item.get("evidence_refs") or full_module_context.get("evidence_refs")),
        "evidence_readback_plans": _compact_evidence_readback_plans(
            item.get("evidence_readback_plans") or full_module_context.get("evidence_readback_plans")
        ),
        "bounded_readback_preview": _compact_bounded_readback_previews(
            item.get("bounded_readback_preview") or full_module_context.get("bounded_readback_preview")
        ),
        "module_drift": _compact_module_drift(item.get("module_drift") or full_module_context.get("module_drift")),
        "drift_resolved": bool(item.get("drift_resolved") or full_module_context.get("drift_resolved")),
        "drift_remaining": item.get("drift_remaining", full_module_context.get("drift_remaining")),
        "anomaly_sources": item.get("anomaly_sources") or full_module_context.get("anomaly_sources") or [],
        "action_preview": _compact_action_preview(item.get("action_preview") or full_module_context.get("action_preview")),
        "owner_preview": item.get("owner_preview")
        or (full_module_context.get("action_preview") or {}).get("owner_preview")
        or {},
        "real_owner_preview": item.get("real_owner_preview")
        or (full_module_context.get("action_preview") or {}).get("real_owner_preview")
        or {},
        "owner_preview_missing": item.get("owner_preview_missing")
        or (full_module_context.get("action_preview") or {}).get("owner_preview_missing")
        or [],
        "owner_preview_status": item.get("owner_preview_status")
        or full_module_context.get("owner_preview_status")
        or ((full_module_context.get("action_preview") or {}).get("owner_preview") or {}).get("status"),
        "missing_context": item.get("missing_context")
        or full_module_context.get("missing_context")
        or ((full_module_context.get("action_preview") or {}).get("missing_context") or []),
        "suggested_recheck": item.get("suggested_recheck") or full_module_context.get("suggested_recheck") or {},
        "owner_refs": _compact_owner_refs(item.get("owner_refs") or (full_module_context.get("owner") or {})),
    }
