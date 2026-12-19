"""The director's brief for the control room: cached prose, bound advice, the refresh loop.

The platform owns the mechanism: the company-operations context shared with
the reports, the input-hash cache (a process-shared cache file, see
``kernel.runtime.shared_cache``) and its stale fallback, model choice and
fallback, failures written to the ERPNext error log, binding
advice to the items it was written for, and the resident-attention refresh
that runs between brief generations. A deployment registers one
``DirectorBriefPolicy``: who the director is, its cache scope and prompt
version, and how its control room builds the factual context.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.schemas.dashboard import ControlRoomDirectorSummary
from backend.timeutils import utc_now
from backend.modules.platform.agent_runtime.public import (
    CliproxyAgentError,
    agent_model_routing,
)
from backend.modules.platform.agent_attention.public import (
    read_work_queue,
    serialize_observation,
)

logger = logging.getLogger(__name__)

DIRECTOR_MAX_CACHE_ROWS = 24
DIRECTOR_TEXT_MIN_CHARS = 20
DIRECTOR_TEXT_MAX_CHARS = 220
DIRECTOR_DEFAULT_PENDING_TEXT = "总监摘要正在刷新，先看中间四个主模块、关注队列和最新事件。"
# 只要业务日与稳定业务事实哈希未变，复用同一份简报缓存（最长兜底 12 小时，避免内容未变时每 30 分钟无意义重算）。
DIRECTOR_BRIEF_CACHE_TTL_SECONDS = 12 * 3600
_VOLATILE_HASH_FIELDS = frozenset({
    "generated_at",
    "checked_at",
    "observed_at",
    "data_as_of",
    "refreshed_at",
    "fetched_at",
    "overview_generated_at",
    "snapshot_generated_at",
    "age_minutes",
    "age_seconds",
    "age_hours",
    "elapsed_seconds",
    "elapsed_minutes",
    "elapsed_ms",
    "stale_minutes",
    "stale_seconds",
    "refresh_count",
    "last_checked_at",
    "last_refreshed_at",
})

_refresh_lock = asyncio.Lock()


def _always_enabled() -> None:
    return None


@dataclass(frozen=True)
class DirectorBriefPolicy:
    """One deployment's director brief."""

    # Cache scope of the brief rows and of the resident observations it refreshes.
    scope: str
    prompt_version: str
    # First sentence of the instructions: who the director is.
    identity_line: str
    # async (db) -> the control room's bounded factual context.
    build_context: Callable[[AsyncSession], Awaitable[dict[str, Any]]]
    # Agent id sent with the model request.
    agent_id: str = "director-brief"
    # 主备按调度里登记的哪位助手走（智能助手页“控制室总监简报助手”）；定制层用自己的 agent_id 发请求也走这一位。
    route_agent_id: str = "director-brief"
    # Raises when the deployment's director module is disabled.
    require_enabled: Callable[[], None] = _always_enabled


def stable_json_dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _strip_volatile_hash_fields(value: Any) -> Any:
    """递归剔除轮询时间戳与耗时计数等易抖动字段，确保业务事实未变时哈希严格稳定。"""
    if isinstance(value, dict):
        return {
            key: _strip_volatile_hash_fields(val)
            for key, val in value.items()
            if str(key) not in _VOLATILE_HASH_FIELDS
        }
    if isinstance(value, list):
        return [_strip_volatile_hash_fields(item) for item in value]
    return value


def director_context_hash(context: dict[str, Any]) -> str:
    return hashlib.sha256(
        stable_json_dumps(_strip_volatile_hash_fields(context)).encode("utf-8")
    ).hexdigest()


def _iso_or_none(value: datetime | None) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _pending_summary(
    policy: DirectorBriefPolicy,
    *,
    status: str = "pending",
    attention_items: list[dict[str, Any]] | None = None,
) -> ControlRoomDirectorSummary:
    items = [_director_item(item) for item in (attention_items or [])]
    return ControlRoomDirectorSummary(
        text=DIRECTOR_DEFAULT_PENDING_TEXT,
        status=status,
        source="pending",
        stale=True,
        prompt_version=policy.prompt_version,
        primary_observation_key=next((item["observation_key"] for item in items if item["observation_key"]), None),
        attention_items=items,
    )


