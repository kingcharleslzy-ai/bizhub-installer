"""Deli Excel adapter: parse source bytes into typed candidates and never write."""

from __future__ import annotations

import hashlib
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from backend.modules.platform.evidence.public import load_workbook_sheets

from .attendance_policy import (
    get_morning_late_grace_minutes,
    is_excluded_attendance_employee,
)

from .contracts import AttendanceImportCandidate, AttendanceRecordCandidate


REQUIRED_HEADERS = [
    "姓名",
    "工号",
    "部门",
    "日期",
    "考勤规则",
    "班次",
    "上班1打卡时间",
    "下班1打卡时间",
    "考勤结果",
    "计薪时长 / (小时)",
    "迟到时长 / (分钟)",
    "早退时长 / (分钟)",
    "请假时长(小时)",
    "请假类型",
]


def source_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\n", " / ").strip()


def read_xlsx_rows(path: Path) -> list[list[str]]:
    sheets, _datemode = load_workbook_sheets(path, expand_merged_dates=False)
    first_sheet = next(iter(sheets.values()), [])
    return [[_cell_text(value) for value in row] for row in first_sheet]


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _decimal_or_none(value: Any) -> str | None:
    text = _clean(value).replace(",", "")
    if not text or text == "-":
        return None
    try:
        return str(Decimal(text))
    except (InvalidOperation, ValueError):
        return None


def _int_or_zero(value: Any) -> int:
    text = _clean(value).replace(",", "")
    if not text or text == "-":
        return 0
    try:
        return int(Decimal(text))
    except (InvalidOperation, ValueError):
        return 0


def _parse_date(value: str) -> date:
    text = _clean(value)
    if re.fullmatch(r"\d{8}", text):
        return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return date.fromisoformat(text)
    raise ValueError(f"Unsupported attendance date: {value!r}")


def _parse_time(value: str) -> str:
    text = _clean(value)
    if not text or text == "-":
        return ""
    match = re.search(r"(\d{1,2}):(\d{2})", text)
    if not match:
        return text
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def _time_minutes(value: str) -> int | None:
    match = re.fullmatch(r"(\d{2}):(\d{2})", _parse_time(value))
    if not match:
        return None
    return int(match.group(1)) * 60 + int(match.group(2))


def _shift_times(shift: str) -> tuple[str, str]:
    match = re.search(r"(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})", _clean(shift))
    if not match:
        return "", ""
    return _parse_time(match.group(1)), _parse_time(match.group(2))


def _morning_late_minutes(check_in_time: str, scheduled_start_time: str) -> int:
    check_in = _time_minutes(check_in_time)
    start = _time_minutes(scheduled_start_time)
    if check_in is None or start is None:
        return 0
    diff = check_in - start
    return diff if diff > get_morning_late_grace_minutes() else 0


def _employee_key(employee_name: str, employee_no: str, department: str) -> str:
    return hashlib.sha256(f"{employee_name}|{employee_no}|{department}".encode("utf-8")).hexdigest()


def _find_header(rows: list[list[str]]) -> tuple[int, list[str]]:
    for index, row in enumerate(rows):
        normalized = [_clean(value) for value in row]
        if all(header in normalized for header in REQUIRED_HEADERS[:5]):
            return index, normalized
    raise ValueError("Cannot find Deli attendance header row")


