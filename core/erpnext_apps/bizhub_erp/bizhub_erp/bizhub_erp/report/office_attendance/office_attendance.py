"""The office attendance grid, import status and employee month over native records."""

import re
from collections import Counter, defaultdict
from datetime import timedelta

import frappe
from frappe.utils import getdate, nowdate

from bizhub_erp.office_attendance import attendance_rows

from .. import attachments

BATCH_FIELDS = [
    "name", "bizhub_attendance_date", "bizhub_attendance_original_id",
    "bizhub_attendance_source_sha256", "bizhub_attendance_source_time", "bizhub_attendance_row_count",
]
COUNT_LABELS = {"work": "上班", "nights": "夜班", "late": "迟到", "single": "单卡", "none": "没打卡"}
WORK_KINDS = {"normal", "late", "night", "nightAfter", "nightCont", "today"}
COLUMNS = [
    {"fieldname": "employee_name", "label": "员工", "fieldtype": "Data", "width": 140},
    {"fieldname": "department", "label": "部门", "fieldtype": "Data", "width": 130},
    *({"fieldname": key, "label": label, "fieldtype": "Int", "width": 95} for key, label in COUNT_LABELS.items()),
]
CLOCK = re.compile(r"(?:^|[T ])(\d{2}:\d{2})")


def _clock(value):
    match = CLOCK.search(str(value or ""))
    return match[1] if match else ""


def _minutes(clock):
    hours, minutes = clock.split(":")
    return int(hours) * 60 + int(minutes)


def _late(record, policy):
    grace = policy.get("morning_late_grace_minutes")
    if grace is None:
        return int(record.get("bizhub_morning_late_minutes") or 0)
    start, punch = _clock(record.get("shift_start")), _clock(record.get("in_time"))
    difference = _minutes(punch) - _minutes(start) if start and punch else 0
    return difference if difference > grace else 0


def _department_rule(record, policy):
    name = record.get("employee_name")
    source = record.get("bizhub_department") or record.get("department") or ""
    return next((rule for rule in policy.get("departments", [])
                 if name in rule.get("employee_names", [])
                 or (rule.get("source_department_contains") and rule["source_department_contains"] in source)), {})


def _bounds(filters, today):
    first = getdate(filters.get("from_date") or today.replace(day=1))
    last = getdate(filters.get("to_date") or today)
    if last < first or (last - first).days > 30:
        frappe.throw("请选择不超过 31 天的考勤范围")
    return first, last


def _identity(record):
    return record.get("bizhub_attendance_identity") or record.get("employee")


def _native_rows(first, last):
    bounds = ["between", [first - timedelta(days=1), last + timedelta(days=1)]]
    # 哪天该有一格只在 attendance_rows 一处认：原生考勤单，加上导入过、在职、却没有考勤单的人那天补的一行（原结果“-”、没打卡）。
    attendance = [frappe._dict(row) for row in attendance_rows(first - timedelta(days=1), last + timedelta(days=1))]
    batches = frappe.get_list("Note", filters={"bizhub_attendance_date": bounds}, fields=BATCH_FIELDS, page_length=0,
                              order_by="bizhub_attendance_source_time desc, creation desc, name asc")
    by_source, latest = {}, {}
    for batch in batches:
        by_source[batch.bizhub_attendance_source_sha256] = batch
        day = str(batch.bizhub_attendance_date)
        previous = latest.get(day)
        old_id = batch.bizhub_attendance_original_id
        previous_id = previous and previous.bizhub_attendance_original_id
        if previous is None or (str(old_id).isdecimal() and str(previous_id).isdecimal()
                                and int(old_id) > int(previous_id)):
            latest[day] = batch
    # 哪张考勤单算数不再按“是不是当天最新一份批次”另判：办公同步（office_records）业务栏一样只是来源新了就不动单、
    # 只补挂原件，所以有效单可能挂着早一份批次；改了的已作废重建，没结果的已作废。另判会把没变的有效单丢成“没数据”
    # （12-08 于航 07:41 上班卡），人数也对不上（#3957）。
    rows = {}
    for record in attendance:
        batch_key = record.bizhub_attendance_batch
        rows.setdefault((_identity(record), str(record.attendance_date)),
                        (record, by_source.get(batch_key) if batch_key else None))
    return rows.values(), latest