# 总监简报只是缓存：大屏后台进程算好，网页进程读，放进程共用缓存文件（kernel.runtime.shared_cache），不存表。
# 一个键留最近几份成功的简报；生成失败不留记录，写 ERPNext 报错日志。
def _brief_cache_key(policy: DirectorBriefPolicy) -> str:
    return f"director_brief.{policy.scope}.{policy.prompt_version}"


def _parse_time(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


def _cached_briefs(policy: DirectorBriefPolicy) -> list[SimpleNamespace]:
    from backend.kernel.runtime.public import read_shared_cache

    stored = read_shared_cache(_brief_cache_key(policy))
    rows = stored[0] if stored and isinstance(stored[0], list) else []
    return [SimpleNamespace(**{**row, "generated_at": _parse_time(row.get("generated_at")),
                               "expires_at": _parse_time(row.get("expires_at"))})
            for row in rows if isinstance(row, dict)]


def _summary_from_row(
    policy: DirectorBriefPolicy,
    row: SimpleNamespace,
    *,
    now: datetime | None = None,
    attention_items: list[dict[str, Any]] | None = None,
    force_stale: bool = False,
) -> ControlRoomDirectorSummary:
    current = now or utc_now()
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    items = [_director_item(item) for item in _cached_director_items(row, attention_items or [])]
    return ControlRoomDirectorSummary(
        text=row.summary_text.strip() or DIRECTOR_DEFAULT_PENDING_TEXT,
        status=row.status or "ready",
        source="director_agent",
        generated_at=_iso_or_none(row.generated_at),
        expires_at=_iso_or_none(row.expires_at),
        stale=force_stale or bool(row.expires_at and row.expires_at < current),
        model=row.model,
        prompt_version=row.prompt_version or policy.prompt_version,
        primary_observation_key=next((item["observation_key"] for item in items if item["observation_key"]), None),
        attention_items=items,
    )


async def build_company_operations_context(db: AsyncSession, *, context: dict[str, Any] | None = None, include_resolutions: bool = False, activity_date: date | None = None) -> dict[str, Any]:
    """Bound the director's presentation of the same formal work projection."""
    from backend.modules.platform.agent_attention.public import allowed_read_modules, full_read_modules

    from .company_activity_projection import LOCAL_ZONE, read_company_activity, read_today_company_plans

    allowed = allowed_read_modules()
    queue = await read_work_queue(db, allowed_modules=allowed)
    items = []
    for work in queue["items"]:
        if work["category"] == "progress":
            continue
        retained = dict(work.get("retained_context") or {})
        observation_key = work["occurrence_key"] if work["kind"] == "attention" else ""
        items.append({**retained, "item_key": work["item_key"], "source_identity": work["source_identity"],
            "answer_binding": work["answer_binding"], "observation_key": observation_key,
            "module": work["owner_module_id"], "category": work["category"],
            "title": retained.get("title") or work["title"], "fact_text": work["reason"],
            "severity": work["severity"], "priority_score": work["priority_score"],
            "lifecycle_status": work["lifecycle_status"], "feedback_status": work["feedback_status"],
            "subject_refs": work["subject_refs"], "subject_items": work["subject_items"],
            "route": "/messages?item_key=" + work["item_key"], "status": "active"})
    activity_day = activity_date or utc_now().replace(tzinfo=timezone.utc).astimezone(LOCAL_ZONE).date()
    activity = (context or {}).get("company_activity")
    scope = activity.get("scope", {}) if isinstance(activity, dict) else {}
    # A control-room read already carries this request's authorized formal feed.
    # Reuse only the same authorized day/scope; report builders with an explicit
    # target day continue to perform their existing dated read.
    same_scope = (
        scope.get("start_date") == str(activity_day)
        and scope.get("end_date") == str(activity_day)
        and scope.get("allowed_modules") == (sorted(allowed) if allowed is not None else "trusted_internal")
        and scope.get("offset") == 0
        and scope.get("business_date") is None
        and scope.get("activity_ref") is None
        and scope.get("date_basis") == "business_date"
    )
    if activity_date is not None or not same_scope:
        activity = await read_company_activity(db, start_date=activity_day, end_date=activity_day, limit=20,
                                               date_basis="business_date")
    plans = await read_today_company_plans(db, business_date=activity_day)
    resolutions = await read_work_queue(db, allowed_modules=allowed, category="progress", execution_status="closed", execution_date=activity_day, limit=6) if include_resolutions else None
    plans_missing = plans["total"] is None and plans.get("error") != "legacy_plans_unavailable"
    return {"source": "company_work_items", "attention_items": items[:6], "context_items": items[:6],
        "category_counts": queue["category_counts"], "requires_judgment_count": queue["requires_judgment_count"],
        "work_items": queue, "company_activity": activity, "today_plans": plans, "data_as_of": queue["data_as_of"],
        "completeness": {**queue["completeness"],
            "company_activity":{"status":"ok" if activity["total"] is not None else "unknown", "count":activity["total"], "sources":activity["completeness"]},
            "today_plans":{"status":plans["status"], "count":plans["total"]}},
        "recent_execution": resolutions,
        "partial": queue["total"] is None or activity["total"] is None or plans_missing or (resolutions is not None and resolutions["total"] is None),
        "truncated": len(items) > 6, "recent_resolved_count": 0,
        "attention_total": len(items) if queue["total"] is not None else None, "known_attention_total": len(items),
        "current_candidate_count": queue["known_total"], "db_active_count": sum(work["kind"] == "attention" for work in queue["items"]),
        "cached_prose_allowed": allowed is None or full_read_modules() <= allowed}


def _company_director_context(context: dict[str, Any], operations: dict[str, Any]) -> dict[str, Any]:
    # Keep real module metrics, replacing old independently selected tasks/events.
    return {**{key: value for key, value in context.items() if key not in {"todos", "insights", "events"}},
        "resident_observations": operations["context_items"], "resident_attention_source": operations["source"],
        "company_work_counts": operations.get("category_counts"), "company_work_partial": operations.get("partial", False),
        "company_activity": operations.get("company_activity", {}).get("items", [])}


def _with_operations_evidence(summary: ControlRoomDirectorSummary, context: dict[str, Any]) -> ControlRoomDirectorSummary:
    summary.data_as_of = context.get("data_as_of")
    summary.completeness = context.get("completeness") or {}
    summary.category_counts = context.get("category_counts") or {}
    summary.requires_judgment_count = context.get("requires_judgment_count")
    if context.get("partial"):
        summary.stale, summary.status = True, "partial"
    return summary


def _director_item(item: dict[str, Any]) -> dict[str, Any]:
    return {**serialize_observation(item), "item_key": item.get("item_key", ""),
            "source_identity": item.get("source_identity") or {}, "answer_binding": item.get("answer_binding") or {},
            "director_advice": item.get("director_advice") or {}}


async def get_cached_director_summary(
    policy: DirectorBriefPolicy,
    db: AsyncSession | Any,
    *,
    context: dict[str, Any],
) -> ControlRoomDirectorSummary:
    attention_context = await build_company_operations_context(db, context=context)
    attention_items = attention_context["attention_items"]
    context = _company_director_context(context, attention_context)
    if not isinstance(db, AsyncSession) or not attention_context.get("cached_prose_allowed", True) or attention_context.get("partial"):
        return _with_operations_evidence(_pending_summary(policy, attention_items=attention_items), attention_context)

    input_hash = director_context_hash(context)
    business_date = str(context.get("business_date") or "").strip()
    briefs = _cached_briefs(policy)
    current = utc_now()
    row = next(
        (
            brief for brief in briefs
            if brief.input_hash == input_hash
            and (
                not business_date
                or not getattr(brief, "business_date", None)
                or brief.business_date == business_date
            )
        ),
        None,
    )
    if row:
        return _with_operations_evidence(
            _summary_from_row(policy, row, now=current, attention_items=attention_items),
            attention_context,
        )

    # When factual inputs just changed, keep the latest compatible prose
    # visible during the background refresh gap, marked stale and paired with
    # the current structured attention items.
    fallback_max_age = max(
        DIRECTOR_BRIEF_CACHE_TTL_SECONDS,
        int(settings.dashboard_director_brief_interval_seconds or 1800) * 2,
    )
    fallback = next((brief for brief in briefs if brief.generated_at
                     and brief.generated_at >= current - timedelta(seconds=fallback_max_age)), None)
    if fallback is None:
        return _with_operations_evidence(_pending_summary(policy, attention_items=attention_items), attention_context)
    return _with_operations_evidence(_summary_from_row(
        policy,
        fallback,
        now=current,
        attention_items=attention_items,
        force_stale=True,
    ), attention_context)


def _extract_json_payload(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    candidates = [text]
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def normalize_director_agent_payload(raw: str) -> dict[str, Any]:
    parsed = _extract_json_payload(raw)
    text = ""
    advice_items: list[dict[str, str]] = []
    if parsed:
        for key in ("summary", "text", "brief", "director_summary"):
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                text = value
                break
        raw_advice = parsed.get("attention_advice")
        if isinstance(raw_advice, list):
            for item in raw_advice[:6]:
                if not isinstance(item, dict):
                    continue
                observation_key = str(item.get("observation_key") or "").strip()
                if not observation_key and not item.get("item_key"):
                    continue
                advice_items.append(
                    {
                        "observation_key": observation_key,
                        "item_key": str(item.get("item_key") or ""),
                        "source_identity": item.get("source_identity") or {},
                        "display_summary": _clean_director_visible_text(item.get("display_summary"), limit=140),
                        "detail_text": _clean_director_visible_text(item.get("detail_text"), limit=320),
                        "suggested_action": _clean_director_visible_text(item.get("suggested_action"), limit=220),
                    }
                )
    if not text:
        text = raw
    text = re.sub(r"```(?:json)?|```", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n\"'")
    if len(text) > DIRECTOR_TEXT_MAX_CHARS:
        clipped = text[:DIRECTOR_TEXT_MAX_CHARS]
        last_stop = max(clipped.rfind("。"), clipped.rfind("；"), clipped.rfind("，"))
        text = (clipped[: last_stop + 1] if last_stop >= 90 else clipped).strip()
    if len(text) < DIRECTOR_TEXT_MIN_CHARS:
        raise CliproxyAgentError("director brief text is too short")
    return {"summary": text, "attention_advice": advice_items}


def _clean_director_visible_text(value: Any, *, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if not text:
        return ""
    bad_patterns = (
        r"\b(?:shadow report|status=|decision=|self_check=|pending_review=|reviewed=)\b",
        r"^\s*[\[{].*[\]}]\s*$",
        r"\b(?:api|sql|schema|prompt|llm|hash|token|cookie)\b",
    )
    if any(re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL) for pattern in bad_patterns):
        return ""
    if len(text) <= limit:
        return text
    return text[:limit].rstrip()


def _director_brief_instructions(policy: DirectorBriefPolicy) -> str:
    return (
        f"{policy.identity_line}请根据下面的控制室轻量事实，"
        "写一段给老板在触控大屏上看的中文摘要，并给当前 attention_items 逐条写复核后的建议。\n\n"
        "要求：\n"
        "- 只输出 JSON，格式为 {\"summary\":\"...\",\"attention_advice\":[{\"item_key\":\"...\",\"source_identity\":{},\"observation_key\":\"...\",\"display_summary\":\"...\",\"detail_text\":\"...\",\"suggested_action\":\"...\"}]}。\n"
        "- summary 控制在 100 到 200 个中文字符左右；事情很少时可以更短，但不能少于 20 字。\n"
        "- attention_advice 只覆盖 resident_observations 里的当前事项；建议只保存到简报缓存，不替代用户决定和业务事实；item_key 与 source_identity 必须原样填写，有 observation_key 时也必须保留。\n"
        "- display_summary 是大屏两行建议，必须像人话，先说当前判断，再说先做哪一步；不要只是换同义词。\n"
        "- detail_text 说明你基于哪些输入事实判断，不要照抄字段。\n"
        "- suggested_action 说明老板或操作人员下一步该让谁查什么证据，不能写命令或技术字段。\n"
        "- 优先看统一事项及其完整性；排队/运行不是异常，解除关注不等于解决。company_activity 是登记动态，不是产量；计划/更正不得算完成。来源 partial 必须说明，不能新增或关闭事项。\n"
        "- lifecycle_status=priority_by_user 且 detail_text 已写明用户确认口径时，必须保留该口径；不要重复追问用户已回答的原因或处理方式，除非输入事实显示正式状态已实质变化。\n"
        "- resident_observations 里的 module_context / module_drift / drift_resolved / drift_remaining / evidence_readback_plans / bounded_readback_preview / action_preview / owner_preview / owner_preview_status / missing_context / suggested_recheck / owner 只用于判断复查路径、实证入口和已有负责人，不能当业务事实本身。\n"
        "- 像人讲话，直接说明现在最该盯什么、为什么、先处理哪件事；不要机械堆字段。\n"
        "- 只使用输入事实，不能发明客户、金额、炉号、异常、原因或处理结果。\n"
        "- 不要写 API、hash、字段名、脚本、模型、LLM、prompt、缓存等技术词。\n"
        "- 如果没有异常，就说明主链目前正常，继续盯最新事件和哨兵状态。"
    )


def _director_brief_input(context: dict[str, Any]) -> str:
    return f"控制室事实 JSON：\n{json.dumps(context, ensure_ascii=False, indent=2, default=str)}"


def build_director_prompt(policy: DirectorBriefPolicy, context: dict[str, Any]) -> str:
    return f"{_director_brief_instructions(policy)}\n\n{_director_brief_input(context)}"


def _store_ready_brief(
    policy: DirectorBriefPolicy,
    *,
    input_hash: str,
    source: str,
    model: str | None,
    summary_text: str,
    usage: dict[str, Any] | None = None,
    business_date: str | None = None,
) -> None:
    from backend.kernel.runtime.public import write_shared_cache

    now = utc_now().replace(tzinfo=timezone.utc)
    ttl_seconds = max(
        DIRECTOR_BRIEF_CACHE_TTL_SECONDS,
        int(settings.dashboard_director_brief_interval_seconds or 1800),
    )
    brief = {
        "status": "ready", "source": source, "model": model, "input_hash": input_hash,
        "business_date": str(business_date or "").strip() or None,
        "prompt_version": policy.prompt_version, "summary_text": summary_text,
        "usage_json": stable_json_dumps(usage or {}), "generated_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=ttl_seconds)).isoformat(),
    }
    kept = [vars(row) | {"generated_at": _iso_or_none(row.generated_at), "expires_at": _iso_or_none(row.expires_at)}
            for row in _cached_briefs(policy) if row.input_hash != input_hash]
    write_shared_cache(_brief_cache_key(policy), [brief, *kept][:DIRECTOR_MAX_CACHE_ROWS])


def _latest_fresh_row(
    policy: DirectorBriefPolicy,
    *,
    input_hash: str,
    now: datetime,
    business_date: str | None = None,
) -> SimpleNamespace | None:
    current = now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now
    target_day = str(business_date or "").strip()
    for row in _cached_briefs(policy):
        if row.input_hash != input_hash:
            continue
        row_day = str(getattr(row, "business_date", None) or "").strip()
        if target_day and row_day and row_day != target_day:
            continue
        if row.expires_at and row.expires_at >= current:
            return row
    return None


async def _record_failed_brief(
    policy: DirectorBriefPolicy,
    *,
    context: dict[str, Any],
    input_hash: str,
    source: str,
    model: str | None,
    exc: Exception,
) -> dict[str, Any]:
    from .erpnext_client import ErpClient

    try:
        erp = ErpClient.from_settings()
        try:
            await erp.insert("Error Log", {"method": f"总监简报生成失败（{source} {model or ''}）"[:140],
                                           "error": str(exc)[:4000]})
        finally:
            await erp.close()
    except Exception:
        logger.exception("failed to write ERPNext error log for director brief")
    logger.warning("director brief refresh failed: %s", exc)
    return {"status": "failed", "input_hash": input_hash[:12], "error": str(exc)[:240]}


async def _refresh_resident_attention_with_session(policy: DirectorBriefPolicy, session: AsyncSession) -> tuple[dict[str, Any], dict[str, Any]]:
    context = await policy.build_context(session)
    attention_context = await build_company_operations_context(session, context=context)
    context = _company_director_context(context, attention_context)
    return context, attention_context


def _advice_binding(item: dict[str, Any]) -> dict[str, Any]:
    answer = item.get("answer_binding") or {}
    return {"item_key":item.get("item_key"), "source_identity":item.get("source_identity") or {},
            "answer_round":{key:answer[key] for key in ("case_id", "event_key", "review_id", "review_version", "delivery_fingerprint", "human_answer_id") if key in answer},
            "subject_refs":item.get("subject_refs") or [],
            "user_decision":{key:(item.get("user_priority") or {})[key] for key in ("note", "recorded_at", "source_feedback_id", "close_condition", "active_subject_refs", "resolved_subject_refs", "restored_subject_refs") if key in (item.get("user_priority") or {})}}


def _bound_director_advice(advice, current_items):
    current = {item["item_key"]:item for item in current_items}
    result = []
    for item in advice:
        if not isinstance(item, dict):
            continue
        target = current.get(item.get("item_key"))
        if target is None or item.get("source_identity") != target.get("source_identity"):
            continue
        if item.get("observation_key", "") != target.get("observation_key", ""):
            continue
        if item.get("binding") is not None and item["binding"] != _advice_binding(target):
            continue
        result.append({**item, "binding":_advice_binding(target)})
    return result[:6]


def _cached_director_items(row, items):
    try:
        usage = json.loads(row.usage_json or "{}")
    except (TypeError, ValueError):
        usage = {}
    raw = usage.get("director_attention_advice") or [] if isinstance(usage, dict) else []
    advice = {item["item_key"]:item for item in _bound_director_advice(
        [item for item in raw if isinstance(item, dict) and isinstance(item.get("binding"), dict)], items)}
    return [{**item, "director_advice": advice.get(item["item_key"], {})} for item in items]


async def refresh_resident_attention_once(policy: DirectorBriefPolicy, db: AsyncSession | None = None) -> dict[str, Any]:
    """Refresh Resident AI derived attention without calling the director LLM."""

    policy.require_enabled()
    if not settings.dashboard_director_brief_enabled:
        return {"status": "disabled"}

    async with _refresh_lock, (nullcontext(db) if db is not None else AsyncSession()) as session:
        _context, attention_context = await _refresh_resident_attention_with_session(policy, session)
        return {
            "status": "ready",
            "source": "resident_attention",
            "observations": attention_context["db_active_count"],
            "current_candidate_count": attention_context["current_candidate_count"],
            "db_active_count": attention_context["db_active_count"],
        }


async def refresh_director_brief_once(policy: DirectorBriefPolicy, db: AsyncSession | None = None) -> dict[str, Any]:
    policy.require_enabled()
    if not settings.dashboard_director_brief_enabled:
        return {"status": "disabled"}

    async with _refresh_lock, (nullcontext(db) if db is not None else AsyncSession()) as session:
        context, attention_context = await _refresh_resident_attention_with_session(policy, session)
        input_hash = director_context_hash(context)
        business_date = str(context.get("business_date") or "").strip()
        now = utc_now()
        existing = _latest_fresh_row(policy, input_hash=input_hash, now=now, business_date=business_date)
        if existing:
            return {"status": "skipped", "reason": "fresh_cache", "input_hash": input_hash[:12]}

        route = agent_model_routing.effective_route(policy.route_agent_id)
        primary_model = str(route.get("primary_model") or "").strip()
        fallback_model = str(route.get("fallback_model") or "").strip()
        has_primary = bool(
            primary_model and agent_model_routing.channel_configured(agent_model_routing.channel_of(primary_model))
        )
        has_fallback = bool(
            fallback_model and agent_model_routing.channel_configured(agent_model_routing.channel_of(fallback_model))
        )
        if not has_primary and not has_fallback:
            return {
                "status": "skipped",
                "reason": "director_brief_model_unconfigured",
                "observations": attention_context["db_active_count"],
            }

        # 控制室上下文与关注事项已由确定性代码从 ERPNext 官方表取准，直接单轮无工具成文；
        # 统一按「智能助手」设备间主备路由（默认 DeepSeek V4 Flash，备选主模型）调用，避免重型工具循环与重复双调。
        model = primary_model if has_primary else fallback_model
        source = "agno_agent"
        try:
            from backend.architecture.profile_registry import get_runtime_registry

            run_agent = get_runtime_registry().resolve_capability("platform.agent_interface.read", "run_readonly_agno_agent")
            agno_result = await asyncio.wait_for(
                run_agent(
                    _director_brief_input(context),
                    agent_id=policy.route_agent_id,
                    agent_label="控制室总监简报",
                    instructions=_director_brief_instructions(policy),
                    include_erp_tools=False,
                    db=session,
                ),
                timeout=float(settings.dashboard_director_brief_timeout_seconds),
            )
            model = str(agno_result.get("model") or model)
            brief_text = str(agno_result.get("text") or "").strip()
            brief_usage = agno_result.get("usage") if isinstance(agno_result.get("usage"), dict) else None
            if not brief_text:
                raise RuntimeError("empty_director_brief_reply")
            director_payload = normalize_director_agent_payload(brief_text)
            summary_text = director_payload["summary"]
            advice = (
                _bound_director_advice(director_payload["attention_advice"], attention_context["attention_items"])
                if not attention_context.get("partial")
                else []
            )
            _store_ready_brief(
                policy,
                input_hash=input_hash,
                business_date=business_date,
                source=source,
                model=model,
                summary_text=summary_text,
                usage={**(brief_usage or {}), "director_attention_advice": advice},
            )
            return {
                "status": "ready",
                "input_hash": input_hash[:12],
                "chars": len(summary_text),
                "model": model,
                "input_tokens": int((brief_usage or {}).get("input_tokens") or 0),
                "output_tokens": int((brief_usage or {}).get("output_tokens") or 0),
                "attention_advice_updated": len(advice),
            }
        except Exception as exc:
            return await _record_failed_brief(
                policy,
                context=context,
                input_hash=input_hash,
                source=source,
                model=model,
                exc=exc,
            )


async def director_brief_refresh_loop(
    policy: DirectorBriefPolicy,
    interval_seconds: int | None = None,
    *,
    brief_interval_seconds: int | None = None,
) -> None:
    policy.require_enabled()
    interval = max(int(interval_seconds or settings.dashboard_director_brief_refresh_interval_seconds or 120), 60)
    brief_interval = max(int(brief_interval_seconds or settings.dashboard_director_brief_interval_seconds or 1800), interval)
    next_brief_refresh_at = 0.0
    while True:
        # 冷页面快照（总览/消息摘要/工作队列）由 dashboard_snapshot_refresh_loop
        # 按数据变化信号重算；本循环只保留简报与驻留注意力刷新。
        # 片台账写入即过账（批次 2A）：单据提交时由内核过账，刷新循环不再周期补写。
        try:
            from backend.kernel.runtime.public import read_request_scope

            current = time.monotonic()
            # 一轮刷新里各模块对外部账本的逐个读只取一次（和网页查看请求同一个只读范围；要写的模块写时自己作废）
            async with read_request_scope():
                if current >= next_brief_refresh_at:
                    result = await refresh_director_brief_once(policy)
                    next_brief_refresh_at = time.monotonic() + brief_interval
                    logger.info("director brief refresh result: %s", result)
                else:
                    result = await refresh_resident_attention_once(policy)
                    logger.info("resident attention refresh result: %s", result)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("director brief refresh loop failed")
        await asyncio.sleep(interval)
