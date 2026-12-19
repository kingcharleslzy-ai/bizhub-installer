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
    report_source as _report,
    source_param as _sparam,
    view_entry as _view,
    view_nav as _nav,
    view_param as _param,
)


VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    _view("office.daily", "办公室日报", ("日报", "办公室", "office daily"), "办公室日报月历：当月和上个月并排，没收到的日子标出，点一天看原图。", "office",
          params=(_param("month", "month"),),
          nav=_nav("office", "日报"),
          # 页面取数合同（所有者 12-12，#4271）。日报是员工发的原文和原图：总管只对老板和管理员本人会话照这份取数
          # （所有者 12-12 晚定，读消息原文的页面跟“只对老板和管理员放开”走）；页面自己照旧按 ERPNext 权限显示。
          sources=(
              _report("calendar", "某年的日报月历：每天收到没有、最近一份的时间", "Office Daily Calendar",
                      filters={"company": "$company", "year": "$param.year", "page": 1},
                      params=(_sparam("year", "int", "年份", default="$this_year"),), owner_only=True),
              _report("day", "某一天收到的日报：哪个群、谁发的、几点、原图文件", "Office Daily Calendar",
                      filters={"company": "$company", "year": "$param.year", "day": "$param.day"},
                      params=(_sparam("year", "int", "这一天所在的年份", default="$this_year"),
                              _sparam("day", "date", "哪一天", required=True)), owner_only=True),
          )),
)