def _people(rows, days, policy):
    identities = {record["employee"]: record["bizhub_attendance_identity"] for record, _ in rows
                  if record.get("bizhub_attendance_identity")}
    people = {}
    for record, batch in rows:
        day = str(record["attendance_date"])
        employee = record.get("employee") or ""
        key = record.get("bizhub_attendance_identity") or identities.get(employee) or employee
        person = people.setdefault(key, {"key": key, "name": record.get("employee_name") or "", "department": "",
                                         "employee": "", "entries": {}})
        if day in days:
            person["department"] = (_department_rule(record, policy).get("name") or record.get("bizhub_department")
                                    or record.get("department") or "")
        person["employee"] = employee
        previous = person["entries"].get(day)
        if previous is None or not record.get("bizhub_attendance_batch"):
            person["entries"][day] = (record, batch)
    return [person for person in people.values() if days.intersection(person["entries"])]


def _cell(person, day, today, policy):
    day_key = day.isoformat()
    entry = person["entries"].get(day_key)
    record = entry[0] if entry else None
    clock_in = _clock(record.get("in_time")) if record and day <= today else ""
    clock_out = _clock(record.get("out_time")) if record and day <= today else ""

    def cell(kind, label=""):
        return {"date": day_key, "kind": kind, "label": label, "inTime": clock_in, "outTime": clock_out}

    if day > today:
        return cell("future")
    if record is None:
        return cell("nodata", "没数据")
    if _department_rule(record, policy).get("night_shift"):
        next_day = day + timedelta(days=1)
        following = person["entries"].get(next_day.isoformat(), ({},))[0]
        preceding = person["entries"].get((day - timedelta(days=1)).isoformat(), ({},))[0]
        if (clock_in and not clock_out and not _clock(following.get("in_time"))
                and (_clock(following.get("out_time")) or next_day == today)):
            return cell("night", "夜班")
        if not clock_in and _clock(preceding.get("in_time")) and not _clock(preceding.get("out_time")):
            if clock_out:
                return cell("nightAfter", "夜班后")
            if day == today:
                return cell("nightCont", "夜班后上班")
    if clock_in and clock_out:
        late = _late(record, policy)
        return cell("late", f"迟到 {late} 分") if late > 0 else cell("normal")
    if clock_in:
        return cell("today", "还没下班") if day == today else cell("single", "只打上班")
    return cell("single", "只打下班") if clock_out else cell("none", "没打卡")


def _counts(cells):
    counts = Counter(cell["kind"] for cell in cells)
    return {"work": sum(counts[kind] for kind in WORK_KINDS), "nights": counts["night"],
            "late": counts["late"], "single": counts["single"], "none": counts["none"]}


def _person_row(person, days, today, policy):
    cells = [_cell(person, day, today, policy) for day in days]
    count = _counts(cells)
    return {"row_kind": "person", "employee_name": person["name"], "department": person["department"], **count,
            "person": {key: person[key] for key in ("key", "name", "department", "employee")},
            "cells": cells, "count": count}


def _batch_summary(batch):
    return {key: batch.get(key) for key in BATCH_FIELDS} if batch else None


def _import_status(rows, days, batches, today):
    # 今天的第一份要到早上定时导入才来，到点没来由外部采集中心按导入时间表判一次；这里再把今天算成该到，
    # 零点到早上导入前天天报“今天没导入、落后 1 天”（#3957）。没导入、落后只算到昨天，人数核对今天导过就照算。
    due = [day.isoformat() for day in days if day < today]
    checked = [day.isoformat() for day in days if day <= today]
    imported = batches.get(next((day for day in reversed(checked) if day in batches), None))
    last_imported = next((day for day in reversed(due) if day in batches), None)
    identities = defaultdict(set)
    for record, _ in rows:
        identities[str(record["attendance_date"])].add(_identity(record))
    # 所有者 2026-11-27 原话：“按得力名单算”。
    # 当天应到人数 = 当天最新一份得力导出名单的人数（导入时已去掉排除名单，记在批次的“考勤导入行数”上），不再写死。
    return {
        "latest": _batch_summary(imported),
        "files": attachments("Note", imported.name) if imported else [],
        "missing": [day for day in due if day not in batches],
        "incomplete": [day for day in checked if day in batches
                       and len(identities[day]) != batches[day].bizhub_attendance_row_count],
        "lag": (getdate(due[-1]) - getdate(last_imported)).days if due and last_imported else 0,
    }


