from __future__ import annotations

import json
from typing import Any


AGENT_CONSUMER_STATUS_PROJECTION_SCHEMA_VERSION = "agent_consumer_status_projection.v1"

MAIL_STATUS_LABELS = {
    "needs_review": "需入库确认",
    "pending": "需入库确认",
    "agent_processed": "待阅读提示",
    "failed": "异常失败",
    "approved": "已确认",
    "applied": "已入账",
    "skipped": "已跳过",
    "rejected": "已排除",
}

TECHNICAL_FAILURE_PROCESSING_STATUSES = {"semantic_quarantined"}


def _clean_text(value: Any, *, limit: int = 160) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return f"{text[:limit - 1]}..."


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        loaded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _first_clean_text(*values: Any, limit: int = 240) -> str:
    for value in values:
        text = _clean_text(value, limit=limit)
        if text and text != "-":
            return text
    return ""


def _looks_like_no_reply(text: str) -> bool:
    value = _clean_text(text, limit=240)
    return any(token in value for token in ("无需回复", "无须回复", "不需要回复", "不用回复", "无需单独回复", "不建议回复"))


def _mail_reply_required_status_label() -> str:
    """The mail channel's reply-required label, owned by the mail module."""

    from .agent_host import installed_agent_host
    from .contributions import AgentKnowledgeScope, read_agent_knowledge

    entry, = read_agent_knowledge(
        installed_agent_host().contracts,
        scope=AgentKnowledgeScope(
            scene="status_projection",
            consumer="mail_status_projection",
            topics=("mail.reply_required.status_label",),
        ),
    ).rules
    return entry.text_zh


def _mail_reply_requirement(item: dict[str, Any], *, review_status: str) -> dict[str, Any] | None:
    if _clean_text(item.get("communication_status_override"), limit=80) == "reply_required":
        return {
            "communication_status": "reply_required",
            "communication_status_label": _mail_reply_required_status_label(),
            "suggested_reply_zh": _clean_text(item.get("communication_suggested_reply_zh"), limit=500),
            "requested_action_zh": _clean_text(item.get("communication_requested_action_zh"), limit=300)
            or "客户来件已完成数据处理，但同会话尚未看到我方后续回复。",
            "counterparty_intent_zh": _clean_text(item.get("communication_counterparty_intent_zh"), limit=300),
            "reason": _clean_text(item.get("communication_reply_reason"), limit=300)
            or "客户最新来件仍需要我方回复；数据处理完成不等于沟通闭环。",
        }
    if review_status not in {"pending", "needs_review", "agent_processed"}:
        return None
    if _clean_text(item.get("mail_direction"), limit=80) != "incoming_customer":
        return None

    candidate = _json_dict(item.get("agent_suggestion_json"))
    if not candidate:
        return None
    understanding = candidate.get("mail_understanding") if isinstance(candidate.get("mail_understanding"), dict) else {}
    followup = candidate.get("business_followup_summary") if isinstance(candidate.get("business_followup_summary"), dict) else {}
    suggested_reply = _first_clean_text(
        understanding.get("suggested_reply_zh") if understanding else "",
        followup.get("suggested_reply_zh") if followup else "",
        candidate.get("suggested_reply_zh"),
        limit=500,
    )
    requested_action = _first_clean_text(
        understanding.get("requested_action_zh") if understanding else "",
        candidate.get("business_next_step_zh"),
        candidate.get("suggested_action_zh"),
        limit=300,
    )
    intent = _first_clean_text(
        understanding.get("counterparty_intent_zh") if understanding else "",
        candidate.get("business_intent_summary_zh"),
        candidate.get("business_summary_zh"),
        limit=300,
    )
    combined = " ".join(part for part in (suggested_reply, requested_action, intent) if part)
    if not combined or _looks_like_no_reply(combined):
        return None
    action_words = ("回复", "答复", "告知", "确认", "补发", "重新发送", "提供", "请查收", "请确认")
    explicit_reply = bool(suggested_reply) or any(word in combined for word in action_words)
    if not explicit_reply and not bool(candidate.get("reply_assist_allowed")):
        return None
    return {
        "communication_status": "reply_required",
        "communication_status_label": _mail_reply_required_status_label(),
        "suggested_reply_zh": suggested_reply,
        "requested_action_zh": requested_action,
        "counterparty_intent_zh": intent,
        "reason": "客户最新来件仍需要我方回复；数据处理完成不等于沟通闭环。",
    }


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _action_for_bucket(status_bucket: str) -> tuple[str, str]:
    if status_bucket == "notice":
        return "read", "标记已读"
    if status_bucket == "failed":
        return "inspect_failure", "查看异常"
    if status_bucket == "needs_review":
        return "review", "确认处理"
    return "done", "已完成"


