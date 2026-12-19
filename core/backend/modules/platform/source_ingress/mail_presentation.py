"""邮件展示读模型的通用框架：取值工具、来源优先级、模板压缩、持久化读写和刷新。

每一类邮件长什么样（字段、表头翻译、关联业务）由企业的邮件渠道参数里的
``build_presentation`` / ``load_presentation_related_entities`` 给；这里不认任何企业的模板。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from .mail_communications import load_mail_link_views, mail_links_for

from backend.modules.platform.agent_runtime.public import (
    REVIEW_VERSION,
    ReviewSentenceContext,
    enrich_review_risk_presentation,
)
from backend.timeutils import utc_now

from .business_message_presentations import (
    PRESENTATION_SCHEMA_VERSION,
    load_business_message_presentations,
    persisted_presentation_payload as read_persisted_presentation_payload,
)
from .mail_channel_profile import require_mail_channel_profile
from .mail_text_service import normalize_mail_display_text
from . import mail_store
from .business_message_presentations import MessagePresentation, save_business_message_presentations
from backend.modules.platform.agent_runtime.public import review_todo_store


logger = logging.getLogger(__name__)
FAILURE_AGENT_STATUSES = {
    "failed",
    "retry_pending",
    "semantic_quarantined",
    "machine_failed",
}
MISSING_DISPLAY_VALUES = {
    "",
    "-",
    "未识别",
    "待核对",
    "未识别/待核对",
}


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _json_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if not isinstance(value, str) or not value.strip():
        return []
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return loaded if isinstance(loaded, list) else []


def _clean_text(value: Any, *, limit: int = 1000) -> str:
    text = " ".join(str(value or "").split()).strip()
    if len(text) <= limit:
        return text
    return f"{text[: max(1, limit - 1)]}…"


def _first_text(*values: Any, limit: int = 1000) -> str:
    for value in values:
        text = _clean_text(value, limit=limit)
        if text:
            return text
    return ""


def _first_display_text(*values: Any, limit: int = 1000) -> str:
    for value in values:
        text = normalize_mail_display_text(str(value or ""))
        text = _clean_text(text, limit=limit)
        if text:
            return text
    return ""


def _is_display_value(value: Any) -> bool:
    text = _clean_text(value)
    return bool(text and text not in MISSING_DISPLAY_VALUES)


def _number_text(value: Any, *, suffix: str = "") -> str:
    if value in (None, ""):
        return "未识别/待核对"
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return _clean_text(value) or "未识别/待核对"
    rendered = f"{number:.3f}".rstrip("0").rstrip(".")
    return f"{rendered}{suffix}"


def _nested(payload: dict[str, Any], *paths: str) -> Any:
    for path in paths:
        current: Any = payload
        valid = True
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                valid = False
                break
            current = current[part]
        if valid and current not in (None, "", [], {}):
            return current
    return None


def _mail_link_facts(link: Any) -> tuple[str, dict[str, Any]]:
    payload = _json_dict(link.payload_json)
    record_type = _first_text(payload.get("record_type"))
    facts = payload.get("facts") if isinstance(payload.get("facts"), dict) else {}
    if not facts:
        facts = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    if not facts:
        manual = payload.get("manual_review") if isinstance(payload.get("manual_review"), dict) else {}
        facts = manual.get("final_data") if isinstance(manual.get("final_data"), dict) else {}
    return record_type, facts


def _decision_source_priority(status: Any) -> int:
    value = str(status or "")
    if value in {"approved", "applied"}:
        return 2
    if value == "skipped":
        return 1
    return 0


def _decision_authority_priority(source: Any) -> int:
    value = str(source or "").strip().lower()
    if value in {"manual", "communication"}:
        return 2
    if value == "agent":
        return 1
    return 0


def _presentation_sources(
    message: Any,
    *,
    canonical_payload: dict[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]], str]:
    sources: list[dict[str, Any]] = []
    classification = ""
    content_status = "source_fallback"
    if canonical_payload:
        sources.append(canonical_payload)
        classification = _first_text(canonical_payload.get("classification"))
        content_status = "formal_or_reviewed"
    decisions = sorted(
        (
            decision
            for decision in message.__dict__.get("review_decisions") or []
            if str(decision.decision_status or "")
            in {"approved", "applied", "skipped", "rejected"}
        ),
        key=lambda row: (
            _decision_authority_priority(row.source),
            row.reviewed_at or row.created_at or datetime.min,
            _decision_source_priority(row.decision_status),
            row.id,
        ),
        reverse=True,
    )
    for decision in decisions:
        final_data = _json_dict(decision.final_data_json)
        if final_data:
            sources.append(final_data)
            if not classification:
                classification = _first_text(
                    final_data.get("classification"),
                    decision.decision_type,
                )
            if content_status == "source_fallback":
                content_status = "formal_or_reviewed"
    links = sorted(
        (
            link
            for link in mail_links_for(message)
            if str(link.status or "") in {"approved", "applied"}
        ),
        key=lambda row: (row.updated_at or row.created_at or datetime.min, row.id),
        reverse=True,
    )
    for link in links:
        record_type, facts = _mail_link_facts(link)
        if facts:
            sources.append(facts)
        if not classification and record_type:
            classification = record_type
        if facts and content_status == "source_fallback":
            content_status = "formal_evidence"
    agent_payload = _json_dict(message.agent_suggestion_json)
    if agent_payload:
        sources.append(agent_payload)
        if not classification:
            classification = _first_text(agent_payload.get("classification"))
        if content_status == "source_fallback":
            content_status = "agent_observation"
    if not classification:
        classification = _first_text(message.agent_classification)
    return classification, sources, content_status


def _first_value(sources: Iterable[dict[str, Any]], *paths: str) -> Any:
    for source in sources:
        value = _nested(source, *paths)
        if value not in (None, "", [], {}):
            return value
    return None


def _first_items(sources: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    for source in sources:
        value = _nested(
            source,
            "items",
            "entries",
            "po_order.items",
            "quality_reject_business_summary.table_rows",
            "invoice.entries",
        )
        if isinstance(value, list):
            items = [
                dict(item) for item in value if isinstance(item, dict)
            ]
            if items:
                return items
    return []


def _unique_item_value(
    items: Iterable[dict[str, Any]],
    *keys: str,
) -> Any:
    values: list[Any] = []
    for item in items:
        for key in keys:
            value = item.get(key)
            if value in (None, "", [], {}):
                continue
            text = _clean_text(value)
            if text and text not in {_clean_text(existing) for existing in values}:
                values.append(value)
            break
    return values[0] if len(values) == 1 else None


def _field(label: str, value: Any, *, suffix: str = "") -> dict[str, str]:
    if suffix:
        rendered = _number_text(value, suffix=suffix)
    else:
        rendered = _clean_text(value) or "未识别/待核对"
    return {"label": label, "value": rendered}


def _split_display_fields(
    fields: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, str]], list[str]]:
    visible: list[dict[str, str]] = []
    unresolved: list[str] = []
    for field in fields:
        label = _clean_text(field.get("label"))
        value = _clean_text(field.get("value"))
        if not label:
            continue
        if _is_display_value(value):
            visible.append({"label": label, "value": value})
        elif label not in unresolved:
            unresolved.append(label)
    return visible, unresolved


def _visible_columns(
    items: list[dict[str, Any]],
    columns: list[dict[str, str]],
) -> list[dict[str, str]]:
    if not items:
        return []
    return [
        column
        for column in columns
        if any(_is_display_value(item.get(column["field"])) for item in items)
    ]


def _dedupe_labels(values: Iterable[Any]) -> list[str]:
    labels: list[str] = []
    for value in values:
        label = _clean_text(value)
        if label and label not in labels:
            labels.append(label)
    return labels


def _template_field_value(template: dict[str, Any], label: str) -> str:
    for field in template.get("fields") or []:
        if field.get("label") == label:
            return _clean_text(field.get("value"))
    return ""


def _other_template(sources: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "title": "其他",
        "fields": [
            _field("业务摘要", _first_value(sources, "summary", "business_summary_zh")),
            _field("邮件日期", _first_value(sources, "message_date")),
            _field("发件人", _first_value(sources, "sender")),
            _field("需要回复", _first_value(sources, "requires_reply")),
        ],
        "items": [],
        "columns": [],
    }


def _compact_template(template: dict[str, Any]) -> dict[str, Any]:
    """Keep recognized facts visible and collapse missing values into one list."""

    compact = dict(template)
    visible_fields, missing_fields = _split_display_fields(template.get("fields") or [])
    compact["fields"] = visible_fields
    compact["unresolved_fields"] = _dedupe_labels(
        [*(template.get("unresolved_fields") or []), *missing_fields]
    )
    items = [dict(item) for item in template.get("items") or [] if isinstance(item, dict)]
    columns = [
        dict(column)
        for column in template.get("columns") or []
        if isinstance(column, dict) and column.get("field") and column.get("label")
    ]
    compact["items"] = items
    compact["columns"] = _visible_columns(items, columns)
    compact["notes"] = [
        {
            "label": _clean_text(note.get("label")),
            "value": _clean_text(note.get("value"), limit=1200),
        }
        for note in template.get("notes") or []
        if isinstance(note, dict)
        and _is_display_value(note.get("label"))
        and _is_display_value(note.get("value"))
    ]
    return compact


def _sanitize_persisted_display(payload: dict[str, Any]) -> dict[str, Any]:
    """Apply display-only hygiene without changing last-good business semantics."""

    clean = dict(payload)
    for key in ("headline", "ai_advice", "source_summary"):
        clean[key] = _first_display_text(clean.get(key), limit=800 if key != "headline" else 240)
    excerpt = dict(clean.get("source_excerpt") or {})
    excerpt["summary"] = _first_display_text(
        excerpt.get("summary"),
        clean.get("source_summary"),
        limit=800,
    )
    excerpt["original_text"] = _first_display_text(excerpt.get("original_text"), limit=4000)
    clean["source_excerpt"] = excerpt
    if isinstance(clean.get("template"), dict):
        clean["template"] = _compact_template(clean["template"])
    return clean


def _technical_payload(message: Any) -> dict[str, Any]:
    failed = str(message.agent_status or "") in FAILURE_AGENT_STATUSES
    return {
        "status": str(message.agent_status or "not_run"),
        "has_failure": failed,
        "message": (
            "本次 Agent 处理未完成；页面保留最近一次成功结果和原始证据。"
            if failed
            else ""
        ),
    }


def persisted_presentation_payload(
    row: MessagePresentation | None,
    *,
    message: Any | None = None,
) -> dict[str, Any]:
    payload = read_persisted_presentation_payload(row)
    if not payload:
        return {}
    if message is not None:
        payload = dict(payload)
        payload["technical"] = _technical_payload(message)
        if str(message.agent_status or "") in FAILURE_AGENT_STATUSES:
            payload["last_good_preserved"] = True
    return payload


def _pending_business_review_reason_zh(message: Any) -> str:
    """待人工确认的 business_agent_review.v2 风险主句（统一翻译口生成）。

    分拣命中串（review_reason 里的 ``contact_domain:...;keyword:...``）是
    规则命中记录，不是给人看的原因；待确认文字一律由 review 翻译口生成。
    """

    for decision in message.__dict__.get("review_decisions") or []:
        if (
            str(decision.source or "") != "agent"
            or str(decision.decision_status or "") != "needs_review"
        ):
            continue
        payload = _json_dict(decision.final_data_json)
        if payload.get("schema_version") != REVIEW_VERSION:
            continue
        editable = payload.get("editable_owner_command")
        editable = editable if isinstance(editable, dict) else {}
        record_payload = (
            editable.get("payload")
            if isinstance(editable.get("payload"), dict)
            else None
        )
        evidence = (
            editable.get("evidence")
            if isinstance(editable.get("evidence"), dict)
            else None
        )
        context = ReviewSentenceContext(
            record_type=str(
                payload.get("record_type")
                or editable.get("record_type")
                or ""
            ).strip(),
            owner_payload=record_payload,
            evidence=evidence,
        )
        for risk in payload.get("risks") or []:
            if not isinstance(risk, dict):
                continue
            reason = str(
                enrich_review_risk_presentation(dict(risk), context=context).get(
                    "reason_zh"
                )
                or ""
            ).strip()
            if reason:
                return reason
    return ""


async def upsert_mail_presentations(
    db: AsyncSession,
    *,
    messages: Iterable[Any],
) -> dict[str, int]:
    rows = list(messages)
    await load_mail_link_views(db, rows)
    existing = await load_business_message_presentations(
        db,
        source_channel="mail",
        source_ids=(row.id for row in rows),
    )
    profile = require_mail_channel_profile()
    related_by_message = await profile.load_presentation_related_entities(
        db,
        messages=rows,
    )
    created = 0
    updated = 0
    now = utc_now()
    records: list[MessagePresentation] = []
    for message in rows:
        row = existing.get(int(message.id))
        failed_with_last_good = (
            row is not None
            and bool(read_persisted_presentation_payload(row))
            and str(message.agent_status or "") in FAILURE_AGENT_STATUSES
        )
        related_entities = related_by_message.get(int(message.id), {})
        projection = profile.build_presentation(
            message,
            persisted=row,
            related_entities=related_entities,
        )
        if related_entities:
            projection["related_entities"] = related_entities
        if row is None:
            created += 1
        else:
            updated += 1
        # 展示摘要记成这封邮件往来记录上的【读单】评论（内容没变不再记）。
        records.append(MessagePresentation(
            source_channel="mail",
            source_id=int(message.id),
            schema_version=PRESENTATION_SCHEMA_VERSION,
            category=str(projection["category"]),
            category_label=str(projection["category_label"]),
            headline=str(projection["headline"]),
            source_summary=str(projection["source_summary"]),
            ai_advice=str(projection["ai_advice"]),
            payload_json=json.dumps(
                projection,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
            content_status=str(projection["content_status"]),
            technical_status=str(message.agent_status or "not_run"),
            source_updated_at=message.updated_at,
            last_good_at=row.last_good_at if failed_with_last_good else now,
            created_at=row.created_at if row is not None else now,
            updated_at=now,
        ))
    await save_business_message_presentations(records, previous=existing)
    return {"created": created, "updated": updated, "total": len(rows)}


async def refresh_mail_presentation(
    db: AsyncSession,
    *,
    message_id: int,
) -> dict[str, int]:
    message = await mail_store.get_mail(int(message_id))
    if message is None:
        return {"created": 0, "updated": 0, "total": 0}
    # 邮件待审记在 ERPNext 待办上（待审存取口），按审核号先后。
    message.review_decisions = await review_todo_store.list_reviews("mail", source_ids=[int(message.id)])
    return await upsert_mail_presentations(db, messages=[message])


async def refresh_mail_presentation_safely(
    db: AsyncSession,
    *,
    message_id: int,
) -> bool:
    """Refresh the read model without changing a completed business result."""

    try:
        await refresh_mail_presentation(db, message_id=message_id)
        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception(
            "mail presentation refresh failed after business commit: message_id=%s",
            message_id,
        )
        return False
    return True


# 平台自己还有一个按存储行读回的同名函数（business_message_presentations）；对外用这个名字区分。
mail_persisted_presentation_payload = persisted_presentation_payload
