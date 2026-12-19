"""Read-only task, formal-source and notification states with separate authorities.

The Host supplies its task state and exact source readback. Neither a task result
nor a notification receipt can close a business source. No customer code or
persistent lifecycle is owned by this projection.
"""

from __future__ import annotations

from typing import Any


TASK_LABELS = {
    "queued": "等待接单",
    "running": "正在处理",
    "waiting_for_input": "等待你的判断",
    "blocked": "处理受阻",
    "failed": "任务执行失败",
    "reported_complete": "任务已结束",
    "interrupted": "已中断，待重新处理或已由其他途径完成",
    "unknown": "任务状态待确认",
}


def project_agent_status(
    *,
    task_state: str,
    task_ref: str = "",
    source_readback: dict[str, Any] | None = None,
    delivery_status: str = "",
    delivery_current: bool = True,
) -> dict[str, Any]:
    task_state = task_state if task_state in TASK_LABELS else "unknown"
    source = source_readback or {}
    source_status = str(source.get("state") or "")
    evidence_ref = str(source.get("evidence_ref") or "")
    source_known = bool(evidence_ref) and source_status not in {
        "", "missing", "invalid_pointer", "unsupported", "unknown",
    }
    business_state = (
        "unverified" if source_status == "unverified"
        else "retained_by_user"
        if source_known
        and source.get("close_allowed") is True
        and source.get("close_basis") == "user_retained_attention"
        else "source_closed" if source_known and source.get("close_allowed") is True
        else "open" if source_known and source.get("close_allowed") is False
        else "unknown"
    )
    notification_state = delivery_status if delivery_current else "previous_round"
    notification_labels = {
        "sent": "通知已发送",
        "failed": "通知发送失败",
        "sending": "通知发送中",
        "readback_required": "通知送达待回读",
        "paused": "微信推送已暂停",
        "previous_round": "仅有此前通知记录",
    }
    return {
        "schema_version": "agent_attention.status_projection.v1",
        "task": {"state": task_state, "label": TASK_LABELS[task_state], "ref": task_ref},
        "business": {
            "state": business_state,
            "label": {
                "source_closed": "正式来源已关闭",
                "retained_by_user": "用户已转为保留关注",
                "open": "正式来源仍待处理",
                "unverified": "已结束（未实时核对）",
                "unknown": "待正式来源核对",
            }[business_state],
            "source_status": source_status,
            "evidence_ref": evidence_ref,
        },
        "delivery": {
            "state": notification_state if notification_state in notification_labels else "unknown",
            "label": notification_labels.get(notification_state, "暂无通知投递记录"),
        },
    }
