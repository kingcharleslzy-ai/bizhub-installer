"""Registered WeChat group-message facts (``agent_context.business_facts[]``).

``wechat_messages`` belongs to this module, so its search and detail readers
live here and need no other module. How a customer names its groups in a
question (加工群、销售群…) is that customer's question route, not this reader.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.agent_attention.public import FACT_MAX_ROWS, fact_payload

from . import message_store
from .message_store import SourceMessage
from .wechat_workbench_service import _image_count


def _iso(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else (None if value is None else str(value))


def _latest_date_iso(dates: list[Any]) -> str | None:
    """Upper bound of the date column the reader actually consumed."""

    return _iso(max((item for item in dates if item), default=None))


def _month_window(month: str) -> tuple[datetime, datetime]:
    """[start, end) of a ``YYYY-MM`` month (or an ISO date's month).

    Message timestamps carry a time of day, so the exclusive end at the NEXT
    month's midnight is the only window that keeps ``8月31日 23:59``.
    """

    text = str(month or "").strip()
    first = date.fromisoformat(f"{text}-01" if re.fullmatch(r"\d{4}-\d{2}", text) else text[:10])
    return datetime(first.year, first.month, 1), datetime(first.year + first.month // 12, first.month % 12 + 1, 1)


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def _group_names_containing(text: str | None) -> list[str]:
    """群名去重排序取前 20（text 为空就是全部群名）。"""

    return await message_store.group_names(contains=text or None, limit=20)


async def _search_messages(
    *, group_text: str, keyword_text: str, window: tuple[datetime, datetime] | None
) -> list[SourceMessage]:
    """按群名包含、正文包含、消息时间查群消息，按消息时间倒序、编号倒序（没时间的排最后）。"""

    found = await message_store.list_messages(
        group_contains=group_text or None, content_contains=keyword_text or None,
        since=window[0] if window is not None else None, until=window[1] if window is not None else None,
    )
    found = [
        message for message in found
        if (not group_text or group_text.lower() in message.group_name.lower())
        and (not keyword_text or keyword_text.lower() in str(message.content or "").lower())
    ]
    found.sort(key=lambda message: message.id, reverse=True)
    found.sort(key=lambda message: message.wechat_timestamp or datetime.min, reverse=True)
    return found


async def wechat_group_message_search(
    db: AsyncSession,
    *,
    group: Any = None,
    month: Any = None,
    keyword: Any = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """Bounded WeChat group-message search with SQL-side filtering.

    All conditions (group name / month / content keyword) are pushed into the
    WHERE clause before pagination, so page 1 is not "the latest N messages
    that happen to match" but the first page of every match.
    """

    group_text = str(group or "").strip()
    keyword_text = str(keyword or "").strip()
    month_text = str(month or "").strip() if month else ""
    if not (group_text or keyword_text or month_text):
        return fact_payload(
            tool="wechat_group_message_search",
            params={},
            status="error",
            message="至少提供 group、month 或 keyword 之一。",
        )
    matched_group_names: list[str] = []
    if group_text:
        # A literal substring that matches no real group name is a scope
        # error, not a business zero: answering "0 messages" for a group
        # that was never named would silently confirm the wrong range.
        matched_group_names = await _group_names_containing(group_text)
        if not matched_group_names:
            available_group_names = await _group_names_containing(None)
            return fact_payload(
                tool="wechat_group_message_search",
                params={
                    **({"group": group_text} if group_text else {}),
                    **({"month": month_text} if month_text else {}),
                    **({"keyword": keyword_text} if keyword_text else {}),
                },
                summary={
                    "requested_group": group_text,
                    "matched_group_count": 0,
                    "available_group_names": available_group_names,
                    "range_check": "group 文本未命中任何真实群名；这是范围错误，不是业务零条。",
                },
                sources=["wechat_messages"],
                status="error",
                message=(
                    f"群名 “{group_text}” 不匹配任何真实群名，无法界定查询范围；"
                    "available_group_names 列出当前可用群名（最多 20 个），请改用其中之一。"
                ),
            )
    window = _month_window(month_text) if month_text else None
    matches = await _search_messages(group_text=group_text, keyword_text=keyword_text, window=window)
    total = len(matches)
    safe_page = max(1, int(page or 1))
    # The dispatcher's response cap is FACT_MAX_ROWS=20; clamping before the read
    # keeps page math and the truncated flag honest instead of reporting
    # page_size=50 while silently delivering 20 rows as if nothing was cut.
    safe_size = max(1, min(int(page_size or 20), FACT_MAX_ROWS))
    message_rows = matches[(safe_page - 1) * safe_size:safe_page * safe_size]
    rows = [
        {
            "message_id": int(row.id),
            "group_name": row.group_name,
            "sender": row.sender,
            "msg_type": row.msg_type,
            "wechat_timestamp": _iso(row.wechat_timestamp),
            "parse_status": row.parse_status,
            "content_summary": str(row.content or "")[:400],
            "image_count": _image_count(row),
            "matched_fields": (
                ["content"] if keyword_text and keyword_text in str(row.content or "") else []
            ),
            "media_entrypoint": f"/api/wechat/messages/{int(row.id)}/image",
        }
        for row in message_rows
    ]
    return fact_payload(
        tool="wechat_group_message_search",
        params={
            **({"group": group_text} if group_text else {}),
            **({"month": month_text} if month_text else {}),
            **({"keyword": keyword_text} if keyword_text else {}),
            "page": safe_page,
            "page_size": safe_size,
        },
        summary={
            "total_matches": int(total),
            "returned_count": len(rows),
            "page": safe_page,
            "page_size": safe_size,
            "truncated": safe_page * safe_size < int(total),
            **({"matched_group_names": matched_group_names} if group_text else {}),
            "content_searched_only": True,
            "coverage_note": "只检索消息 content 字段；图片 OCR 内容未检索，需图片内容时另行说明。",
        },
        rows=rows,
        sources=["wechat_messages"],
        data_as_of=_latest_date_iso([row.wechat_timestamp for row in message_rows]),
        status="ok" if rows else "empty",
        message="已按条件命中群消息。" if rows else "当前没有命中该条件的群消息。",
    )


async def wechat_message_detail(
    db: AsyncSession,
    *,
    message_id: Any,
    group: Any = None,
    month: Any = None,
) -> dict[str, Any]:
    """One WeChat message by its stable id; media bytes stay out.

    A group name or month named next to the id is a source restriction the
    reader verifies against the row: a contradiction is an explicit error, not
    permission to answer with a different message that happens to exist.
    """

    try:
        numeric_id = int(message_id)
    except (TypeError, ValueError):
        return fact_payload(
            tool="wechat_message_detail",
            params={"message_id": message_id},
            status="error",
            message="message_id 必须是整数。",
        )
    group_text = str(group or "").strip()
    month_text = str(month or "").strip() if month else ""
    echo_params: dict[str, Any] = {"message_id": numeric_id}
    if group_text:
        echo_params["group"] = group_text
    if month_text:
        echo_params["month"] = month_text
    row = await message_store.get_message(numeric_id)
    if row is None:
        return fact_payload(
            tool="wechat_message_detail",
            params=echo_params,
            status="empty",
            message=f"消息 {numeric_id} 不存在。",
        )
    if group_text and group_text not in str(row.group_name or ""):
        return fact_payload(
            tool="wechat_message_detail",
            params=echo_params,
            status="error",
            summary={"message_id": numeric_id, "group_name": row.group_name},
            message=(
                f"消息 {numeric_id} 属于「{row.group_name}」，不属于「{group_text}群」；"
                "编号与群限制矛盾，未换用其它消息回答。"
            ),
        )
    if month_text:
        window_start, window_end = _month_window(month_text)
        timestamp = row.wechat_timestamp
        if timestamp is None:
            # A missing timestamp cannot be verified against the named month;
            # claiming the check passed would present an unverified row as
            # matching. Report the gap instead of reading it as compliant.
            return fact_payload(
                tool="wechat_message_detail",
                params=echo_params,
                status="error",
                summary={
                    "message_id": numeric_id,
                    "group_name": row.group_name,
                    "month_restriction_checked": False,
                },
                message=(
                    f"消息 {numeric_id} 没有时间戳，无法核对是否属于 {month_text}；"
                    "不把缺值当作符合，请去掉月份限制重查或人工核对。"
                ),
            )
        if not (window_start <= timestamp < window_end):
            return fact_payload(
                tool="wechat_message_detail",
                params=echo_params,
                status="error",
                summary={"message_id": numeric_id, "group_name": row.group_name},
                message=(
                    f"消息 {numeric_id} 的时间是 {_iso(timestamp)}，不在 {month_text} 内；"
                    "编号与月份限制矛盾，未换用其它消息回答。"
                ),
            )
    content_text = str(row.content or "")
    return fact_payload(
        tool="wechat_message_detail",
        params=echo_params,
        summary={
            "message_id": numeric_id,
            "group_name": row.group_name,
            "msg_type": row.msg_type,
            "group_restriction_checked": bool(group_text),
            "month_restriction_checked": bool(month_text),
            "content_truncated": len(content_text) > 2000,
        },
        rows=[
            {
                "message_id": int(row.id),
                "group_name": row.group_name,
                "sender": row.sender,
                "msg_type": row.msg_type,
                "wechat_timestamp": _iso(row.wechat_timestamp),
                "parse_status": row.parse_status,
                "parsed_type": row.parsed_type,
                "content": content_text[:2000],
                "content_truncated": len(content_text) > 2000,
                "image_count": _image_count(row),
                "media_entrypoint": f"/api/wechat/messages/{int(row.id)}/image",
            }
        ],
        sources=["wechat_messages"],
        data_as_of=_iso(row.wechat_timestamp),
        status="ok",
        message=(
            "已返回该消息正文与附件引用（正文超长已截断并标注），不含媒体字节。"
            if len(content_text) > 2000
            else "已返回该消息正文与附件引用，不含媒体字节。"
        ),
    )
