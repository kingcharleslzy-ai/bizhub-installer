"""正式站每日体检：Frappe 自带错误日志（Error Log）最近一天按报错原因归并，加上开着的待办数和最近一天新建的待办数。

只读，值班台每天 9 点后那件“每日体检”待办读它（总管 11-26 定，接替运维每天 09:03 人看的两项）：
- 只回每类报错的件数、最早和最晚时刻、截短的一句报错，不回整段报错堆栈、不回请求内容（里面可能带钥匙或个人信息）；
- 每类带“近 14 天第一次出现”的时刻，最近一天才第一次出现的是新原因，同一原因连续几天出现只算一次；
- 读用值班台账号（原来那把钥匙），错误日志的只读权限经站点“角色权限管理”给“BizHub 值班台”角色。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from backend.config import settings

FACT_ID = "erpnext_daily_health"
EVENT_KIND = "erpnext_daily_health"
_LOOKBACK_DAYS = 14
_LINE_LIMIT = 160
_START_HOUR = 9


def _local_now() -> datetime:
    return datetime.now(ZoneInfo(settings.business_timezone)).replace(tzinfo=None)


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _headline(error: Any) -> str:
    """报错里最能说明原因的那一句（堆栈最后一行的异常），截短；不带堆栈和请求内容。"""
    lines = [line.strip() for line in str(error or "").splitlines() if line.strip()]
    return (lines[-1] if lines else "")[:_LINE_LIMIT]


async def read_erpnext_daily_health(db, **params) -> dict[str, Any]:
    from backend.modules.platform.agent_attention.public import fact_payload
    from backend.modules.platform.operations.erpnext_client import ErpClient, LedgerError, LedgerUnavailable

    if params:
        raise ValueError("erpnext_daily_health takes no parameters")
    now = _local_now()
    since, lookback = now - timedelta(days=1), now - timedelta(days=_LOOKBACK_DAYS)
    try:
        erp = ErpClient.from_settings()
        try:
            recent = await erp.list("Error Log", fields=["method", "creation", "error"],
                                    filters=[["creation", ">=", _stamp(since)]], order_by="creation asc", live=True)
            causes = sorted({str(row.get("method") or "") for row in recent})
            history = await erp.list("Error Log", fields=["method", "creation"],
                                     filters=[["creation", ">=", _stamp(lookback)], ["method", "in", causes]],
                                     order_by="creation asc", live=True) if causes else []
            open_todos = await erp.read_method("frappe.client.get_count", doctype="ToDo",
                                               filters=[["status", "=", "Open"]])
            new_todos = await erp.read_method("frappe.client.get_count", doctype="ToDo",
                                              filters=[["creation", ">=", _stamp(since)]])
        finally:
            await erp.close()
    except (LedgerError, LedgerUnavailable) as exc:
        return fact_payload(tool=FACT_ID, params={}, status="unavailable", message=str(exc)[:300])
    first_seen: dict[str, str] = {}
    for row in history:
        first_seen.setdefault(str(row.get("method") or ""), str(row.get("creation") or ""))
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in recent:
        groups[str(row.get("method") or "")].append(row)
    since_text = _stamp(since)
    items = []
    for cause, rows in groups.items():
        first = first_seen.get(cause) or str(rows[0].get("creation") or "")
        items.append({"cause": cause[:_LINE_LIMIT] or "（没写原因）", "count": len(rows),
                      "first_at": str(rows[0].get("creation") or ""), "last_at": str(rows[-1].get("creation") or ""),
                      "headline": _headline(rows[-1].get("error")),
                      "first_seen_in_14_days": first, "new_today": first >= since_text})
    items.sort(key=lambda item: (-item["count"], item["cause"]))
    return fact_payload(
        tool=FACT_ID, params={}, status="ok", rows=items, sources=["ERPNext Error Log", "ERPNext ToDo"],
        summary={"window": {"from": since_text, "to": _stamp(now)}, "error_total": len(recent),
                 "error_cause_count": len(items), "new_causes": [item["cause"] for item in items if item["new_today"]],
                 "todos": {"open": open_todos, "created_last_day": new_todos}},
        data_as_of=_stamp(now))


def duty_desk_source(registry: Any, *, include_recent_closed: bool, cutoff: str, recent_minutes: int) -> dict[str, Any]:
    """值班台每天一件“每日体检”：本地时间 9 点后出现，当天有效；过了那天自动收尾。"""
    async def read_events():
        now = _local_now()
        if now.hour < _START_HOUR:
            return []
        day = now.date().isoformat()
        key = f"erpnext-daily:{day}"
        return [{"event_kind": EVENT_KIND, "event_key": key, "object_id": int(now.strftime("%Y%m%d")),
                 "source_id": None, "scope": "正式站", "subject": "每日体检：错误日志和待办数", "status": "active",
                 "occurred_at": f"{day} {_START_HOUR:02d}:00:00", "fingerprint": day, "incident_key": f"incident:{key}"}]

    async def live_state(event):
        return "active" if str(event["object_id"]) == _local_now().strftime("%Y%m%d") else "inactive"

    return {"read_events": read_events, "live_state": {EVENT_KIND: live_state}}
