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
    view_param as _param,
)


VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    _view("operations.electricity", "用电", ("电费", "电费余额", "electricity"),
          "各公司的电费余额（欠费标红、不够 3 天用标黄）、每天用电曲线、每月电费表；可直接打开某家的余额详情。", "ops-electricity",
          params=(_param("company", "string"),),
          # 页面取数合同（所有者 12-12，#4271）：页面和总管照这份登记读同一张报表。
          sources=(
              _report("page", "各电表的余额和走势、最近 30 天每天用电、每月电费", "Office Electricity",
                      filters={"company": "$company", "page": 1}),
              _report("month", "某个月的电费月汇总和账单明细", "Office Electricity",
                      filters={"company": "$company", "month_detail": "$param.month"},
                      params=(_sparam("month", "month", "月份", required=True),)),
          )),
)