def _base_projection(
    *,
    consumer: str,
    channel: str,
    source_type: str,
    source_id: Any,
    status_bucket: str,
    status_label: str,
    raw_status: str,
    processing_status: str,
    user_action_status: str,
    evidence_status: str,
    source_contracts: list[str],
    single_writer_owner: str,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    action_kind, action_label = _action_for_bucket(status_bucket)
    return {
        "schema_version": AGENT_CONSUMER_STATUS_PROJECTION_SCHEMA_VERSION,
        "consumer": consumer,
        "channel": channel,
        "source_type": source_type,
        "source_id": _int_or_none(source_id),
        "status_bucket": status_bucket,
        "status_label": status_label,
        "action_kind": action_kind,
        "action_label": action_label,
        "raw_status": raw_status,
        "processing_status": processing_status,
        "user_action_status": user_action_status,
        # An informational notice stays visible without inflating the human
        # action queue.  Reply-required mail is promoted explicitly below.
        "requires_user_action": status_bucket in {"needs_review", "failed"},
        "evidence_status": evidence_status,
        "source_contracts": source_contracts,
        "single_writer_owner": single_writer_owner,
        "business_fact_write_enabled": False,
        "legacy_payload_read": False,
        "detail": detail or {},
    }


def build_mail_status_projection(
    item: dict[str, Any],
    *,
    consumer: str = "message_platform_mail_summary",
) -> dict[str, Any]:
    review_status = _clean_text(item.get("review_status"), limit=40)
    processing_status = _clean_text(item.get("agent_status"), limit=40)
    technical_failure = processing_status in TECHNICAL_FAILURE_PROCESSING_STATUSES
    if technical_failure:
        status_bucket = "failed"
    elif review_status in {"needs_review", "pending"}:
        status_bucket = "needs_review"
    elif review_status == "agent_processed":
        status_bucket = "notice"
    elif review_status == "failed":
        status_bucket = "failed"
    else:
        status_bucket = "done"
    detail = {
        "agent_classification": _clean_text(item.get("agent_classification"), limit=80),
        "mail_direction": _clean_text(item.get("mail_direction"), limit=80),
        "technical_failure": technical_failure,
    }
    technical_failure_detail = item.get("technical_failure")
    if isinstance(technical_failure_detail, dict):
        detail["technical_failure_detail"] = technical_failure_detail
    reply_requirement = _mail_reply_requirement(item, review_status=review_status)
    if reply_requirement:
        detail.update(reply_requirement)
        if status_bucket == "done":
            status_bucket = "notice"
    evidence_status = "open" if status_bucket in {"needs_review", "notice"} else status_bucket
    presentation = (
        item.get("presentation_summary")
        if isinstance(item.get("presentation_summary"), dict)
        else {}
    )
    recorded_business_fact = (
        presentation.get("business_state") == "recorded"
        and status_bucket == "done"
    )
    projection = _base_projection(
        consumer=consumer,
        channel="mail",
        source_type="mail_message",
        source_id=item.get("id") or item.get("mail_message_id"),
        status_bucket=status_bucket,
        status_label=(
            "Agent 技术故障"
            if technical_failure
            else _mail_reply_required_status_label()
            if reply_requirement and status_bucket == "notice"
            else "需确认并回复"
            if reply_requirement and status_bucket == "needs_review"
            else str(presentation.get("business_status_label") or "已登记")
            if recorded_business_fact
            else MAIL_STATUS_LABELS.get(review_status, review_status or "-")
        ),
        raw_status=review_status,
        processing_status=processing_status,
        user_action_status=review_status,
        evidence_status=evidence_status,
        source_contracts=[
            "agent_report.v1",
            "business_agent_source_manifest.v1",
            "business_agent_semantic_candidate.v1",
            "business_agent_decision.v2",
            "mail_messages.review_status",
            "mail_understanding",
        ],
        single_writer_owner="business_agent_semantic_runtime.v1 registered Mail Owner",
        detail=detail,
    )
    if reply_requirement and status_bucket == "notice":
        projection["action_kind"] = "reply_required"
        projection["action_label"] = "已回复/无需回复"
        projection["requires_user_action"] = True
    return projection


def build_message_platform_summary_projection(
    *,
    wechat_counts: dict[str, int],
    mail_counts: dict[str, int],
    wechat_failure_events: int,
    mail_reply_required: int = 0,
) -> dict[str, Any]:
    return {
        "schema_version": AGENT_CONSUMER_STATUS_PROJECTION_SCHEMA_VERSION,
        "consumer": "message_platform_summary",
        "channels": {
            "wechat": {
                "status_counts": dict(wechat_counts),
                "active_failure_events": int(wechat_failure_events or 0),
                "source_contracts": [
                    "agent_report.v1",
                    "wechat_parse_reviews.review_status",
                    "business_agent_source_manifest.v1",
                    "business_agent_semantic_candidate.v1",
                    "business_agent_decision.v2",
                ],
                "single_writer_owner": "business_agent_semantic_runtime.v1 registered Owner",
            },
            "mail": {
                "status_counts": dict(mail_counts),
                "communication_counts": {
                    "reply_required": int(mail_reply_required or 0),
                },
                "source_contracts": [
                    "agent_report.v1",
                    "mail_messages.review_status",
                    "mail_understanding",
                    "business_agent_source_manifest.v1",
                    "business_agent_semantic_candidate.v1",
                    "business_agent_decision.v2",
                ],
                "single_writer_owner": "business_agent_semantic_runtime.v1 registered Mail Owner",
            },
        },
        "business_fact_write_enabled": False,
        "legacy_payload_read": False,
    }
