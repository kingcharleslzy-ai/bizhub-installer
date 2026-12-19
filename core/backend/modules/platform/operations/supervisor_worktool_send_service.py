from __future__ import annotations

from typing import Any

from backend.modules.platform.operations.clawbot_supervisor_brief_state import local_now
from backend.modules.platform.operations.supervisor_wechat_event_service import safe_record_wechat_event, safe_update_wechat_event
from backend.modules.platform.source_ingress.public import (
    WorktoolBridgeError,
    send_worktool_text_to_recipient,
)


def worktool_failure_status(exc: Exception) -> str:
    text = str(exc).lower()
    if "blocked by" in text or "not_allowed" in text:
        return "blocked_policy"
    if "not ready" in text:
        return "failed_bridge_unready"
    if "timed out" in text:
        return "failed_delivery_unconfirmed"
    if "duplicate send suppressed" in text:
        return "failed_duplicate"
    return "failed_send"


# 私聊问答回复发不出去时记成“排着重发”（往来记录 Scheduled），由私聊问答循环从往来记录里捡起来重发，重启不丢。


async def send_and_record_worktool_text(
    *,
    recipient_name: str,
    text: str,
    event_type: str,
    source: str,
    severity: str = "info",
    status_success: str = "sent",
    due_at: Any | None = None,
    related_supervisor_message_id: int | None = None,
    meta: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> list[str]:
    event_id = await safe_record_wechat_event(
        event_type=event_type,
        direction="outbound",
        recipient_name=recipient_name or None,
        severity=severity,
        status="sending",
        content=text,
        source=source,
        due_at=due_at,
        related_supervisor_message_id=related_supervisor_message_id,
        meta=meta,
        idempotency_key=idempotency_key,
    )
    try:
        result = await send_worktool_text_to_recipient(
            recipient_name=recipient_name,
            content=text,
            event_type=event_type,
            meta={"source": source, "event_type": event_type, "idempotency_key": idempotency_key},
            idempotency_key=idempotency_key,
        )
    except Exception as exc:
        status = worktool_failure_status(exc) if isinstance(exc, WorktoolBridgeError) else "failed_send"
        if source == "wecom_archive_qa":
            status = "retry_pending"
        await safe_update_wechat_event(event_id, status=status, error=str(exc))
        raise
    message_id = str(result.get("message_id") or "")
    await safe_update_wechat_event(
        event_id,
        status=status_success,
        sent_at=local_now(),
        external_message_ids=[message_id] if message_id else [],
    )
    return [message_id] if message_id else []
