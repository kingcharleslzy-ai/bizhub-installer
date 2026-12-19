"""考勤报表和后台共用的一份“某段日子的考勤行”：原生考勤单，加上导入过的日子里在职却没有考勤单的人。

得力对没出结果又没打卡的人（多是休息日）给原结果“-”。这种不建原生考勤单：记成缺勤会弄错原生的出勤、缺勤统计。
老页面对这些人显示灰色“没打卡”，所以由这里补一行：原结果“-”、没打卡。考勤报表（桌面版考勤页）和后台
（大屏、早报、同步状态）都从这里拿，这条规矩只在这一处。

“那天在职”看员工主档：入职日期不晚于那天，没有离职日期或离职日期不早于那天，且状态不是“离职”（没填离职日期时）。
“那天导入过”看考勤日批次便笺：那天有一份导入，就按那天最新一份导入补。
计划上下班从原生班次主档读（shift_start、shift_end，“HH:MM”）；没有原生班次的（免考勤这类）为空，原文看“原班次”栏。
补出来的那一行班次空着（原生班次、原班次都不填）：补格没有当天的班次依据，借这个人别天的班次会是一条错信息
（总管 11-24）。和老页的差别只剩老页月历下“班次 免考勤”那句，记在换上后待改清单。
"""

from datetime import timedelta

import frappe
from frappe.utils import getdate

ATTENDANCE_ROW_FIELDS = [
    "name", "employee", "employee_name", "department", "attendance_date", "status", "in_time", "out_time",
    "working_hours", "shift", "leave_type", "creation", "bizhub_source_key", "bizhub_attendance_identity",
    "bizhub_attendance_batch", "bizhub_attendance_imported_at", "bizhub_department", "bizhub_shift_name",
    "bizhub_attendance_result", "bizhub_morning_late_minutes", "bizhub_late_minutes", "bizhub_early_leave_minutes",
    "bizhub_leave_hours", "bizhub_leave_type",
]
# 补行时照这个人最近一张考勤单带上原标识、原部门、原班次；往前最多看这么多天。
_PROFILE_LOOKBACK_DAYS = 31
_MAX_RANGE_DAYS = 400


def _clock(value):
    """班次主档的时间（timedelta 或“8:00:00”）→“08:00”。"""
    if value is None:
        return None
    if isinstance(value, timedelta):
        minutes = int(value.total_seconds()) // 60
        return f"{minutes // 60:02d}:{minutes % 60:02d}"
    hours, minutes = str(value).split(":")[:2]
    return f"{int(hours):02d}:{int(minutes):02d}"


def _employed(employee, day):
    joined = employee.get("date_of_joining")
    relieved = employee.get("relieving_date")
    if joined and getdate(joined) > day:
        return False
    if relieved:
        return getdate(relieved) >= day
    return employee.get("status") != "Left"


@frappe.whitelist()
def attendance_rows(from_date, to_date):
    first, last = getdate(from_date), getdate(to_date)
    if last < first or (last - first).days > _MAX_RANGE_DAYS:
        frappe.throw("考勤范围无效")
    native = frappe.get_list(
        "Attendance", fields=ATTENDANCE_ROW_FIELDS, page_length=0,
        filters={"attendance_date": ["between", [first - timedelta(days=_PROFILE_LOOKBACK_DAYS), last]], "docstatus": 1},
        order_by="attendance_date asc, employee_name asc, modified desc, name asc",
    )
    employees = {row.name: row for row in frappe.get_list("Employee", page_length=0, fields=[
        "name", "employee_name", "employee_number", "attendance_device_id", "department",
        "date_of_joining", "relieving_date", "status",
    ])}
    shift_times = {row.name: (_clock(row.start_time), _clock(row.end_time)) for row in frappe.get_list(
        "Shift Type", page_length=0, fields=["name", "start_time", "end_time"])}
    latest_batch = {}
    for batch in frappe.get_list(
        "Note", filters={"bizhub_attendance_date": ["between", [first, last]]}, page_length=0,
        fields=["bizhub_attendance_date", "bizhub_attendance_source_sha256", "bizhub_attendance_source_time"],
        order_by="bizhub_attendance_source_time desc, creation desc, name asc",
    ):
        latest_batch.setdefault(getdate(batch.bizhub_attendance_date), batch)

    profile, recorded, rows = {}, set(), []
    for row in native:
        profile[row.employee] = row  # 按日期升序，最后留下的是最近一张
        day = getdate(row.attendance_date)
        if day >= first:
            recorded.add((row.employee, day))
            rows.append(dict(row))
    for day, batch in sorted(latest_batch.items()):
        for name, employee in employees.items():
            if (name, day) in recorded or not _employed(employee, day):
                continue
            known = profile.get(name) or {}
            rows.append({
                **dict.fromkeys(ATTENDANCE_ROW_FIELDS), "employee": name,
                "employee_name": employee.employee_name, "department": employee.department,
                "attendance_date": day, "bizhub_attendance_result": "-",
                "bizhub_attendance_identity": known.get("bizhub_attendance_identity")
                or employee.attendance_device_id or employee.employee_number,
                "bizhub_department": known.get("bizhub_department"),
                "bizhub_attendance_batch": batch.bizhub_attendance_source_sha256,
                "bizhub_attendance_imported_at": batch.bizhub_attendance_source_time,
            })
    for row in rows:
        employee = employees.get(row["employee"])
        row["employee_no"] = employee.employee_number if employee else None
        row["shift_start"], row["shift_end"] = shift_times.get(row.get("shift"), (None, None))
        row["attendance_date"] = str(row["attendance_date"])
    rows.sort(key=lambda row: (row["attendance_date"], row.get("employee_name") or ""))
    return rows
