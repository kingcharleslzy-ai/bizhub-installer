"""This module's management view catalog entries (build-time source data only).

The pages this module owns, as the command palette / director may open them, in
customer-neutral wording. The generator collects every enabled module's entries; an
enterprise layer only adds its own views and overrides wording field by field
(``scripts/architecture/view_catalog.py:merge_view_catalog_entries``); see
``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.view_catalog import (
    list_source as _list, report_source as _report, source_param as _sparam, view_nav as _nav, view_param as _param,
    view_entry as _view,
)

_COMPANY = {"company": "$company"}
# 不给日期时报表自己取“本月 1 号到今天”；一次最多 31 天。
_RANGE = {"from_date": "$param.from_date", "to_date": "$param.to_date"}
_RANGE_PARAMS = (_sparam("from_date", "date", "开始日期"), _sparam("to_date", "date", "结束日期"))


VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    # 业务 · 办公室（W54：考勤 · 日报 · 用电；考勤汇总与考勤记录合成一页）
    _view("office.attendance", "员工考勤", ("考勤", "考勤汇总", "考勤明细", "考勤记录", "打卡记录", "attendance", "attendance records"),
          "员工考勤：默认一周（每人一行、7 个大格写上下班时间，迟到 / 只打一次卡 / 没打卡 / 夜班标色），"
          "可切整月（每人上班天数、迟到、只打一次卡、没打卡），点人看这个月的月历。", "attendance",
          params=(_param("view", "enum", values=("week", "month"), aliases={"一周": "week", "本周": "week", "整月": "month", "按月": "month"}),
                  _param("week", "date"), _param("month", "month"),
                  _param("date_from", "date"), _param("date_to", "date"),
                  _param("department", "string")),
          nav=_nav("office", "考勤", landing_rank=0),
          sources=(
              _report("grid", "一段日期里每人每天的上下班时间和判定（迟到、夜班、只打一次卡、没打卡），加合计和导入情况",
                      "Office Attendance", filters={**_COMPANY, **_RANGE, "page": 1}, params=_RANGE_PARAMS),
              _report("person", "一个人一段日期的考勤月历、得力原结果、班次和最近一次导入", "Office Attendance",
                      filters={**_COMPANY, **_RANGE, "person": "$param.person"},
                      params=(*_RANGE_PARAMS, _sparam("person", "string", "员工（姓名或工号）", required=True))),
          )),
)


# 人事（第四期 4.2 c，业务块 ``hr``）：官方人事应用（hrms）自带的请假、排班、报销单据，页面只列单、点开看原单，
# 新建和审批走官方人事页面和手机自助页 ``/hrms``，零自写。只挂通用独立档案（企业档案有自己的办公页）；
# 业务块 ``hr`` 是选开块：企业配置 enabledBlocks 明确列出 hr 才显示（公开安装器也只在那时装 hrms，所有者 12-18 第四期）。
def _hr_list(source_id: str, title: str, doctype: str, fields: tuple[str, ...], day: str) -> dict[str, Any]:
    return _list(source_id, title, doctype, fields=("name", "employee_name", *fields, "docstatus", "modified"),
                 filters={"company": "$company", "docstatus": ["<", 2], day: [">=", "$param.from_date"]},
                 order_by=f"{day} desc, name desc", limit=200,
                 params=(_sparam("from_date", "date", "从哪天起（不给就全部）"),))


STANDALONE_ENTRIES: tuple[dict[str, Any], ...] = (
    _view("office.hr", "人事", ("请假", "排班", "报销", "请假单", "班次", "员工报销", "leave", "shift", "expense claim"),
          "官方人事应用的请假单、排班（班次分配和换班申请）和员工报销单，按日期倒排，可看状态；新建和审批在官方人事页面办理。",
          "hr", params=(_param("tab", "enum", values=("leave", "shift", "expense"),
                                aliases={"请假": "leave", "排班": "shift", "报销": "expense"}),),
          nav=_nav("hr", "人事", landing_rank=0), block="hr",
          sources=(
              _hr_list("leave", "请假单（谁、什么假、起止日、天数、审批状态）", "Leave Application",
                       ("leave_type", "from_date", "to_date", "total_leave_days", "status"), "from_date"),
              _hr_list("shift_assignment", "班次分配（谁、哪个班次、起止日、是否在用）", "Shift Assignment",
                       ("shift_type", "start_date", "end_date", "status"), "start_date"),
              _hr_list("shift_request", "换班申请（谁、要换的班次、起止日、审批状态）", "Shift Request",
                       ("shift_type", "from_date", "to_date", "status"), "from_date"),
              _list("shift_types", "班次（名称、上下班时间）", "Shift Type", fields=("name", "start_time", "end_time"),
                    order_by="start_time asc", limit=100),
              _hr_list("expense", "员工报销单（谁、报销日、报销额、审批和付款状态）", "Expense Claim",
                       ("posting_date", "total_claimed_amount", "currency", "approval_status", "status"), "posting_date"),
          )),
)
