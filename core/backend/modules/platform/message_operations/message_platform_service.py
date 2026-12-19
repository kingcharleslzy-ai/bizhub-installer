"""消息平台：微信群与邮件两个来源合成一张任务列表和一份摘要。

合并、状态口径、排序、失败事件和计数与企业无关，在这里。企业经来源工作台
策略交出自己的部分：邮件渠道（列表、计数、待处理投影、同步情况、分类名，
``message_mail_channel``）和列表标题的人话句（``message_title_sentence``）。
没有邮件渠道的企业只看微信。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from collections import Counter
from types import SimpleNamespace
from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import acting_agent, business_aware
from .duty_todo_store import _ledger
from backend.modules.platform.agent_attention.public import (
    require_dashboard_snapshot_row,
    read_work_queue,
    snapshot_is_stale,
)
from backend.modules.platform.agent_runtime.public import (
    build_mail_status_projection,
    build_message_platform_summary_projection,
)
from backend.modules.platform.source_ingress.public import (
    AGENT_IMAGE_READ_HUMAN_TEXT,
    AGENT_IMAGE_READ_TEXT,
    count_workbench_messages_by_group,
    message_store,
    workbench_policy,
)
from backend.timeutils import utc_now

# 消息摘要快照的键：企业把 get_message_platform_summary 放进自己的快照清单。
MESSAGE_SUMMARY_SNAPSHOT_KEY = "message_platform_summary"

SUPPORTED_CHANNELS = {"all", "wechat", "mail"}
# active = 全部但不含无新业务的来源；ignored = 只看无新业务；reply_required = 待回复（读邮件 Owner 的同一份名单）。
# 邮件独有的状态（已确认/已入账/已跳过/已排除/待阅读提示）原样交给邮件 Owner，微信没有这些状态。
MAIL_ONLY_STATUSES = {"agent_processed", "approved", "applied", "skipped", "rejected"}
SUPPORTED_STATUSES = {"pending", "done", "all", "needs_review", "notice", "failed", "active", "ignored", "reply_required", *MAIL_ONLY_STATUSES}

MAIL_STATUS_BY_PLATFORM_STATUS = {
    "pending": "pending",
    "done": "done",
    "all": "all",
    "needs_review": "needs_review",
    "notice": "agent_processed",
    "failed": "failed",
    "active": "all",
    **{status: status for status in MAIL_ONLY_STATUSES},
}

# 大屏只数群消息这三种（读完没有看往来记录自带状态，不在这里另算）。
WECHAT_STATUS_BY_PLATFORM_STATUS = {
    "pending": "pending",
    "needs_review": "review_pending",
    "failed": "machine_failed",
}

def _normalize_status(status: str | None) -> str:
    value = str(status or "pending").strip().lower()
    if value not in SUPPORTED_STATUSES:
        raise ValueError(f"unsupported message platform status: {status}")
    return value


_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _latest_datetime(values: list[Any]) -> Any:
    candidates = [value for value in values if value is not None]
    if not candidates:
        return None
    return max(candidates)


async def _active_wechat_failures(
    db: AsyncSession | None = None, *, limit: int | None = None, group_name: str | None = None,
) -> list[SimpleNamespace]:
    with acting_agent(None):
        erp = _ledger()
    try:
        failures = await erp.private_note_state("bizhub:wechat-ui-failures", "微信界面故障")
    finally:
        await erp.close()
    cutoff = utc_now() - timedelta(hours=24)
    rows = []
    for row in failures.values():
        created = datetime.fromisoformat(row["created_at"])
        if created >= cutoff and row["final_status"] != "recovered" and (not group_name or row["target_chat"] == group_name):
            rows.append(SimpleNamespace(**{**row, "created_at": created}))
    return sorted(rows, key=lambda row: (row.created_at, row.id), reverse=True)[:limit]


async def _active_wechat_failure_counts_by_group(db: AsyncSession | None = None) -> dict[str, int]:
    return dict(Counter(row.target_chat for row in await _active_wechat_failures(db) if row.target_chat))


async def _wechat_totals_by_group(
    db: AsyncSession,
    status: str,
    *,
    group_name: str | None = None,
) -> dict[str, int]:
    """Return the workbench total per group for one platform status.

    One grouped count per status, read from the same predicate the workbench
    shell owns.
    """

    platform_status = _normalize_status(status)
    workbench_status = WECHAT_STATUS_BY_PLATFORM_STATUS.get(platform_status)
    workbench_group_names = workbench_policy().groups
    groups = [
        current_group
        for current_group in ([group_name] if group_name else list(workbench_group_names))
        if current_group in workbench_group_names
    ]
    if workbench_status is None:
        return {current_group: 0 for current_group in groups}
    return await count_workbench_messages_by_group(
        db,
        status=workbench_status,
        group_names=groups,
    )


async def _wechat_total(db: AsyncSession, status: str, *, group_name: str | None = None) -> int:
    totals = await _wechat_totals_by_group(db, status, group_name=group_name)
    return sum(totals.values())


def _mail_channel():
    return workbench_policy().message_mail_channel


async def _mail_total(db: AsyncSession, status: str) -> int:
    """Mail conversation count through the mail Owner's counting entry.

    Open statuses collapse threads, so the total matches the workbench list
    totals it replaces without loading any full mail rows.
    """

    channel = _mail_channel()
    if channel is None:
        return 0
    return await channel.count_conversations(
        db,
        status=MAIL_STATUS_BY_PLATFORM_STATUS[_normalize_status(status)],
    )


async def _mail_pending_summary(db: AsyncSession) -> dict[str, int]:
    """The single pending projection the summaries reuse for mail counts.

    One owner read returns the pending conversation total and the
    reply_required / requires_user_action conversation counts, replacing the
    previous three full pending list reads per summary request.
    """

    channel = _mail_channel()
    if channel is None:
        return {"total": 0, "reply_required": 0, "reply_required_ids": [], "action": 0}
    return await channel.pending_summary(db)


async def _mail_sync_summary(db: AsyncSession) -> dict[str, Any]:
    channel = _mail_channel()
    if channel is None:
        return {}
    duty_queue = await read_work_queue(db, allowed_modules=frozenset({"mail"}), limit=0)
    return {
        **await channel.sync_summary(db),
        # 大屏“邮件待读”＝值班台清单里还开着的邮件行数（待审、待回复），与值班台同一份清单，不另算；
        # “要你处理”只认值班台在问的，邮件行不再按那个类别数。
        "action_count": (duty_queue.get("counts") or {}).get("review"),
    }


# 消息平台异常规则：(类型, 中文名, 类, 类中文名, 对象, 默认通知等级[, 怎样算解决])。
MESSAGE_PLATFORM_RULE_ROWS = (
    ("message_platform_failed", "消息处理失败", "", "", "消息", "urgent_attention", "消息重新处理成功后自动结束。"),
    ("message_platform_needs_review", "消息待人工审核", "", "", "消息", "dashboard_only", "审核完成后自动结束。"),
    ("message_platform_reply_required", "邮件待回复客户", "", "", "邮件", "dashboard_only", "回复客户后自动结束。"),
    ("message_platform_unbound_group", "群消息还没接上处理程序", "", "", "群", "urgent_attention"),
)




async def _wechat_latest_message_times(groups: list[str]) -> dict[str, Any]:
    """每个群最新一条消息的时间：向 ERPNext 往来记录按时间倒序只取一条（消息时间，缺了用采集时刻）。

    消息时间是北京时间、不带时区，出接口带上时区（大屏把不带时区的当世界时，12-08 曾多显示 8 小时，#3880）。
    """

    latest: dict[str, Any] = {}
    for group_name in groups:
        rows = await message_store.list_messages(groups=[group_name], newest_first=True, limit=1)
        latest[group_name] = business_aware(_latest_datetime([message.occurred_at for message in rows]))
    return latest


async def get_message_platform_summary(db: AsyncSession) -> dict[str, Any]:
    # 只算有人读的（12-06，#3693）：这份快照只有大屏在读，读的是待处理、失败、待确认、邮件同步和各群最新消息时间。
    # 原来还算“已处理”条数（每次把四个群全部历史消息连同每条的读单摘要整读一遍）、近 21 天各群结构健康和
    # 闭环质量（各再整读 21 天的消息、摘要和读单批次），一次约 36 秒，算完没人看。这三样已拿掉。
    wechat_pending_by_group = await _wechat_totals_by_group(db, "pending")
    wechat_failed_by_group = await _wechat_totals_by_group(db, "failed")
    wechat_pending = sum(wechat_pending_by_group.values())
    wechat_failed_messages = sum(wechat_failed_by_group.values())
    wechat_needs_review = await _wechat_total(db, "needs_review")
    wechat_failure_events_by_group = await _active_wechat_failure_counts_by_group(db)
    wechat_failure_events = sum(wechat_failure_events_by_group.values())

    mail_pending_summary = await _mail_pending_summary(db)
    mail_pending = mail_pending_summary["total"]
    mail_reply_required = mail_pending_summary["reply_required"]
    mail_action_count = mail_pending_summary["action"]
    mail_failed = await _mail_total(db, "failed")
    mail_notice = await _mail_total(db, "notice")
    mail_needs_review = await _mail_total(db, "needs_review")
    groups = list(workbench_policy().groups)
    latest_by_group = await _wechat_latest_message_times(groups)
    wechat_groups: list[dict[str, Any]] = []
    for group_name in groups:
        group_failure_events = wechat_failure_events_by_group.get(group_name, 0)
        wechat_groups.append(
            {
                "group_name": group_name,
                "pending_count": wechat_pending_by_group.get(group_name, 0) + group_failure_events,
                "failed_count": wechat_failed_by_group.get(group_name, 0) + group_failure_events,
                "latest_message_at": latest_by_group.get(group_name),
            }
        )
    wechat_latest_message_at = _latest_datetime([item.get("latest_message_at") for item in wechat_groups])
    mail_sync = await _mail_sync_summary(db)
    canonical_projection = build_message_platform_summary_projection(
        wechat_counts={
            "pending": wechat_pending,
            "failed": wechat_failed_messages,
            "needs_review": wechat_needs_review,
        },
        mail_counts={
            "pending": mail_pending,
            "failed": mail_failed,
            "notice": mail_notice,
            "needs_review": mail_needs_review,
        },
        wechat_failure_events=wechat_failure_events,
        mail_reply_required=mail_reply_required,
    )

    return {
        "pending_total": wechat_pending + wechat_failure_events + mail_pending,
        "action_total": wechat_pending + wechat_failure_events + mail_action_count,
        "mail_availability": {"available": _mail_channel() is not None,
                              "reason": None if _mail_channel() is not None else "本企业没有邮件功能"},
        "failed_total": wechat_failed_messages + wechat_failure_events + mail_failed,
        "notice_total": mail_notice,
        "needs_review_total": wechat_needs_review + mail_needs_review,
        "reply_required_total": mail_reply_required,
        "pending_by_channel": {
            "wechat": wechat_pending + wechat_failure_events,
            "mail": mail_pending,
        },
        "action_by_channel": {
            "wechat": wechat_pending + wechat_failure_events,
            "mail": mail_action_count,
        },
        "failed_by_channel": {
            "wechat": wechat_failed_messages + wechat_failure_events,
            "mail": mail_failed,
        },
        "notice_by_channel": {
            "wechat": 0,
            "mail": mail_notice,
        },
        "needs_review_by_channel": {
            "wechat": wechat_needs_review,
            "mail": mail_needs_review,
        },
        "reply_required_by_channel": {
            "wechat": 0,
            "mail": mail_reply_required,
        },
        "pending_breakdown": {
            "wechat": {
                "needs_review": wechat_needs_review,
                "failed": wechat_failed_messages + wechat_failure_events,
            },
            "mail": {
                "needs_review": mail_needs_review,
                "notice": mail_notice,
                "failed": mail_failed,
                "reply_required": mail_reply_required,
            },
            "total": {
                "needs_review": wechat_needs_review + mail_needs_review,
                "notice": mail_notice,
                "failed": wechat_failed_messages + wechat_failure_events + mail_failed,
                "reply_required": mail_reply_required,
            },
        },
        "wechat_groups": wechat_groups,
        "wechat_latest_message_at": wechat_latest_message_at,
        "mail_sync": mail_sync,
        "canonical_projection": canonical_projection,
    }


def _json_default(value: Any) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def compute_message_summary_snapshot(session: AsyncSession) -> str:
    """消息摘要快照的计算：企业把它以 ``MESSAGE_SUMMARY_SNAPSHOT_KEY`` 放进快照清单。"""

    return json.dumps(await get_message_platform_summary(session), ensure_ascii=False, default=_json_default)


async def read_message_platform_summary() -> dict[str, Any]:
    """消息平台摘要读取：只读后台快照（标注生成时间/stale）；还没算出来回“正在算”，不在网页进程里现算。"""

    row = await require_dashboard_snapshot_row(None, MESSAGE_SUMMARY_SNAPSHOT_KEY, label="消息平台汇总")
    payload = json.loads(row.payload_json)
    payload["summary_generated_at"] = row.generated_at.isoformat() if row.generated_at else None
    payload["summary_stale"] = snapshot_is_stale(row)
    return payload