def parse_attendance_file(path: Path) -> dict[str, Any]:
    rows = read_xlsx_rows(path)
    header_index, header = _find_header(rows)
    header_map = {name: header.index(name) for name in REQUIRED_HEADERS if name in header}
    records: list[AttendanceRecordCandidate] = []
    source_row_count = 0
    skipped_excluded_count = 0
    source_dates: set[str] = set()
    for row_offset, row in enumerate(rows[header_index + 1 :], 1):
        if not any(_clean(value) for value in row):
            continue

        def get(name: str) -> str:
            idx = header_map[name]
            return _clean(row[idx] if idx < len(row) else "")

        attendance_date = _parse_date(get("日期"))
        source_dates.add(attendance_date.isoformat())
        source_row_count += 1
        shift_name = get("班次")
        scheduled_start_time, scheduled_end_time = _shift_times(shift_name)
        check_in_time = _parse_time(get("上班1打卡时间"))
        check_out_time = _parse_time(get("下班1打卡时间"))
        employee_name = get("姓名")
        if is_excluded_attendance_employee(employee_name):
            skipped_excluded_count += 1
            continue
        employee_no = "" if get("工号") == "-" else get("工号")
        department = get("部门")
        records.append(AttendanceRecordCandidate(
            attendance_date=attendance_date.isoformat(),
            row_index=row_offset,
            employee_name=employee_name,
            employee_no=employee_no,
            employee_key=_employee_key(employee_name, employee_no, department),
            department=department,
            rule_name="" if get("考勤规则") == "-" else get("考勤规则"),
            shift_name=shift_name,
            scheduled_start_time=scheduled_start_time,
            scheduled_end_time=scheduled_end_time,
            check_in_time=check_in_time,
            check_out_time=check_out_time,
            attendance_result=get("考勤结果") or "-",
            pay_hours=_decimal_or_none(get("计薪时长 / (小时)")),
            late_minutes=_int_or_zero(get("迟到时长 / (分钟)")),
            early_leave_minutes=_int_or_zero(get("早退时长 / (分钟)")),
            leave_hours=_decimal_or_none(get("请假时长(小时)")),
            leave_type="" if get("请假类型") == "-" else get("请假类型"),
            morning_late_minutes=_morning_late_minutes(check_in_time, scheduled_start_time),
            raw={key: get(key) for key in REQUIRED_HEADERS},
        ))
    if not source_row_count:
        raise ValueError(f"No attendance rows found in {path}")
    if len(source_dates) != 1:
        raise ValueError(f"Expected one attendance date per file, got: {sorted(source_dates)}")
    if not records:
        raise ValueError(f"No active attendance rows found in {path}; excluded={skipped_excluded_count}")
    return {
        "attendance_date": next(iter(source_dates)),
        "records": [record.to_dict() for record in records],
        "source_row_count": source_row_count,
        "skipped_excluded_count": skipped_excluded_count,
    }


def parse_candidate(path: Path) -> AttendanceImportCandidate:
    parsed = parse_attendance_file(path)
    return AttendanceImportCandidate(
        source_file_path=str(path),
        source_file_sha256=source_sha256(path),
        attendance_date=str(parsed["attendance_date"]),
        source_row_count=int(parsed["source_row_count"]),
        skipped_excluded_count=int(parsed["skipped_excluded_count"]),
        records=tuple(AttendanceRecordCandidate(**item) for item in parsed["records"]),
    )


def _path_date(path: Path) -> date | None:
    for text in (path.parent.name, path.stem):
        match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
        if match:
            return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    return None


def _date_allowed(path: Path, since_date: date | None, until_date: date | None) -> bool:
    path_date = _path_date(path)
    if path_date is None:
        return True
    if since_date and path_date < since_date:
        return False
    if until_date and path_date > until_date:
        return False
    return True


def collect_paths(
    paths: list[Path],
    *,
    since_date: date | None = None,
    until_date: date | None = None,
) -> list[Path]:
    result: list[Path] = []
    for item in paths:
        if item.is_dir():
            for child in sorted(item.iterdir()):
                if child.is_dir() and _date_allowed(child, since_date, until_date):
                    result.extend(sorted(child.rglob("*.xlsx")))
                elif child.is_file() and child.suffix.lower() == ".xlsx" and _date_allowed(child, since_date, until_date):
                    result.append(child)
        elif item.is_file() and item.suffix.lower() == ".xlsx" and _date_allowed(item, since_date, until_date):
            result.append(item)
    return sorted(dict.fromkeys(result))
