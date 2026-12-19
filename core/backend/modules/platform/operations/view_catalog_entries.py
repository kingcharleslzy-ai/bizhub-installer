"""This module's management view catalog entries (build-time source data only).

The pages this module owns, as the command palette / director may open them, in
customer-neutral wording. The generator collects every enabled module's entries; an
enterprise layer only adds its own views and overrides wording field by field
(``scripts/architecture/view_catalog.py:merge_view_catalog_entries``); see
``docs/current-contracts/display-names.md``.
"""

from __future__ import annotations

from typing import Any

from scripts.architecture.view_catalog import view_nav as _nav, view_param as _param, view_entry as _view


def _history(module: str) -> dict[str, Any]:
    """``history=<module>``: the module page shows that module's archived anomalies."""

    return _param("history", "enum", values=(module,), aliases={"历史异常": module})


VIEW_CATALOG_ENTRIES: tuple[dict[str, Any], ...] = (
    # 12-06 所有者定：智能助手是一栋办公楼，每位助手一间房；原“运行预警”两页并进来——
    # 运行状态在设备间，微信推送在总监室，旧地址路由转址（见 frontend/src/router/index.ts）。
    _view("operations.agents", "智能助手", ("AI 团队", "AI助手", "助手名册", "模型调度", "模型库", "模型用量", "每日用量", "思考等级", "agent team"),
          "系统里在岗的 AI 助手（一栋办公楼，每位助手一间房）：谁正在干什么，各自用哪个主模型、备用模型和思考等级、"
          "线上提示词、纠错经验和工具；出问题的运行状态钉在页顶。", "agent-team",
          params=(_param("tab", "enum", values=("models",), aliases={"模型库": "models", "每日用量": "models"}),
                  _history("system")),
          nav=_nav("agents", "智能助手", badge_key="ai", landing_rank=0, landing_badge_key="ai"),
          no_sources_reason="AI 助手的模型、提示词和运行状态，读系统自己的运行记录，没有账本里的业务数字。"),
    _view("operations.supervisor", "设备间", ("运行状态", "运行预警", "预警", "报警摘要", "健康覆盖", "外部采集", "同步状态", "模型渠道",
                                            "supervisor alerts", "external sync"),
          "智能助手页的设备间：各模型渠道通不通、用了多少；收群消息、后台和外面拉来的数据（物流、考勤、邮件、电费、发票等）"
          "一行一项，出事的标红；近 7 天出过的错。", "agent-team",
          kind="subview", route_query={"agent": "models"}, parent_view_id="operations.agents",
          params=(_param("sel", "string"),),
          no_sources_reason="各模型渠道和后台采集通不通，读系统运行状态，没有账本里的业务数字。"),
    _view("operations.wechat", "微信推送", ("推送记录", "微信推送记录", "早晚报", "告警记录", "总监室", "wechat pushes"),
          "智能助手页的总监室：微信里问系统、备用问答、主动发微信通不通；系统发到微信的早晚报、早上考勤、问你确认和告警，"
          "一件事一行（主、备微信合并），按天折叠，可按类型看。", "agent-team",
          kind="subview", route_query={"agent": "director"}, parent_view_id="operations.agents",
          params=(_param("type", "enum", values=("brief", "attendance", "confirm", "alert"),
                         aliases={"早晚报": "brief", "早报": "brief", "晚报": "brief", "考勤": "attendance",
                                  "问你确认": "confirm", "确认": "confirm", "告警": "alert"}),),
          no_sources_reason="发到微信的推送记录和通不通，读系统推送记录，没有账本里的业务数字。"),
    _view("operations.rules", "规则地图", ("规则", "规则页", "规矩", "规则地图", "生长规则", "加工规则", "销售规则", "采购规则", "库存规则", "物流规则", "rule map"),
          "直读四类真源看现在生效的规矩：账本自带设置（库存、财务、销售、采购设置的现值，表单定制，定价规则）、"
          "账本事务防线（保存、提交、作废时会拦下的检查）、AI 技能与关注门槛（岗位和技能手册、各模块关注门槛的现值）、"
          "企业厂规与词典（自定义厂规、受控词表）；可按类看、按关键词搜，设置类带账本里的去处。", "module-rules",
          params=(_param("src", "enum", values=("official", "guard", "skill", "enterprise"),
                         aliases={"账本自带": "official", "账本自带设置": "official", "官方自带": "official",
                                  "事务防线": "guard", "账本事务防线": "guard", "防线": "guard",
                                  "技能": "skill", "技能手册": "skill", "岗位手册": "skill",
                                  "厂规": "enterprise", "词典": "enterprise", "厂规词典": "enterprise",
                                  "企业厂规与词典": "enterprise"}),
                  _param("q", "string")),
          nav=_nav("rules", "规则地图", landing_rank=0),
          no_sources_reason="现在生效的设置、检查和规矩，是规则不是业务数字。"),
)
