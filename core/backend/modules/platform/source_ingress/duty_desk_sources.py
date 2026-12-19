"""值班台从微信来源发现的事件：待审单、语义隔离的技术失败（都经存取口按事件读，不再直接查老表）。

本模块拥有这几张表，所以由本模块登记（清单 ``surfaces.duty_desk_sources``）；值班台只拼装。
待审记在 ERPNext 待办上（读单平台层的待审存取口）：待审单按事件读（``read_events``），当前状态、认相关事项的原文
也按事件读（值班台按事件调这两个函数）；群消息经消息口取。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.modules.platform.agent_runtime.public import (
    QUEUED_WECHAT_SOURCE_STATUSES, review_todo_store,
)

from . import message_store


def _text(value: datetime | None) -> str | None:
    """和原 SQL ``cast(x as text)`` 一样的时间文字（老库存的是“日期 时间”）。"""
    return value.strftime("%Y-%m-%d %H:%M:%S.%f") if value is not None else None


def _message_day(message: Any) -> str:
    when = message.occurred_at
    return when.date().isoformat() if when is not None else ""


def duty_desk_source(registry: Any, *, include_recent_closed: bool, cutoff: str, recent_minutes: int) -> dict[str, Any]:
    async def read_events() -> list[dict[str, Any]]:
        reviews = await review_todo_store.list_reviews(review_todo_store.WECHAT, statuses=["pending"])
        messages = await message_store.get_messages(
            [review.wechat_message_id for review in reviews if review.wechat_message_id is not None])
        events = []
        for review in reviews:
            message = messages.get(review.wechat_message_id) if review.wechat_message_id is not None else None
            if message is None or _message_day(message) < cutoff:
                continue
            events.append({
                "event_kind": "wechat_review", "event_key": f"wechat-review:{review.id}", "object_id": review.id,
                "source_id": review.wechat_message_id, "scope": message.group_name,
                "subject": review.suggested_type or "", "status": review.review_status,
                "occurred_at": _text(review.created_at), "fingerprint": str(review.id),
                "incident_key": f"incident:wechat:{review.wechat_message_id}",
                "owner_todo_keys": [review_todo_store.todo_key(review_todo_store.WECHAT, review.id)],
            })
        return events

    async def review_state(event: dict[str, Any]) -> str:
        review = await review_todo_store.get_wechat_review(event.get("object_id"))
        message = (await message_store.get_message(int(review.wechat_message_id))
                   if review is not None and review.wechat_message_id is not None else None)
        if message is None:
            return "missing"
        return "active" if review.review_status == "pending" and _message_day(message) >= cutoff else "inactive"

    async def review_text(event: dict[str, Any]) -> str | None:
        # 认“相关事项”用的原文（运单、采购单等编号从里面找）：待审单就是员工识别的结果。
        review = await review_todo_store.get_wechat_review(event.get("object_id"))
        return review.suggested_data_json if review is not None else None

    async def technical_failure_events() -> list[dict[str, Any]]:
        # 语义隔离的技术失败：读单状态 semantic_quarantined、消息日期不早于起算日的群消息（经消息口）。
        found = await message_store.list_messages(
            states=["semantic_quarantined"],
            since=datetime.fromisoformat(cutoff) if cutoff else None,
            newest_first=True,
            limit=500,
            with_content=False,
        )
        return [{
            "event_kind": "wechat_technical_failure",
            "event_key": f"wechat-technical:{message.id}:{message.parse_status}",
            "object_id": message.id, "source_id": message.id, "scope": message.group_name,
            "subject": message.parsed_type or "", "status": message.parse_status,
            "occurred_at": _text(message.occurred_at), "fingerprint": message.parse_status,
            "incident_key": f"incident:wechat:{message.id}",
        } for message in found if _message_day(message) >= cutoff]

    async def all_events() -> list[dict[str, Any]]:
        # 同一读单批次的几条合成一件事由值班台任务板按批次认（技术失败另从失败记录读，要和待审一起分）。
        return [*await read_events(), *await technical_failure_events()]

    async def technical_failure_state(event: dict[str, Any]) -> str:
        message = await message_store.get_message(int(event["source_id"])) if event.get("source_id") else None
        if message is None:
            return "missing"
        return "active" if message.parse_status in QUEUED_WECHAT_SOURCE_STATUSES and _message_day(message) >= cutoff else "inactive"

    live_state = {"wechat_review": review_state, "wechat_technical_failure": technical_failure_state}
    return {"read_events": all_events, "live_state": live_state,
            "match_text": {"wechat_review": review_text}}
