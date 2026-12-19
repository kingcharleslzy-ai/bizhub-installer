"""This module's column display dictionary entries (build-time source data only).

Fields and page tables this module owns, in customer-neutral labels. The generator
collects every enabled module's entries; an enterprise layer only adds its own and
overrides labels key by key (``scripts/architecture/column_dictionary.py:merge_column_entries``);
see ``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.column_dictionary import column_field as _f

COLUMN_FIELDS: tuple[dict[str, Any], ...] = (
    _f("employee_name", "员工"),
    _f("employee_no", "工号"),
    _f("attendance_date", "考勤日期", "date"),
    # --- P4-9 考勤/运维 ---
    # 考勤字段（W54 起考勤页不再是 DataView 台账，字段名留给总监读考勤数据时翻译）
    _f("today_check_in_time", "今日上班"),
    _f("today_check_out_time", "今日下班"),
    _f("today_status", "今日状态"),
    _f("work_day_count", "本月上班天数", "int"),
    _f("morning_late_count", "迟到次数", "int"),
    _f("night_shift_count", "夜班次数", "int"),
    _f("shift_name", "班次"),
    _f("check_in_time", "上班"),
    _f("check_out_time", "下班"),
    _f("attendance_status", "考勤状态"),
    _f("pay_hours", "计薪"),
    _f("morning_late_minutes", "迟到分钟", "int"),
)

COLUMN_DATASETS: tuple[dict[str, Any], ...] = (

)
