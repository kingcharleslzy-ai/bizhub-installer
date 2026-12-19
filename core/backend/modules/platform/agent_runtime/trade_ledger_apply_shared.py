from __future__ import annotations

import re
from datetime import date as date_type
from typing import Any

from backend.modules.platform.agent_runtime.original_source_read import SourceMessage
from backend.kernel.runtime.public import parse_quantity_num, waybill_from_text


# 发生日期按来源的时间口径（source_time_policy）决定；这段话与看图核对共用。
SOURCE_CLUSTER_BUSINESS_DATE_RULE_ZH = (
    "消息业务日；发生日期按来源的时间口径决定，微信群来的信息一律以消息时间为准，"
    "页面或单据上写的日期只作参考"
)


def resolve_message_business_date(message: SourceMessage) -> date_type | None:
    if message.wechat_timestamp and hasattr(message.wechat_timestamp, "date"):
        return message.wechat_timestamp.date()
    return None


def _to_int(value: Any) -> int | None:
    return parse_quantity_num(value)


def _to_date(value: Any) -> date_type | None:
    text = str(value or "").strip()
    if not text:
        return None
    dotted = re.fullmatch(r"(?:(?P<year>\d{2,4})[./])?(?P<month>\d{1,2})[./](?P<day>\d{1,2})", text)
    if dotted:
        raw_year = dotted.group("year")
        if not raw_year:
            return None
        year = int(raw_year)
        if year < 100:
            year += 2000
        try:
            return date_type(year, int(dotted.group("month")), int(dotted.group("day")))
        except ValueError:
            return None
    try:
        return date_type.fromisoformat(text[:10])
    except ValueError:
        return None


def _optional_positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _append_note(existing: Any, detail: str) -> str:
    text = str(existing or "").strip()
    if not text:
        return detail
    if detail in text:
        return text
    return f"{text}；{detail}"


def _sf_waybill_no(*payloads: dict[str, Any]) -> str | None:
    """The canonical waybill carried by the first payload that has one."""

    for payload in payloads:
        raw = (
            payload.get("tracking_no")
            or payload.get("waybill_no")
            or payload.get("sf_waybill_no")
            or payload.get("mail_no")
        )
        if waybill_no := waybill_from_text(raw):
            return waybill_no
    return None


def _sf_tracking_note(*payloads: dict[str, Any]) -> str | None:
    waybill_no = _sf_waybill_no(*payloads)
    return f"顺丰单号 {waybill_no}" if waybill_no else None
