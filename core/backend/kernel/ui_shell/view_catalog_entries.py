"""Settings belongs to the shared application shell in every profile."""

from scripts.architecture.view_catalog import view_entry, view_param

VIEW_CATALOG_ENTRIES = (
    view_entry(
        "shell.settings", "系统设置", ("个人账号", "界面设置", "团队成员", "连接器中心"), "管理账号、界面、提醒、连接器中心和系统连接。", "settings",
        params=(view_param("tab", "enum", values=("account", "appearance", "notifications", "connectors", "team", "system", "remote")),),
        no_sources_reason="账号、界面、提醒、连接器和系统连接的设置，没有账本里的业务数字。",
    ),
)

# 仅独立商贸档案挂载的路由和导航。企业档案有自己的首页和办事入口，不能混入共用条目。
STANDALONE_NAV_MODULES = {
    "home": {"group": "日常", "module_order": 0, "module_label": "经营概况", "icon": "Activity",
             "section_catalog": None, "active_prefixes": ["/home"]},
    "opening": {"group": "日常", "module_order": 2, "module_label": "开箱与财务", "icon": "Waypoints",
                "section_catalog": None, "active_prefixes": ["/opening"]},
    # 人事（业务块 hr，企业配置明确开了才显示）。
    "hr": {"group": "业务", "module_order": 90, "module_label": "人事", "icon": "BriefcaseBusiness",
           "section_catalog": None, "active_prefixes": ["/hr"]},
}
