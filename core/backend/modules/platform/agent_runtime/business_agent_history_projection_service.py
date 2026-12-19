"""Read-only projection for current Decision v2 and historical Agent payloads.

This is the only module allowed to decode retired Decision JSON.  It never
authorizes, applies, invalidates, supersedes, or creates business data.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_EVEN
import json
import re
from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from .business_agent_registry import DECISION_VERSION, REVIEW_VERSION
from .business_agent_review_v2_service import (
    enrich_review_risk_presentation,
)
from .review_reason_presentation import ReviewSentenceContext
from .compiler_policy import compiler_policy

from backend.kernel.runtime.public import DecimalSpec, canonical_decimal_text, quantize_decimal
from .read_decision_store import DecisionRecord, list_decisions

_NUMERIC_SCALE_2_EVEN = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_EVEN, signed_zero=True)


ACTIVE_DECISION_STATES = {"current", "review_pending", "applying"}
HISTORICAL_REVIEW_RECORD_VERSION = (
    "business_agent_legacy_review_projection.v1"
)
REVIEW_EDIT_PROJECTION_VERSION = (
    "business_agent_review_edit_projection.v1"
)


def _legacy_review_reason_label(key: str) -> str:
    """Render a retired reason label, filling the one policy-owned slot."""

    label = compiler_policy().services.legacy_review_reason_labels[key]
    if key == "growth_crystal_prep_invalid_furnace":
        return label.format(
            furnace_workshop_total=compiler_policy().services.furnace_workshop_total,
        )
    return label


_LEGACY_REVIEW_REASON_TOKEN_LABELS = {
    "same": "同一",
    "furnace": "炉号",
    "assigned": "归到",
    "multiple": "多个",
    "stages": "工序",
    "stage": "工序",
    "no": "没有",
    "key": "关键",
    "entries": "条目",
    "entry": "条目",
    "visible": "可见",
    "empty": "空结果",
    "result": "结果",
    "results": "结果",
    "growth": "生长",
    "processing": "加工",
    "plan": "计划",
    "pair": "配对",
    "conflict": "冲突",
    "group": "分组",
    "count": "数量",
    "mismatch": "不一致",
    "blank": "空白",
    "sheet": "表单",
    "samefloor": "同楼层",
    "floor": "楼层",
    "kind": "类型",
    "shift": "错位",
    "suspected": "疑似",
    "ocr": "OCR",
    "review": "复核",
    "manual": "人工",
    "confirm": "确认",
    "apply": "入表",
    "block": "阻断",
    "live": "正式写库",
    "hard": "困难",
    "sample": "样本",
    "import": "导入",
    "second": "二次",
    "ai": "AI",
    "unknown": "未识别",
    "reason": "原因",
    "code": "标记",
}

_LEGACY_CRITICAL_READ_VALIDATION_PREFIX = (
    "critical_reads_failed_server_validation:"
)
_LEGACY_CRITICAL_READ_VALIDATION_LABELS = {
    "evidence_text_missing": "缺少可核对的图面文字",
    "prompt_injection_marker": "包含疑似指令文本",
    "schema_version_invalid": "证据格式版本不受支持",
    "does_not_match_record_payload": "与候选入库字段不一致",
    "structured_value_mismatch": "结构化读数与候选字段不一致",
    "structured_value_missing_from_evidence": "结构化读数没有出现在图面证据中",
}
_LEGACY_CRITICAL_READ_FIELD_LABELS = {
    "crystal_id": "晶体编号",
    "weight_g": "重量",
    "quantity": "数量",
    "stage": "工序",
    "furnace_nos": "炉号",
}
_LEGACY_VISUAL_REVIEW_FIELDS: dict[str, tuple[str, ...]] = {
    "growth_crystal_prep": ("crystal_id", "weight_g"),
    "processing_pickup": ("crystal_id", "weight_g"),
    "processing_slice_count": ("crystal_id", "quantity"),
    "sales_batch": ("crystal_id", "weight_g"),
}


def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _dedupe_texts(items: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _legacy_critical_read_text(
    payload: dict[str, Any] | None,
    index: int,
) -> str:
    if not isinstance(payload, dict) or index <= 0:
        return ""
    reads = (
        payload.get("_critical_reads")
        or payload.get("critical_reads")
        or []
    )
    if not isinstance(reads, list) or index > len(reads):
        return ""
    value = reads[index - 1]
    if isinstance(value, dict):
        for key in (
            "evidence_text",
            "text",
            "raw_text",
            "value",
            "description",
        ):
            text = str(value.get(key) or "").strip()
            if text:
                return text[:160]
        return ""
    return str(value or "").strip()[:160]


def _legacy_critical_read_validation_detail(
    raw: Any,
    payload: dict[str, Any] | None = None,
) -> str:
    code = str(raw or "").strip().casefold()
    if code == "critical_reads_payload_has_no_comparable_values":
        return "候选记录没有可供证据核对的字段"
    match = re.fullmatch(r"critical_read_(\d+)_(.+)", code)
    if not match:
        return "证据与候选记录没有闭合"
    index, reason_code = match.groups()
    field_match = re.fullmatch(
        r"field_(.+)_(mismatch|missing_from_evidence)",
        reason_code,
    )
    if field_match:
        field_name, failure_kind = field_match.groups()
        field_label = _LEGACY_CRITICAL_READ_FIELD_LABELS.get(
            field_name,
            "字段",
        )
        detail = (
            f"里的{field_label}与候选记录不一致"
            if failure_kind == "mismatch"
            else f"没有写出候选记录里的{field_label}"
        )
    else:
        detail = _LEGACY_CRITICAL_READ_VALIDATION_LABELS.get(
            reason_code,
            "没有通过字段一致性检查",
        )
    evidence = _legacy_critical_read_text(payload, int(index))
    if evidence:
        return f"关键证据「{evidence}」{detail}"
    return f"关键证据第 {index} 条{detail}"


def normalize_historical_review_reason(
    raw: Any,
    payload: dict[str, Any] | None = None,
) -> str:
    """Render one retired reason without granting it runtime authority."""

    if isinstance(raw, dict):
        message = raw.get("message") or raw.get("reason") or raw.get(
            "summary"
        )
        if message:
            return normalize_historical_review_reason(message, payload)
    text = str(raw or "").strip()
    if not text:
        return ""
    if len(text) <= 10_000 and text.startswith("{") and text.endswith("}"):
        try:
            structured = ast.literal_eval(text)
        except (SyntaxError, ValueError):
            structured = None
        if isinstance(structured, dict):
            message = (
                structured.get("message")
                or structured.get("reason")
                or structured.get("summary")
            )
            if message:
                return normalize_historical_review_reason(
                    message,
                    payload,
                )
    if text in compiler_policy().services.legacy_review_reason_labels:
        return _legacy_review_reason_label(text)
    lowered = text.casefold()
    if lowered.startswith(_LEGACY_CRITICAL_READ_VALIDATION_PREFIX):
        raw_details = text[
            len(_LEGACY_CRITICAL_READ_VALIDATION_PREFIX) :
        ].strip()
        details = [
            _legacy_critical_read_validation_detail(item, payload)
            for item in re.split(r"[；;]", raw_details)
            if str(item).strip()
        ]
        detail_text = (
            "；".join(_dedupe_texts(details))
            or "证据与候选记录没有闭合"
        )
        return (
            "系统已看懂单据，但发现证据和结构化草稿没有闭合："
            f"{detail_text}。当前没有自动入库，请对照原图修改后确认。"
        )
    if "；" in text:
        parts = [
            normalize_historical_review_reason(item, payload)
            for item in text.split("；")
        ]
        return "；".join(_dedupe_texts(parts))
    if ";" in text:
        parts = [
            normalize_historical_review_reason(item, payload)
            for item in text.split(";")
        ]
        return "；".join(_dedupe_texts(parts))
    if text.isascii():
        tokens = [
            item.strip().lower()
            for item in text.replace("-", "_").split("_")
            if item.strip()
        ]
        if tokens:
            translated = [
                _LEGACY_REVIEW_REASON_TOKEN_LABELS.get(item, item.upper())
                for item in tokens
            ]
            return (
                "Agent 建议人工确认："
                f"{' '.join(translated)}，请结合原消息和机器草稿复核。"
            )
        return (
            "Agent 建议人工确认：当前机器原因未中文化，"
            "请结合原消息和机器草稿复核。"
        )
    return text


def historical_wechat_review_reasons(
    payload: dict[str, Any],
) -> list[str]:
    reasons: list[str] = []
    primary = normalize_historical_review_reason(
        payload.get("_review_reason"),
        payload,
    )
    if primary:
        reasons.append(primary)
    raw_reasons = payload.get("_review_reasons") or []
    if isinstance(raw_reasons, list):
        for item in raw_reasons:
            text = normalize_historical_review_reason(item, payload)
            if text:
                reasons.append(text)
    agent_review = payload.get("_agent_review") or {}
    if isinstance(agent_review, dict):
        for item in agent_review.get("review_reasons") or []:
            text = normalize_historical_review_reason(item, payload)
            if text:
                reasons.append(text)
    ai_review = payload.get("_ai_review") or {}
    if isinstance(ai_review, dict):
        text = normalize_historical_review_reason(
            ai_review.get("reason"),
            payload,
        )
        if text:
            reasons.append(text)
    return _dedupe_texts(reasons)


def _decimal_value(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    text = (
        str(value)
        .strip()
        .replace(",", "")
        .replace("￥", "")
        .replace("¥", "")
    )
    try:
        return Decimal(text)
    except Exception:
        return None


def _format_amount(value: Decimal) -> str:
    normalized = quantize_decimal(value, _NUMERIC_SCALE_2_EVEN)
    if normalized == normalized.to_integral():
        return f"{int(normalized):,}"
    return f"{normalized:,.2f}".rstrip("0").rstrip(".")


def _legacy_declared_procurement_total(
    payload: dict[str, Any],
) -> Decimal | None:
    evidence_texts = [
        str(payload.get("summary") or ""),
        str(payload.get("notes") or ""),
    ]
    reads = (
        payload.get("_critical_reads")
        or payload.get("critical_reads")
        or []
    )
    evidence_texts.extend(
        _legacy_critical_read_text(payload, index)
        for index in range(
            1,
            len(reads) + 1 if isinstance(reads, list) else 1,
        )
    )
    pattern = re.compile(
        r"(?:含税\s*)?(?:总金额|合计金额|金额合计|总计|合计|总价)"
        r"\s*(?:[:：为是]|人民币)?\s*[￥¥]?\s*"
        r"([0-9][0-9,]*(?:\.\d+)?)\s*元?"
    )
    for text in evidence_texts:
        match = pattern.search(str(text or ""))
        if match:
            return _decimal_value(match.group(1))
    return None


def historical_procurement_amount_findings(
    payload: dict[str, Any],
) -> list[str]:
    """Preserve old Review diagnostics as read-only display text."""

    policy = compiler_policy().services
    entries = [
        item
        for item in (payload.get("entries") or [])
        if isinstance(item, dict)
    ]
    if not entries:
        return []
    findings: list[str] = []
    row_totals: list[Decimal] = []
    for index, entry in enumerate(entries, start=1):
        unit_price = _decimal_value(entry.get("unit_price"))
        quantity = _decimal_value(entry.get("quantity"))
        total_amount = _decimal_value(entry.get("total_amount"))
        if total_amount is not None:
            row_totals.append(total_amount)
        if (
            unit_price is None
            or quantity is None
            or total_amount is None
        ):
            continue
        calculated_candidates = policy.procurement_amount_candidates(
            unit_price=unit_price,
            quantity=quantity,
            quantity_unit=entry.get("unit"),
            notes=entry.get("notes"),
            price_expression=entry.get("price_expression"),
        )
        if not calculated_candidates:
            findings.append(
                f"第 {index} 行单价和数量的单位对不上、来源没写换算，金额核不了："
                f"本行写的是 {_format_amount(total_amount)} 元。"
            )
            continue
        calculated = calculated_candidates[0]
        if all(
            abs(candidate - total_amount) > Decimal("0.01")
            for candidate in calculated_candidates
        ):
            findings.append(
                f"第 {index} 行金额算不拢：单价 "
                f"{_format_amount(unit_price)} × 数量 "
                f"{_format_amount(quantity)} = "
                f"{_format_amount(calculated)} 元，但本行写的是 "
                f"{_format_amount(total_amount)} 元。"
            )
    declared_total = _legacy_declared_procurement_total(payload)
    if declared_total is not None and len(row_totals) == len(entries):
        rows_total = sum(row_totals, Decimal("0"))
        if abs(declared_total - rows_total) > Decimal("0.01"):
            expression = " + ".join(
                _format_amount(value) for value in row_totals
            )
            findings.insert(
                0,
                f"单据写明合计 {_format_amount(declared_total)} 元，"
                f"但 {len(row_totals)} 行明细合计 "
                f"{_format_amount(rows_total)} 元（{expression}），"
                f"相差 {_format_amount(abs(declared_total - rows_total))} 元；"
                "请确认是单据漏项还是合计填写错误，再把正式金额改成确认值。",
            )
    return _dedupe_texts(findings)


def historical_wechat_review_ai_summary(
    payload: dict[str, Any],
) -> str | None:
    ai_review = payload.get("_ai_review") or {}
    if not isinstance(ai_review, dict):
        ai_review = {}
    decision = str(ai_review.get("decision") or "").strip()
    decision_label = {
        "accept_observation": "AI 建议保留观测",
        "reject_ocr": "AI 建议按 OCR 错误处理",
        "needs_manual_confirm": "AI 建议继续人工确认",
    }.get(
        decision,
        "AI 建议继续复核" if decision else "",
    )
    recommendation = str(
        ai_review.get("apply_recommendation")
        or payload.get("_apply_recommendation")
        or ""
    ).strip()
    recommendation_label = {
        "write_stage_events_only": "先入观测，暂缓 run/projection",
        "block_apply": "先挡住 Apply",
        "needs_manual_confirm": "继续人工确认",
        "review_only": "先人工确认，不自动写正式表",
        "block_live": "先阻断正式写库",
        "auto_apply": "可直接写正式表",
    }.get(recommendation, "")
    try:
        confidence = float(
            ai_review.get("confidence")
            or payload.get("_confidence")
            or ""
        )
    except (TypeError, ValueError):
        confidence = 0.0
    confidence_label = (
        f"当前置信度 {confidence:.2f}" if confidence > 0 else ""
    )
    summary = "；".join(
        item
        for item in (
            decision_label,
            recommendation_label,
            confidence_label,
        )
        if item
    )
    return summary or None


def historical_wechat_payload_summary(
    payload: dict[str, Any],
) -> str:
    for container_key in ("_agent_review", "_ai_review"):
        container = payload.get(container_key) or {}
        if not isinstance(container, dict):
            continue
        for key in (
            "business_summary_zh",
            "summary",
            "notes",
            "reason",
        ):
            text = str(container.get(key) or "").strip()
            if text:
                return text
    reasons = historical_wechat_review_reasons(payload)
    return reasons[0] if reasons else ""


def historical_growth_review_reason(
    payload: dict[str, Any],
) -> str:
    reason = str(payload.get("_review_reason") or "").strip()
    if reason:
        return reason
    if payload.get("image_type") == "growth_crystal_prep":
        return "growth_crystal_prep"
    if payload.get("_known_true_ambiguous"):
        return "growth_true_hard_sample"
    if payload.get("_import_result"):
        return "growth_import_review"
    if payload.get("ambiguous_stages"):
        return "growth_ocr_ambiguous"
    return "pending_review"


def _structured_display_value(value: Any, *, field: str = "") -> str:
    if value in (None, "", [], {}):
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple, set)):
        rendered = [_structured_display_value(item) for item in value]
        return "、".join(item for item in rendered if item)
    if isinstance(value, dict):
        return ""
    if isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = str(value).strip()
    if (
        field in {"weight_g", "total_weight_g"}
        and text
        and not text.lower().endswith("g")
    ):
        return f"{text}g"
    return text


def _legacy_payload_rows(
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    for key in (
        "entries",
        "items",
        "tasks",
        "finished",
        "mounts",
        "discards",
    ):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _legacy_visual_primary_rows(
    payload: dict[str, Any],
    record_type: str,
) -> list[dict[str, Any]]:
    if record_type != "sales_batch":
        return _legacy_payload_rows(payload)
    rows: list[dict[str, Any]] = []
    for entry in payload.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        rough_items = entry.get("rough_items")
        if not isinstance(rough_items, list):
            rough_items = entry.get("crystal_items")
        rows.extend(
            item
            for item in (rough_items or [])
            if isinstance(item, dict)
        )
    return rows


def _legacy_visual_rows_by_position(
    value: Any,
) -> dict[int, dict[str, Any]]:
    rows: dict[int, dict[str, Any]] = {}
    items = value if isinstance(value, list) else []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        try:
            position = int(item.get("position") or index)
        except (TypeError, ValueError):
            position = index
        if position > 0:
            rows[position] = item
    return rows


def _legacy_visual_normalized_value(field: str, value: Any) -> str:
    if value in (None, ""):
        return ""
    if field == "crystal_id":
        text = re.sub(
            r"[‐‑‒–—―－]",
            "-",
            str(value).strip().upper(),
        )
        return re.sub(r"\s+", "", text)
    if field in {"weight_g", "quantity"}:
        parsed = _decimal_value(value)
        if parsed is None:
            return ""
        normalized = canonical_decimal_text(parsed, signed_zero=True)
        return "0" if normalized in {"", "-0"} else normalized
    return str(value).strip().casefold()


def _legacy_visual_reading_signature(
    reading: dict[str, Any] | None,
    fields: tuple[str, ...],
) -> tuple[str, ...]:
    item = reading or {}
    return tuple(
        _legacy_visual_normalized_value(field, item.get(field))
        for field in fields
    )


def _legacy_visual_reading_text(
    reading: dict[str, Any] | None,
    fields: tuple[str, ...],
) -> str:
    if not reading:
        return "未形成读数"
    rendered = [
        _structured_display_value(reading.get(field), field=field)
        for field in fields
    ]
    if any(rendered):
        return " / ".join(value or "字段空缺" for value in rendered)
    evidence_text = str(reading.get("evidence_text") or "").strip()
    if evidence_text:
        return f"{evidence_text}（未形成结构字段）"
    return "未形成读数"


def _legacy_visual_formal_candidates_text(
    candidates: list[dict[str, Any]],
    readings: tuple[dict[str, Any] | None, ...],
    fields: tuple[str, ...],
) -> str:
    if not candidates:
        return "未形成正式候选"
    visual_ids = {
        _legacy_visual_normalized_value(
            "crystal_id",
            item.get("crystal_id"),
        )
        for item in readings
        if item
        and _legacy_visual_normalized_value(
            "crystal_id",
            item.get("crystal_id"),
        )
    }
    visual_weights = {
        _legacy_visual_normalized_value(
            "weight_g",
            item.get("weight_g"),
        )
        for item in readings
        if item
        and _legacy_visual_normalized_value(
            "weight_g",
            item.get("weight_g"),
        )
    }
    matched: list[dict[str, Any]] = []
    for candidate in candidates:
        candidate_id = _legacy_visual_normalized_value(
            "crystal_id",
            candidate.get("crystal_id"),
        )
        candidate_weight = _legacy_visual_normalized_value(
            "weight_g",
            candidate.get("weight_g"),
        )
        if candidate_id not in visual_ids:
            continue
        if (
            "weight_g" in fields
            and visual_weights
            and candidate_weight not in visual_weights
        ):
            continue
        matched.append(candidate)
    if not matched:
        return (
            "无同编号+重量候选"
            if "weight_g" in fields
            else "无同编号候选"
        )
    rendered = [
        _legacy_visual_reading_text(candidate, fields)
        for candidate in matched
    ]
    return "；".join(_dedupe_texts(rendered))


def _legacy_visual_verification_conflict_rows(
    payload: dict[str, Any],
) -> list[dict[str, str]]:
    verification = payload.get("_visual_verification") or {}
    if (
        not isinstance(verification, dict)
        or str(verification.get("status") or "") != "review_required"
    ):
        return []
    record_type = str(
        verification.get("record_type")
        or payload.get("record_type")
        or ""
    ).strip()
    fields = _LEGACY_VISUAL_REVIEW_FIELDS.get(record_type)
    if not fields:
        return []
    primary = _legacy_visual_rows_by_position(
        _legacy_visual_primary_rows(payload, record_type)
    )
    second = _legacy_visual_rows_by_position(
        verification.get("second_readings")
    )
    third = _legacy_visual_rows_by_position(
        verification.get("third_readings")
    )
    details = [
        item
        for item in (verification.get("details") or [])
        if isinstance(item, dict)
    ]
    details_by_position: dict[int, list[dict[str, Any]]] = defaultdict(
        list
    )
    for item in details:
        try:
            position = int(item.get("position"))
        except (TypeError, ValueError):
            continue
        if position > 0:
            details_by_position[position].append(item)
    candidates = [
        item
        for item in (
            verification.get("formal_context_candidates") or []
        )
        if isinstance(item, dict)
    ]
    positions = sorted(
        set(primary)
        | set(second)
        | set(third)
        | set(details_by_position)
    )
    rows: list[dict[str, str]] = []
    has_third_round = bool(third) or bool(
        verification.get("third_readings")
    )
    for position in positions:
        primary_row = primary.get(position)
        second_row = second.get(position)
        third_row = third.get(position)
        primary_signature = _legacy_visual_reading_signature(
            primary_row,
            fields,
        )
        second_signature = _legacy_visual_reading_signature(
            second_row,
            fields,
        )
        third_signature = _legacy_visual_reading_signature(
            third_row,
            fields,
        )
        position_details = details_by_position.get(position, [])
        reading_conflict = primary_signature != second_signature
        adjudication_conflict = (
            has_third_round
            and third_signature
            not in {primary_signature, second_signature}
        )
        missing_adjudication = (
            has_third_round
            and (
                not third_row
                or any(not value for value in third_signature)
            )
        )
        if not (
            reading_conflict
            or adjudication_conflict
            or missing_adjudication
            or position_details
        ):
            continue
        issues: list[str] = []
        if reading_conflict:
            issues.append("主识别与独立复核不一致")
        if missing_adjudication:
            issues.append("裁决未形成完整字段")
        elif adjudication_conflict:
            issues.append("裁决与前两遍仍不一致")
        detail_reasons = {
            str(item.get("reason") or "")
            for item in position_details
        }
        if any(
            "formal_inventory" in reason
            for reason in detail_reasons
        ):
            issues.append("裁决结果未与正式在库闭合")
        if "adjudication_entry_count_mismatch" in detail_reasons:
            issues.append("裁决条目数量不一致")
        if not issues:
            issues.append("视觉复核未形成可靠共识")
        readings = (primary_row, second_row, third_row)
        rows.append(
            {
                "position": f"第 {position} 条",
                "primary": _legacy_visual_reading_text(
                    primary_row,
                    fields,
                ),
                "second": _legacy_visual_reading_text(
                    second_row,
                    fields,
                ),
                "adjudicated": (
                    _legacy_visual_reading_text(third_row, fields)
                    if has_third_round
                    else "未进入裁决"
                ),
                "formal": _legacy_visual_formal_candidates_text(
                    candidates,
                    readings,
                    fields,
                ),
                "issue": "；".join(_dedupe_texts(issues)),
            }
        )
    return rows


def _legacy_visual_verification_conflict_summary(
    rows: list[dict[str, str]],
) -> str:
    positions = "、".join(
        row["position"].replace("第 ", "").replace(" 条", "")
        for row in rows
    )
    return (
        f"视觉复核发现 {len(rows)} 条冲突，第 {positions} 条未形成可靠唯一闭合；"
        "当前没有自动入库，请逐条对照原图和正式业务候选。"
    )


def historical_visual_verification_conflict_section(
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    rows = _legacy_visual_verification_conflict_rows(payload)
    if not rows:
        return None
    return {
        "type": "wechat_structured_review_conflicts",
        "title": "视觉复核冲突",
        "status_label": f"需核对 · {len(rows)} 条",
        "status_tone": "orange",
        "summary": _legacy_visual_verification_conflict_summary(rows),
        "cards": [],
        "columns": [
            {"field": "position", "label": "位置"},
            {"field": "primary", "label": "主识别"},
            {"field": "second", "label": "独立复核"},
            {"field": "adjudicated", "label": "冲突裁决"},
            {"field": "formal", "label": "正式候选"},
            {"field": "issue", "label": "为何待审"},
        ],
        "rows": rows,
        "default_collapsed": False,
    }


def _format_legacy_ai_issue(issue: dict[str, Any]) -> str:
    reason = str(issue.get("reason") or "待人工确认").strip()
    original = str(issue.get("original") or "").strip()
    suggested = str(issue.get("suggested") or "").strip()
    parts: list[str] = []
    if original:
        parts.append(f"原值 {original}")
    if suggested:
        parts.append(f"建议 {suggested}")
    parts.append(reason)
    return " -> ".join(parts)


def historical_wechat_review_issue_projection(
    *,
    payload: dict[str, Any],
    review_status: str,
    final_type: str | None,
    suggested_type: str | None,
) -> tuple[list[str], list[str], list[str], str | None]:
    """Project retired gate diagnostics for UI display only."""

    import_result = payload.get("_import_result") or {}
    ai_review = payload.get("_ai_review") or {}
    second_layer = payload.get("second_layer") or {}
    review_reasons = historical_wechat_review_reasons(payload)
    editable_errors: list[str] = []
    system_errors: list[str] = []
    item_issues: list[str] = []
    visual_conflicts = _legacy_visual_verification_conflict_rows(
        payload
    )
    if visual_conflicts:
        editable_errors.append(
            _legacy_visual_verification_conflict_summary(
                visual_conflicts
            )
        )
        item_issues.extend(
            f"{row['position']}：主识别 {row['primary']}；"
            f"独立复核 {row['second']}；冲突裁决 "
            f"{row['adjudicated']}；正式候选 {row['formal']}。"
            f"{row['issue']}。"
            for row in visual_conflicts
        )
    review_type = str(
        final_type
        or suggested_type
        or payload.get("batch_kind")
        or ""
    ).strip()
    if review_type == "procurement_batch":
        editable_errors.extend(
            historical_procurement_amount_findings(payload)
        )
    if review_status == "review_failed":
        system_errors.append(
            "上次确认已触发入库失败，请检查正式表或下游规则"
        )
    visible_count = payload.get("visible_crystal_count")
    items = payload.get("items") or []
    if payload.get("_count_mismatch"):
        try:
            visible_count_text = str(int(visible_count))
        except (TypeError, ValueError):
            visible_count_text = (
                str(visible_count or "").strip() or "?"
            )
        editable_errors.append(
            f"晶体块数冲突：图片块数 {visible_count_text}，"
            f"当前条目 {len(items)}"
        )
    for item in import_result.get("violations") or []:
        text = str(
            item.get("reason") or item.get("rule") or ""
        ).strip()
        if text:
            editable_errors.append(text)
    for item in import_result.get("anomalies") or []:
        text = str(
            item.get("reason") or item.get("anomaly") or ""
        ).strip()
        if text:
            editable_errors.append(text)
    for index, entry in enumerate(payload.get("entries") or []):
        uncertain_fields = [
            str(field).strip()
            for field in (entry or {}).get("uncertain_fields") or []
            if str(field).strip()
        ]
        if uncertain_fields:
            item_issues.append(
                f"第 {index + 1} 条：{', '.join(uncertain_fields)}"
            )
    for issue in ai_review.get("suspected_ocr_issues") or []:
        if isinstance(issue, dict):
            item_issues.append(_format_legacy_ai_issue(issue))
    for decision in second_layer.get("stage_decisions") or []:
        if (
            not isinstance(decision, dict)
            or decision.get("status") != "ambiguous"
        ):
            continue
        stage = str(
            decision.get("stage") or "未知工序"
        ).strip()
        reasons = [
            str(item).strip()
            for item in decision.get("reasons") or []
            if str(item).strip()
        ]
        suffix = f"：{'；'.join(reasons)}" if reasons else ""
        item_issues.append(f"{stage}{suffix}")
    if str(suggested_type or "").strip() == "processing_image_unknown":
        description = str(
            payload.get("unknown_description") or ""
        ).strip()
        if description:
            editable_errors.append(
                f"机器无法确定图片类型：{description}"
            )
    if str(suggested_type or "").strip() == "sales_image":
        description = str(
            payload.get("unknown_description") or ""
        ).strip()
        if description:
            editable_errors.append(
                f"销售图片需人工确认：{description}"
            )
    editable_errors.extend(review_reasons)
    editable_errors = _dedupe_texts(editable_errors)
    system_errors = _dedupe_texts(system_errors)
    item_issues = _dedupe_texts(item_issues)
    problem_summary = (
        editable_errors[0]
        if editable_errors
        else system_errors[0] if system_errors else None
    )
    return (
        editable_errors,
        system_errors,
        item_issues,
        problem_summary,
    )


def project_historical_wechat_review_record(
    *,
    record_type: str,
    payload: dict[str, Any],
    review_status: str,
    review_id: int,
    wechat_message_id: int,
) -> dict[str, Any]:
    """Project a stored old Review without reviving its runtime contract."""

    normalized_payload = dict(payload)
    canonical_meta = {
        "schema_version": HISTORICAL_REVIEW_RECORD_VERSION,
        "source_schema": "wechat_parse_reviews",
        "record_index": 1,
        "record_type": str(record_type or "").strip(),
        "payload_keys": sorted(
            str(key) for key in normalized_payload
        ),
        "source_review_id": int(review_id),
        "source_wechat_message_id": int(wechat_message_id),
        "runtime_authority": False,
        "read_only": True,
        "business_fact_write_enabled": False,
        "direct_sql_writer_enabled": False,
    }
    return {
        "record_type": str(record_type or "").strip(),
        "record_payload": normalized_payload,
        "apply_recommendation": (
            str(
                payload.get("_apply_recommendation")
                or "review_only"
            )
        ),
        "needs_human_review": review_status == "pending",
        "review_reasons": historical_wechat_review_reasons(payload),
        "confidence": (
            payload.get("_confidence")
            or payload.get("confidence")
            or 0.0
        ),
        "_canonical_record": canonical_meta,
    }


def project_current_wechat_review_record(
    *,
    payload: dict[str, Any],
    review_status: str,
    review_id: int,
    wechat_message_id: int,
) -> dict[str, Any]:
    """Project a current Review into the existing editable workbench shape.

    The raw Review remains the formal ``business_agent_review.v2`` projection.
    This read-only view exposes only its server-compiled owner payload plus
    current risk metadata; it never reconstructs a retired model action.
    """

    if payload.get("schema_version") != REVIEW_VERSION:
        raise ValueError("business_agent_review_contract_required")
    editable = payload.get("editable_owner_command")
    if not isinstance(editable, dict):
        editable = {}
    record_payload = editable.get("payload")
    if not isinstance(record_payload, dict):
        record_payload = {}
    record_type = str(
        payload.get("record_type")
        or editable.get("record_type")
        or ""
    ).strip()
    # 读取投影与创建 Review 走同一翻译口：存量 risk 即使没有新结构化字段，
    # 只要带 Owner payload 与盲读证据，读出来的也是同一句人话。
    sentence_context = ReviewSentenceContext(
        record_type=record_type,
        owner_payload=record_payload or None,
        evidence=(
            editable.get("evidence")
            if isinstance(editable.get("evidence"), dict)
            else None
        ),
    )
    risks = [
        enrich_review_risk_presentation(dict(item), context=sentence_context)
        for item in payload.get("risks") or []
        if isinstance(item, dict)
    ]
    return {
        **({"case_explanation": payload["case_explanation"]} if "case_explanation" in payload else {}),
        "record_type": record_type,
        "record_payload": dict(record_payload),
        "source_refs": list(editable.get("source_refs") or []),
        "server_decision": "review",
        "review_pending": review_status == "pending",
        "risks": risks,
        "minimum_edit_fields": list(
            payload.get("minimum_edit_fields") or []
        ),
        "_canonical_record": {
            "schema_version": REVIEW_EDIT_PROJECTION_VERSION,
            "source_schema": REVIEW_VERSION,
            "record_index": 1,
            "record_type": record_type,
            "source_review_id": int(review_id),
            "source_wechat_message_id": int(wechat_message_id),
            "decision_id": payload.get("decision_id"),
            "runtime_fingerprint": payload.get(
                "runtime_fingerprint"
            ),
            "runtime_authority": False,
            "read_only": True,
            "business_fact_write_enabled": False,
            "direct_sql_writer_enabled": False,
        },
    }


def v3_review_issue_projection(
    payload: dict[str, Any],
) -> tuple[list[str], list[str], list[str], str | None]:
    """Return workbench issue text directly from registered current risks."""

    if payload.get("schema_version") != REVIEW_VERSION:
        raise ValueError("business_agent_review_contract_required")
    editable_errors: list[str] = []
    item_issues: list[str] = []
    for risk in payload.get("risks") or []:
        if not isinstance(risk, dict):
            continue
        reason = str(
            risk.get("reason_zh")
            or risk.get("why_not_closed_zh")
            or ""
        ).strip()
        action = str(
            risk.get("required_action_zh")
            or risk.get("minimum_human_action_zh")
            or ""
        ).strip()
        field = str(risk.get("field") or "").strip()
        field_label = str(
            risk.get("field_label_zh") or field
        ).strip()
        summary = "；".join(
            item for item in (reason, action) if item
        )
        if summary and summary not in editable_errors:
            editable_errors.append(summary)
        if field:
            detail = f"{field_label}：{summary or risk.get('code')}"
            if detail not in item_issues:
                item_issues.append(detail)
    problem_summary = editable_errors[0] if editable_errors else None
    return editable_errors, [], item_issues, problem_summary


def decision_storage_payload_for_reconciliation(
    row: DecisionRecord,
) -> dict[str, Any]:
    """Return stored JSON only for the audit lifecycle reconciler."""

    return _json_object(row.decision_json)


def project_business_agent_decision_history(
    row: DecisionRecord,
) -> dict[str, Any]:
    raw = _json_object(row.decision_json)
    is_v3 = raw.get("schema_version") == DECISION_VERSION
    if is_v3:
        projected = dict(raw)
        projected["history_payload_version"] = "v3"
    else:
        # Preserve historical observability without letting legacy action,
        # gate, or writer fields become an executable runtime contract.
        projected = {
            "history_payload_version": "legacy_read_only",
            "legacy_schema_version": raw.get("schema_version"),
            "legacy_policy_version": raw.get("policy_version"),
            "legacy_business_outcome": raw.get("business_outcome"),
            "legacy_action": raw.get("action"),
            "legacy_unresolved_risks": raw.get(
                "unresolved_risks"
            )
            or [],
            "legacy_review_reasons": raw.get("review_reasons") or [],
            "legacy_readback": raw.get("readback"),
        }
    projected.update(
        {
            "decision_id": row.decision_id,
            "source_key": row.source_key,
            "source_kind": row.source_kind,
            "source_id": row.source_id,
            "agent_name": row.agent_name,
            "record_type": row.record_type,
            "action": row.action,
            "state": row.state,
            "supersedes_decision_id": row.supersedes_decision_id,
            "authorized_by": row.authorized_by,
            "consumed_by": row.consumed_by,
            "created_at": (
                row.created_at.isoformat()
                if row.created_at
                else None
            ),
            "apply_started_at": (
                row.apply_started_at.isoformat()
                if row.apply_started_at
                else None
            ),
            "consumed_at": (
                row.consumed_at.isoformat()
                if row.consumed_at
                else None
            ),
            "invalidated_at": (
                row.invalidated_at.isoformat()
                if row.invalidated_at
                else None
            ),
            "read_only": True,
        }
    )
    return projected


async def decisions_for_source_object(
    *,
    db: AsyncSession,
    source_kind: str,
    source_id: str | int,
) -> list[dict[str, Any]]:
    rows = await list_decisions(
        source_kind=source_kind, source_id=str(source_id), newest_first=True,
    )
    active_by_key: dict[str, DecisionRecord] = {}
    latest_by_key: dict[str, DecisionRecord] = {}
    for row in rows:
        latest_by_key.setdefault(row.source_key, row)
        if row.state in ACTIVE_DECISION_STATES:
            active_by_key.setdefault(row.source_key, row)
    selected = [
        active_by_key.get(source_key, latest)
        for source_key, latest in latest_by_key.items()
    ]
    return [
        project_business_agent_decision_history(row)
        for row in selected
    ]


async def decisions_for_source_objects(
    *,
    db: AsyncSession,
    source_kind: str,
    source_ids: Iterable[str | int],
) -> dict[str, list[dict[str, Any]]]:
    """Batch the same active-or-latest Decision projection for list readers."""

    normalized_ids = sorted(
        {
            str(source_id).strip()
            for source_id in source_ids
            if str(source_id).strip()
        }
    )
    if not normalized_ids:
        return {}
    # 原来按来源号升序、号新的在前：查回来新的在前，再按来源号分组（组内保持新的在前），组按来源号排。
    rows = await list_decisions(
        source_kind=source_kind, source_ids=normalized_ids, newest_first=True,
    )
    grouped: dict[str, list[DecisionRecord]] = {}
    for row in rows:
        grouped.setdefault(str(row.source_id or ""), []).append(row)
    by_source = {key: grouped[key] for key in sorted(grouped)}
    result: dict[str, list[dict[str, Any]]] = {}
    for source_id, source_rows in by_source.items():
        active_by_key: dict[str, DecisionRecord] = {}
        latest_by_key: dict[str, DecisionRecord] = {}
        for row in source_rows:
            latest_by_key.setdefault(row.source_key, row)
            if row.state in ACTIVE_DECISION_STATES:
                active_by_key.setdefault(row.source_key, row)
        selected = [
            active_by_key.get(source_key, latest)
            for source_key, latest in latest_by_key.items()
        ]
        result[source_id] = [
            project_business_agent_decision_history(row)
            for row in selected
        ]
    return result


def latest_owner_payload(
    decisions: list[dict[str, Any]],
) -> tuple[dict[str, Any], str | None]:
    for decision in decisions:
        if decision.get("history_payload_version") != "v3":
            continue
        command = decision.get("owner_command")
        if not isinstance(command, dict):
            continue
        payload = command.get("payload")
        if isinstance(payload, dict):
            return dict(payload), str(
                decision.get("record_type") or ""
            ) or None
    return {}, None
