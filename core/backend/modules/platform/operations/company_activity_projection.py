"""公司动态的后台唯一入口：大屏（控制室快照、AI 工作量）、总监简报、动态接口和企业数据工具都经这里。

算法只在账本报表 Company Activity 里（通用扩展包 ``bizhub_erp.company_activity``＋企业钩子），
这里只用服务账号调 ``frappe.desk.query_report.run``，按本人的模块读授权筛行、分“当天/补记”、分页截断，
返回结构和原来一样。为什么：页面取数合同（所有者 12-12，#4271）——页面、大屏、总管读同一份数，
算法不在后台另写一份。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.agent_attention.public import allowed_read_modules, runtime_modules
from backend.routers.auth import current_management_permissions

LOCAL_ZONE = ZoneInfo("Asia/Shanghai")

# 统一更正入口新建的单据（如盘点更正单）在来源栏写这个值：它更正的是以前记错的账，不是记账那天发生的业务。
# 为什么要有：12-07 更正搬迁旧账建的贵金属盘点单按记账日进了“今天”，被当成当天真盘点（所有者 12-07：
# “那明明是我们修复 bug 又没真的盘点，你应该记到补记里才对吧”）。公司动态报表据此把它放进“补记”。
CORRECTION_SOURCE = "unified_correction"

REPORT_NAME = "Company Activity"
# 报表一次最多读 31 天（报表里 MAX_DAYS 同一个数）。
MAX_DAYS = 31
# 通用版三类单据动态归哪个模块、本人有哪个读权限就能看（企业版的模块名由报表钩子给，模块读授权照 Host 授权）。
_NATIVE_GRANTS = {"inventory": "inventory.read", "sales": "sales.read", "procurement": "procurement.read"}
# 报表为页面平铺出来的栏，原来的返回里没有，回给调用方前去掉。
_REPORT_ONLY = ("late", "period", "party", "tags", "version", "document")


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


async def read_today_company_plans(db, *, business_date: date, limit: int = 6):
    """旧 SQLite 单据计划表已封存停用。"""
    _ = (db, business_date, limit)
    return {"items": [], "total": None, "status": "unknown", "error": "legacy_plans_unavailable"}


async def _run_report(filters: dict[str, Any]) -> dict[str, Any]:
    from .erpnext_client import ErpClient

    erp = ErpClient.from_settings()
    try:
        return await erp.call("frappe.desk.query_report.run", live=True, report_name=REPORT_NAME,
                              filters=filters) or {}
    finally:
        await erp.close()


def _allowed_modules(scope_modules: frozenset[str] | None) -> frozenset[str] | None:
    """``scope_modules`` 给后台快照用显式授权范围读；请求不传，按本人的 Host 授权读。"""
    if scope_modules is not None:
        return scope_modules
    allowed = allowed_read_modules()
    if allowed is not None:
        permissions = current_management_permissions()
        enabled = runtime_modules()
        allowed |= frozenset(module for module, grant in _NATIVE_GRANTS.items()
                             if module in enabled and grant in permissions)
    return allowed


async def read_company_activity(db: AsyncSession, *, start_date: date | None = None,
        end_date: date | None = None, business_date: date | None = None,
        offset: int = 0, limit: int = 60, now: datetime | None = None, activity_ref: str | None = None,
        date_basis: str = "recorded_at", scope_modules: frozenset[str] | None = None) -> dict[str, Any]:
    _ = db
    current = now or datetime.now(timezone.utc)
    if date_basis not in {"recorded_at", "business_date"}:
        raise ValueError("invalid activity date basis")
    if activity_ref and start_date is None and end_date is None:
        # 按编号找某一条是认身份，不是看某天的动态。
        date_basis = "recorded_at"
    first = start_date or current.astimezone(LOCAL_ZONE).date()
    last = end_date or first
    if last < first or (last - first).days >= MAX_DAYS or offset < 0 or not 1 <= limit <= 200:
        raise ValueError(f"activity range or pagination is invalid (at most {MAX_DAYS} days)")
    allowed = _allowed_modules(scope_modules)
    filters = {"from_date": first.isoformat(), "to_date": last.isoformat()}
    if activity_ref:
        filters["activity_ref"] = activity_ref
    elif date_basis == "recorded_at":
        filters["date_basis"] = "recorded_at"
    error = None
    try:
        report = await _run_report(filters)
        rows = [row for row in report.get("result") or [] if isinstance(row, dict) and row.get("activity_ref")]
        if report.get("message"):
            error = "partial"
    except Exception as exc:  # noqa: BLE001 - 读不到报一处没读全，不拖垮大屏和简报
        rows, error = [], type(exc).__name__
    if allowed is not None:
        rows = [row for row in rows if row.get("module") in allowed]
    if business_date:
        rows = [row for row in rows if row.get("business_date") == business_date.isoformat()]
    regular = [{key: value for key, value in row.items() if key not in _REPORT_ONLY} for row in rows if not row.get("late")]
    late = [{key: value for key, value in row.items() if key not in _REPORT_ONLY} for row in rows if row.get("late")]
    known_total = len(regular) + len(late)
    complete = error is None
    calendar = {}
    if date_basis == "business_date" and not activity_ref:
        days = sorted({item["business_date"] for item in late})
        calendar = {"display_total": len(regular), "late_entries": {
            "total": len(late), "items": late,
            "business_date_from": days[0] if days else None, "business_date_to": days[-1] if days else None}}
        page, truncated = regular, len(regular) > offset + limit
    else:
        page, truncated = regular + late, known_total > offset + limit
    return {"schema_version": "company_activity.v1", "generated_at": _iso(current), "data_as_of": _iso(current),
        "scope": {"start_date": first.isoformat(), "end_date": last.isoformat(), "timezone": "Asia/Shanghai",
                  "date_basis": date_basis, "business_date": business_date.isoformat() if business_date else None,
                  "offset": offset, "limit": limit,
                  "allowed_modules": sorted(allowed) if allowed is not None else "trusted_internal",
                  "activity_ref": activity_ref},
        "lookup": {"ref": activity_ref, "status": "found" if rows else "unknown" if error else "not_found"} if activity_ref else None,
        "items": page[offset:offset + limit], "total": known_total if complete else None,
        "known_total": known_total, "truncated": truncated,
        "completeness": {"company_activity_report": {"status": "ok" if complete else "unknown",
                                                     "count": known_total if complete else None, "error": error}},
        "coverage_complete": False, "limitations": [], **calendar}