def _detail(person, day, policy):
    entry = person["entries"].get(day)
    detail = None
    if entry:
        record, batch = entry
        detail = {"record": record, "batch": _batch_summary(batch),
                  "inTime": _clock(record.get("in_time")), "outTime": _clock(record.get("out_time")),
                  "late": _late(record, policy), "files": attachments("Note", batch.name) if batch else []}
    punches, punch_error = [], False
    if person["employee"]:
        try:
            punches = frappe.get_list("Employee Checkin", filters={
                "employee": person["employee"], "time": ["between", [day + " 00:00:00", day + " 23:59:59.999999"]],
            }, fields=["name", "time", "log_type"], order_by="time asc, name asc", page_length=0)
        except frappe.PermissionError:
            punch_error = True
    return {"row_kind": "detail", "day": day, "focused": detail, "punches": punches, "punchError": punch_error}


def execute(filters=None):
    filters = filters or {}
    today = getdate(nowdate())
    first, last = _bounds(filters, today)
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    day_keys = {day.isoformat() for day in days}
    policy = (frappe.conf.get("bizhub_profile_pack") or {}).get("attendancePolicy")
    rows, batches = _native_rows(first, last)
    excluded = set((policy or {}).get("excluded_employee_names", []))
    rows = [row for row in rows if row[0].get("employee_name") not in excluded]
    people = _people(rows, day_keys, policy or {})
    selected = filters.get("person")
    if selected:
        exact = next((person for person in people if selected == person["key"]), None)
        matches = [person for person in people if selected in (person["name"], person["employee"])]
        person = exact or (matches[0] if len(matches) == 1 else None)
        if not person:
            return COLUMNS, []
        if day := filters.get("day"):
            return COLUMNS, [_detail(person, day, policy or {})] if day in day_keys and day <= str(today) else []
        row = _person_row(person, days, today, policy or {})
        results = Counter(str(entry[0].get("bizhub_attendance_result") or "").strip() or "空"
                          for day, entry in person["entries"].items() if day in day_keys)
        # 右侧月历下面那几句：班次、最近一次导入（照这个人这段的原记录）、迟到宽限（照考勤规则）。
        records = [entry[0] for day, entry in sorted(person["entries"].items()) if day in day_keys]
        shift = next((str(record.get("bizhub_shift_name") or "") for record in records if record.get("bizhub_shift_name")), "")
        imported = max((str(record.get("bizhub_attendance_imported_at") or "") for record in records), default="")
        return COLUMNS, [{**row, "results": list(results.items()), "blanks": first.weekday(), "shift": shift,
                          "latestImport": imported, "lateGraceMinutes": (policy or {}).get("morning_late_grace_minutes")}]
    department, search = filters.get("department"), filters.get("search")
    selected_people = [person for person in people if (not department or person["department"] == department)
                       and (not search or any(search in person[field] for field in ("name", "key", "employee")))]
    details = [_person_row(person, days, today, policy or {}) for person in selected_people]
    if not filters.get("page"):
        return COLUMNS, details
    summary = {"row_kind": "summary", "personCount": len(details), "policyLoaded": policy is not None,
               "lateGraceMinutes": (policy or {}).get("morning_late_grace_minutes"),
               "departments": list(dict.fromkeys(person["department"] for person in people if person["department"])),
               "departmentOrder": [rule["name"] for rule in (policy or {}).get("departments", [])],
               "counts": {key: sum(row[key] for row in details) for key in COUNT_LABELS},
               "sync": _import_status(rows, days, batches, today)}
    return COLUMNS, [summary, *details]
