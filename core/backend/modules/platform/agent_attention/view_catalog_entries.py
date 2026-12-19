"""Catalog view of the attention workbench (all modules, ``/messages/attention``).

The workbench's own filters are the parameters: module (``m``), free text (``q``) and
rule code (``rule``); anomaly / watch tab, history and selection stay the workbench's own state. The director assistant builds its links from these;
there is no second table-transform mechanism for this page (owner 11-23).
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
    _view("attention.workbench", "异常和关注", ("异常和关注", "异常与关注", "全部异常", "所有异常", "attention workbench"),
          "所有模块的异常和关注一个工作台：左列待办、右边详情，可按模块、异常或关注、规则和文字筛，看已关掉的历史；直读 ERPNext 原生待办。",
          "attention-workbench",
          params=(_param("m", "string"), _param("q", "string"), _param("rule", "string")),
          nav=_nav("workbench", "要你办", landing_rank=0, landing_badge_key="/messages"),
          # 页面取数合同（所有者 12-12，#4271）：按编号并副本、认在问你和值班台在办、分四栏只在报表 Attention Board 里，
          # 电脑工作台、导航角标、手机待办和总管读同一份。待办说明里会引消息原文，总管只对老板和管理员本人会话照它取数。
          sources=(
              _report("board", "开着的异常、关注、待核对和在问你的事，一件一行，带分栏、模块和值班台在办的状态", "Attention Board",
                      filters={"company": "$company", "require_reference": "$param.require_reference"},
                      params=(_sparam("require_reference", "check", "只看挂了原单的（手机待办）"),),
                      owner_only=True),
          )),
)
