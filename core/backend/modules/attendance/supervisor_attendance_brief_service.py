from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import re
from typing import Any
from zoneinfo import ZoneInfo

from .attendance_policy import (
    AttendanceDepartment,
    display_attendance_department,
    get_attendance_policy,
    is_night_shift_attendance_employee,
)
from .erpnext_records import BUSINESS_TZ, _source_exported_at, list_records
from .owner import require_attendance_module_enabled

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
WORKING_ATTENDANCE_STATUSES = {"已上班", "迟到", "夜班后上班"}


@dataclass(frozen=True, slots=True)
class MorningAttendanceBriefResult:
    ready: bool
    text: str


def _clock_present(value: Any) -> bool:
    text_value = str(value or "").strip()
    return bool(text_value and text_value != "-")


def _clock_time(value: Any) -> time | None:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value or "").strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    return time(hour=hour, minute=minute) if hour <= 23 and minute <= 59 else None


def _row_has_after_shift_export(row: dict[str, Any], attendance_date_text: str) -> bool:
    shift_end = _clock_time(row.get("scheduled_end_time"))
    exported_at = _source_exported_at(row)
    if shift_end is None or exported_at is None:
        return False
    try:
        attendance_day = date.fromisoformat(attendance_date_text)
    except ValueError:
        return False
    return exported_at >= datetime.combine(attendance_day, shift_end, tzinfo=BUSINESS_TZ)


def _summarize_day_employees(rows: list[dict[str, Any]], latest_date_text: str) -> list[dict[str, Any]]:
    grouped: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()
    for row in rows:
        key = (
            str(row.get("employee_key") or ""),
            str(row.get("employee_name") or ""),
            str(row.get("department") or ""),
        )
        employee = grouped.setdefault(
            key,
            {
                "employee_name": row.get("employee_name") or "",
                "department": display_attendance_department(
                    str(row.get("employee_name") or ""),
                    str(row.get("department") or ""),
                ),
                "source_department": row.get("department") or "",
                "records_by_date": {},
            },
        )
        raw_day = row.get("attendance_date")
        day_text = raw_day.isoformat() if isinstance(raw_day, date) else str(raw_day or "")
        employee["records_by_date"][day_text] = row

    result: list[dict[str, Any]] = []
    for employee in grouped.values():
        records_by_date: dict[str, dict[str, Any]] = employee["records_by_date"]
        night_next_dates: set[str] = set()
        if is_night_shift_attendance_employee(
            str(employee.get("employee_name") or ""),
            str(employee.get("source_department") or ""),
        ):
            for current_date in sorted(records_by_date):
                row = records_by_date[current_date]
                next_date = (date.fromisoformat(current_date) + timedelta(days=1)).isoformat()
                next_row = records_by_date.get(next_date)
                if not next_row:
                    continue
                if (
                    _clock_present(row.get("check_in_time"))
                    and not _clock_present(row.get("check_out_time"))
                    and _row_has_after_shift_export(row, current_date)
                    and not _clock_present(next_row.get("check_in_time"))
                    and (_clock_present(next_row.get("check_out_time")) or next_date == latest_date_text)
                ):
                    night_next_dates.add(next_date)

        latest_row = records_by_date.get(latest_date_text)
        if latest_row is None:
            today_status, today_check_in_time, today_late_minutes = "无记录", "", 0
        else:
            today_has_morning = _clock_present(latest_row.get("check_in_time"))
            today_has_checkout = _clock_present(latest_row.get("check_out_time"))
            today_late_minutes = int(latest_row.get("morning_late_minutes") or 0)
            today_check_in_time = str(latest_row.get("check_in_time") or "")
            if latest_date_text in night_next_dates and not today_has_morning:
                today_status, today_check_in_time = "夜班后上班", "夜班延续"
            elif today_late_minutes > 0:
                today_status = "迟到"
            elif today_has_morning:
                today_status = "已上班"
            elif not today_has_morning and not today_has_checkout and "缺卡" in str(latest_row.get("attendance_result") or ""):
                today_status = "调休"
            else:
                today_status = "未上班打卡"

        result.append(
            {
                "employee_name": employee["employee_name"],
                "department": employee["department"],
                "today_check_in_time": today_check_in_time,
                "today_status": today_status,
                "today_late_minutes": today_late_minutes,
            }
        )
    return sorted(result, key=lambda item: (str(item["department"]), str(item["employee_name"])))


def _employee_name(item: dict[str, Any]) -> str:
    return str(item.get("employee_name") or "").strip()


def _names(items: list[dict[str, Any]]) -> str:
    return "、".join(name for item in items if (name := _employee_name(item)))


def _name_with_check_in(item: dict[str, Any]) -> str:
    name = _employee_name(item)
    check_in = str(item.get("today_check_in_time") or "").strip()
    if check_in and check_in != "夜班延续":
        return f"{name}（{check_in}）"
    return name


def _night_shift_departments() -> list[AttendanceDepartment]:
    return [rule for rule in get_attendance_policy().departments if rule.night_shift]


async def build_morning_attendance_brief_result(
    *,
    target_date: date | None = None,
) -> MorningAttendanceBriefResult:
    """Build the attendance note together with its formal-data readiness state."""

    require_attendance_module_enabled()
    actual_date = target_date or datetime.now(LOCAL_TZ).date()
    date_text = actual_date.strftime("%m月%d日")
    records = await list_records(actual_date - timedelta(days=1), actual_date)
    latest_date = max((str(row["attendance_date"]) for row in records if row.get("attendance_date")), default="")
    if latest_date != actual_date.isoformat():
        if latest_date:
            return MorningAttendanceBriefResult(
                ready=False,
                text=f"早上考勤｜{date_text}\n状态：今天考勤暂未导入，最新数据是 {latest_date}。",
            )
        return MorningAttendanceBriefResult(
            ready=False,
            text=f"早上考勤｜{date_text}\n状态：今天考勤暂未导入。",
        )

    employees = _summarize_day_employees(records, latest_date)
    if not employees:
        return MorningAttendanceBriefResult(
            ready=True,
            text=f"早上考勤｜{date_text}\n状态：今天考勤暂无有效员工记录。",
        )

    working = [
        item
        for item in employees
        if str(item.get("today_status") or "") in WORKING_ATTENDANCE_STATUSES
    ]
    not_working = [item for item in employees if item not in working]
    late = [item for item in working if int(item.get("today_late_minutes") or 0) > 0]
    night_shift = {
        rule.night_shift_label or f"{rule.name}夜班": [
            item
            for item in working
            if str(item.get("department") or "") == rule.name and str(item.get("today_status") or "") == "夜班后上班"
        ]
        for rule in _night_shift_departments()
    }

    lines = [
        f"早上考勤｜{date_text}",
        f"已上班：{len(working)} 人｜{_names(working) or '暂无姓名'}",
    ]
    if not_working:
        lines.append(f"未上班：{len(not_working)} 人｜{_names(not_working)}")
    if late:
        late_names = "、".join(_name_with_check_in(item) for item in late if _employee_name(item))
        lines.append(f"迟到：{len(late)} 人｜{late_names}")
    for label, items in night_shift.items():
        if items:
            lines.append(f"昨夜{label}：{_names(items)}。")
    return MorningAttendanceBriefResult(ready=True, text="\n".join(lines))


async def build_morning_attendance_brief(*, target_date: date | None = None) -> str:
    """Build the short post-morning-brief attendance note for the supervisor group."""

    result = await build_morning_attendance_brief_result(target_date=target_date)
    return result.text
