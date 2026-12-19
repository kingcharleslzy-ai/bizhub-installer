"""Publish Deli imports through the Attendance Owner and the common ledger."""

import base64
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import re
from typing import Any

from backend.kernel.runtime.public import business_iso
from backend.modules.platform.operations.public import ErpClient, LedgerError

from .contracts import AttendanceImportPlanItem
from .owner import AttendanceOwnerError

BUSINESS_TZ = timezone(timedelta(hours=8))
DELI_EXPORT_STAMP_RE = re.compile(r"-(\d{8})-(\d{6})(?:\.[^.]+)?$")


def _source_exported_at(row: dict[str, Any]) -> datetime | None:
    source_file_path = str(row.get("source_file_path") or "")
    filename = source_file_path.rsplit("/", 1)[-1]
    match = DELI_EXPORT_STAMP_RE.search(filename)
    if match:
        date_part, time_part = match.groups()
        return datetime(
            int(date_part[:4]),
            int(date_part[4:6]),
            int(date_part[6:8]),
            int(time_part[:2]),
            int(time_part[2:4]),
            int(time_part[4:6]),
            tzinfo=BUSINESS_TZ,
        )
    imported_at = str(row.get("imported_at") or "").strip()
    if not imported_at:
        return None
    try:
        parsed = datetime.fromisoformat(imported_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(BUSINESS_TZ)


def _action(doctype, key, **doc):
    return {"op": "office_sync", "doctype": doctype, "ref": key, "doc": {"bizhub_source_key": key, **doc}}


def _punch(day, clock):
    if not clock or clock == "-":
        return None
    try:
        return datetime.fromisoformat(f"{day}T{clock}").isoformat(sep=" ", timespec="seconds")
    except ValueError:
        return None


async def import_erpnext(preview, *, apply):
    candidates = [item.candidate for item in preview.items]
    summary = {"apply": apply, "target": "ERPNext", "files": [], "readback": [],
               "inserted": {"batches": 0, "records": 0}}
    if not candidates:
        return summary
    client = ErpClient.from_settings()
    employees = await client.list("Employee", fields=["name", "employee_number", "attendance_device_id",
                                                       "employee_name", "company"], filters=[["status", "=", "Active"]])
    for candidate in candidates:
        filename = Path(candidate.source_file_path)
        original = filename.read_bytes()
        if sha256(original).hexdigest() != candidate.source_file_sha256:
            raise AttendanceOwnerError("attendance_preview_source_changed", "考勤原件已变化，请重新导入")
        source = candidate.source_file_sha256
        exported = _source_exported_at({"source_file_path": str(filename)})
        if exported is None:
            exported = datetime.fromtimestamp(filename.stat().st_mtime, BUSINESS_TZ)
        stamp = exported.astimezone(timezone.utc).replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")
        batch = _action("Note", f"attendance-batch:deli:{source}",
                        title=f"得力考勤导入 {candidate.attendance_date}", public=1,
                        content=f"{candidate.row_count} 条考勤原记录",
                        bizhub_attendance_date=candidate.attendance_date, bizhub_attendance_row_count=candidate.row_count,
                        bizhub_attendance_source_time=stamp, bizhub_attendance_source_sha256=source)
        batch["attachments"] = ["xlsx"]
        actions = [batch]
        seen_punches = set()
        for row in candidate.records:
            matches = [employee for employee in employees if (
                row.employee_no and row.employee_no in (employee.get("attendance_device_id"), employee.get("employee_number"))
                or not row.employee_no and employee.get("employee_name") == row.employee_name
            )]
            if len(matches) != 1:
                raise AttendanceOwnerError("attendance_employee_unresolved", f"员工主档无法唯一核对：{row.employee_name}")
            employee = matches[0]
            start, end = (_punch(row.attendance_date, clock) for clock in (row.check_in_time, row.check_out_time))
            identity = f"{employee['name']}:{row.attendance_date}"
            action = _action("Attendance", f"attendance:deli:{identity}", employee=employee["name"],
                             company=employee["company"], attendance_date=row.attendance_date,
                             naming_series="HR-ATT-.YYYY.-", working_hours=row.pay_hours,
                             in_time=start, out_time=end, late_entry=int(row.late_minutes > 0),
                             early_exit=int(row.early_leave_minutes > 0), bizhub_attendance_result=row.attendance_result,
                             bizhub_department=row.department, bizhub_shift_name=row.shift_name,
                             bizhub_attendance_identity=row.employee_no or row.employee_key,
                             bizhub_morning_late_minutes=row.morning_late_minutes, bizhub_late_minutes=row.late_minutes,
                             bizhub_early_leave_minutes=row.early_leave_minutes, bizhub_leave_hours=row.leave_hours,
                             bizhub_leave_type=row.leave_type, bizhub_attendance_batch=source,
                             bizhub_attendance_imported_at=stamp)
            action["attendance_source"] = True
            # 原生班次栏由扩展包按原班次和计划上下班认（bizhub_erp.office_records.deli_shift，搬迁共用），缺了就建班次主档。
            action["deli_shift"] = [row.shift_name, row.scheduled_start_time, row.scheduled_end_time]
            actions.append(action)
            for direction, moment in (("IN", start), ("OUT", end)):
                checkin = f"checkin:deli:{employee['name']}:{moment}:{direction}"
                if moment and checkin not in seen_punches:
                    seen_punches.add(checkin)
                    actions.append(_action("Employee Checkin", checkin, employee=employee["name"], time=moment,
                                           log_type=direction, skip_auto_attendance=1))
        files = {"xlsx": {"file_name": filename.name, "content": base64.b64encode(original).decode()}}
        try:
            response = await client.office_sync(actions, apply=apply, files=files)
        except LedgerError as exc:
            raise AttendanceOwnerError("attendance_erpnext_rejected", str(exc)) from exc
        already = response["status"] == "already_done"
        summary["files"].append(AttendanceImportPlanItem(candidate, already).to_dict())
        if apply:
            summary["readback"].append({"source_file_sha256": source, "attendance_date": candidate.attendance_date,
                                        "documents": response["created"]})
            if not already:
                summary["inserted"]["batches"] += 1
                summary["inserted"]["records"] += candidate.row_count
    return summary


ATTENDANCE_ROWS = "bizhub_erp.office_attendance.attendance_rows"


async def list_records(start, end):
    """考勤行：原生考勤单，加上导入过的日子里在职却没有考勤单的人（原结果“-”、没打卡）。
    补行的规矩只在扩展包 office_attendance 一处，考勤报表也用它。"""
    fields = {
        "name": "id", "employee": "employee_key", "employee_name": "employee_name",
        "bizhub_attendance_identity": "source_employee_key",
        "attendance_date": "attendance_date", "bizhub_department": "department",
        "bizhub_shift_name": "shift_name", "shift_start": "scheduled_start_time",
        "shift_end": "scheduled_end_time", "bizhub_attendance_result": "attendance_result",
        "bizhub_morning_late_minutes": "morning_late_minutes", "bizhub_late_minutes": "late_minutes",
        "bizhub_early_leave_minutes": "early_leave_minutes", "bizhub_leave_hours": "leave_hours",
        "bizhub_leave_type": "leave_type", "bizhub_attendance_imported_at": "imported_at",
        "bizhub_attendance_batch": "source_file_sha256", "in_time": "check_in_time", "out_time": "check_out_time",
        "working_hours": "pay_hours", "employee_no": "employee_no", "creation": "created_at", "bizhub_source_key": "source_row_key",
    }
    rows = await ErpClient.from_settings().call(ATTENDANCE_ROWS, from_date=str(start), to_date=str(end)) or []
    rows = sorted(rows, key=lambda row: (row["attendance_date"], row.get("employee_name") or ""), reverse=True)
    for row in rows:
        values = {target: row.get(key) for key, target in fields.items()}
        for key in ("check_in_time", "check_out_time"):
            values[key] = (str(values.get(key) or "").replace("T", " ").split(" ")[-1])[:5]
        values["employee_key"] = values.pop("source_employee_key") or values["employee_key"]
        # 导入时刻栏写入时存的是世界时（见上 import 的 stamp）、建单时刻是站点北京时间：读出当场换成带 +08:00 的
        # 北京时间（全站北京时间口径，#3880），后面比大小、交给页面都不用再猜。
        values["imported_at"] = business_iso(values.get("imported_at"), naive="utc")
        values["created_at"] = business_iso(values.get("created_at"))
        row.clear()
        row.update(values)
    return rows


async def list_batches(start=None, end=None):
    filters = [["bizhub_attendance_date", "is", "set"]]
    if start and end:
        filters.append(["bizhub_attendance_date", "between", [str(start), str(end)]])
    rows = await ErpClient.from_settings().list("Note", fields=[
        "name", "creation", "bizhub_source_key", "bizhub_attendance_date",
        "bizhub_attendance_row_count", "bizhub_attendance_source_time",
        "bizhub_attendance_original_id", "bizhub_attendance_source_sha256",
    ], filters=filters, order_by="bizhub_attendance_source_time desc, creation desc")
    return [
        {"id": row.get("bizhub_attendance_original_id") or row["name"], "attendance_date": row["bizhub_attendance_date"], "source_system": "deli",
         # 导入时刻取批次记录的建单时刻（站点时间＝北京时间、不带时区），带上时区再交出去：采集健康和两端页面
         # 曾把它当世界时，12-08 考勤“最近成功”报成比现在还晚的 16:20（#3880）。
         "row_count": row["bizhub_attendance_row_count"], "status": "imported",
         "imported_at": business_iso(row["creation"]),
         "source_file_sha256": row.get("bizhub_attendance_source_sha256") or row["bizhub_source_key"].rsplit(":", 1)[-1], "source_file_path": ""}
        for row in rows
    ]
