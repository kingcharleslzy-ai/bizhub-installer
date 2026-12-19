"""得力考勤 external-sync source provider.

The source declares its schedule and reports run facts (last success, real
failures); lateness and "需人工" are judged once by the platform
``_source_status``.
"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.operations.public import (
    ExternalSyncContext,
    ExternalSyncContribution,
    ExternalSyncSource,
    SyncSchedule,
    _parse_datetime,
    _safe_int,
    _source_status,
)

# 正式机 bizhub-deli-attendance-sync.timer 08:20 导昨日终版、18:00 导当日终版，每次都新建一个导入批次。
DELI_ATTENDANCE_SCHEDULE = SyncSchedule(
    label="08:20 昨日终版；18:00 当日终版",
    times=(time(8, 20), time(18, 0)),
    grace_minutes=30,
)
_HUMAN_ACTION = "检查正式机 bizhub-deli-attendance-sync 定时任务、内网浏览器里的得力登录和外部导出目录"


async def _deli_attendance_status(db: AsyncSession, now: datetime) -> dict[str, Any]:
    links = {
        "business_page": "/attendance",
        "contract": "docs/current-contracts/attendance.md",
        "runbook": "docs/current-contracts/attendance.md#正式机定时与专用浏览器",
    }
    from .erpnext_records import list_batches

    batches = await list_batches()
    batch_count = len(batches)
    latest_success = max((row["imported_at"] for row in batches), default=None)
    latest_day = max((row["attendance_date"] for row in batches), default=None)
    last_success_at = _parse_datetime(latest_success)
    if latest_day is not None and not isinstance(latest_day, date):
        latest_day = date.fromisoformat(str(latest_day))
    return _source_status(
        now=now,
        source_key="deli_attendance",
        display_name="得力考勤",
        ok=True,
        status="ok",
        severity="ok",
        stage="import",
        checked_at=now,
        last_success_at=last_success_at,
        last_data_at=last_success_at,
        schedule=DELI_ATTENDANCE_SCHEDULE,
        error_code=None,
        error_message_zh=None,
        human_action_zh=_HUMAN_ACTION,
        hard_failure=False,
        counts={
            "import_batches": _safe_int(batch_count),
            "latest_attendance_date": latest_day.isoformat() if latest_day else None,
        },
        links=links,
    )


async def _deli_attendance_source_status(context: ExternalSyncContext) -> dict[str, Any]:
    return await _deli_attendance_status(context.db, context.now)


def external_sync_contribution() -> ExternalSyncContribution:
    return ExternalSyncContribution(
        module_id="attendance",
        sources=(
            ExternalSyncSource(
                key="deli_attendance",
                order=20,
                status=_deli_attendance_source_status,
                coverage_name="考勤同步",
            ),
        ),
    )
