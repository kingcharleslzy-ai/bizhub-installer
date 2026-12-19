"""Generic management sidebar framework (build-time source data only).

The two sidebar groups and the sidebar modules every enterprise has (sales,
procurement, inventory, office, company activity, messages, operations). A
customer layer adds its own modules (its own ``VIEW_NAV_MODULES``); the Profile
generator ``scripts/architecture/generate_cp1b_runtime_registry.py`` merges both
and fails on a key or order conflict. Page entries place themselves into these
modules through their ``nav`` placement. No runtime code imports this module.
"""

from __future__ import annotations

from typing import Any

# Sidebar groups. ``catalogs`` are the Profile navigation catalog ids the group
# projects into (variant ``i`` lists each module's landing of rank ``min(i, max)``).
VIEW_NAV_GROUP_CATALOGS: dict[str, tuple[str, ...]] = {
    # 每天先看的放最上面（所有者 2026-11-28 定的客户端规矩）：工作台、公司动态。
    "日常": ("module.daily",),
    "业务": ("module.business",),
    "系统": ("module.system.supervisor",),
}

# Generic sidebar modules: ``section_catalog`` lists the module's second-level
# items; ``module_order`` places it inside its group (customer modules fill the gaps).
VIEW_NAV_MODULES: dict[str, dict[str, Any]] = {
    # 11-30 所有者批：要你办、消息（微信群和邮件）、公司动态是一条链上的事，合成一个“工作台”，三个页签共用一张事件卡。
    "workbench": {"group": "日常", "module_order": 1, "module_label": "工作台", "icon": "Inbox", "section_catalog": "section.workbench", "active_prefixes": ["/messages"]},
    # 员工手动录入（事项 #220）：老板、主管从侧栏进录入工作台；只有录入权的账号不走侧栏，直接落到录入页。
    # 每个档案都登记，靠录入权（entry.write）门控：开关 BIZHUB_MANUAL_ENTRY_ENABLED 关着谁都没有这项权，侧栏不出、直访被拦；
    # 企业档案想开时只改站点环境、不改代码（所有者 12-13），所以不再只挂独立商贸档案。
    "entry": {"group": "日常", "module_order": 3, "module_label": "录入", "icon": "NotebookPen", "section_catalog": None, "active_prefixes": ["/entry"]},
    "sales": {"group": "业务", "module_order": 3, "module_label": "销售", "icon": "TrendingUp", "section_catalog": "section.sales", "active_prefixes": ["/sales"]},
    "procurement": {"group": "业务", "module_order": 4, "module_label": "采购", "icon": "ShoppingCart", "section_catalog": "section.procurement", "active_prefixes": ["/procurement"]},
    "inventory": {"group": "业务", "module_order": 5, "module_label": "库存", "icon": "Package", "section_catalog": "section.inventory", "active_prefixes": ["/inventory"]},
    "logistics": {"group": "业务", "module_order": 6, "module_label": "物流", "icon": "Truck", "section_catalog": "section.logistics", "active_prefixes": ["/logistics"]},
    # W54：办公室（考勤 · 日报 · 用电）挪到“业务”组最后；用电从运行预警挪来，地址不变。
    "office": {"group": "业务", "module_order": 7, "module_label": "办公室", "icon": "BriefcaseBusiness", "section_catalog": "section.office", "active_prefixes": ["/attendance", "/office", "/ops/electricity"]},
    # 12-04 所有者批：智能助手（在岗助手、主备模型、模型渠道与每日用量）放在“系统”组，挨着侧栏底下的总监入口。
    # 12-06 所有者定：原“运行预警”（运行状态、微信推送）并进智能助手，菜单撤掉，旧地址转到对应房间。
    "agents": {"group": "系统", "module_order": 1, "module_label": "智能助手", "icon": "Sparkles", "active_prefixes": ["/agents", "/supervisor"]},
    # 12-06 所有者批：六个模块各自的“规则”页合成一张规则地图，挨着智能助手（规矩和助手互相跳）。
    "rules": {"group": "系统", "module_order": 2, "module_label": "规则地图", "icon": "Waypoints", "active_prefixes": ["/rules"]},
}
