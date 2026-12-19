"""每类待办能做的处理：所有渠道（网页卡片、微信回复、外部 Agent 转交、总监对话）看到的是同一份。

这里只声明“能做什么”，执行在 ``platform.agent_runtime.work_item_action_service``，
写库仍由各类待办自己的 Owner 完成：微信待审走答复执行，邮件走邮件审核 Owner，
关注事项和业务异常走关注反馈 Owner；编号待办（ERPNext ToDo）的转为关注／转为异常／结案走待办自己的处理入口。

通用规矩：程序不出题、不给选项。要所有者改数或拍板的，由值班台问一句大白话，所有者回一句话。
"""

from __future__ import annotations

from typing import Any, Mapping

from backend.config import settings

WORK_ITEM_ACTIONS_VERSION = "work_item_actions.v4"

# kind: owner = 所有者点的处理本身就是答复，带登录身份和预览指纹直接走执行器；
# client = 只在界面里打开现成页面，不经过本入口。
# 交给值班台的话进“所有者的话”收件箱。
_WECHAT_REVIEW_ACTIONS = (
    {"action_id": "apply_as_is", "label": "按原样入账", "kind": "owner", "writes": True, "primary": True},
    {"action_id": "ignore_source", "label": "不入账，只留记录（闲聊、计划等）", "kind": "owner", "writes": False},
    {"action_id": "handoff", "label": "交给值班台", "kind": "owner", "writes": False, "needs_note": True},
)
_WECHAT_REVIEW_EDIT = {"action_id": "edit", "label": "改几个数再入账", "kind": "client", "writes": True}
_MAIL_REVIEW_ACTIONS = (
    {"action_id": "acknowledge", "label": "已读，不用写库", "kind": "owner", "writes": False, "primary": True},
    {"action_id": "handoff", "label": "交给值班台", "kind": "owner", "writes": False, "needs_note": True},
    {"action_id": "open", "label": "打开邮件看全文", "kind": "client", "writes": False},
)
# 有待审单这一轮时才能按原样入账（往来邮件没有可入账的内容）。
_MAIL_REVIEW_APPLY = {"action_id": "apply_as_is", "label": "按原样入账", "kind": "owner", "writes": True}
# 沟通待办（数据已处理完、对方在等回信）：点了就由渠道 Owner 记沟通关闭（action_id 就是关闭结果）。
# 没有“结案”：结案不写沟通关闭，计数和大屏不会跟着消失，口径会分成两份。
_FOLLOWUP_ACTIONS = (
    {"action_id": "replied", "label": "已回复", "kind": "owner", "writes": False, "primary": True,
     "consequence": "这条提醒关掉"},
    {"action_id": "not_needed", "label": "无需回复", "kind": "owner", "writes": False,
     "consequence": "这条提醒关掉"},
)
_FOLLOWUP_HANDOFF = {"action_id": "handoff", "label": "交给值班台", "kind": "owner", "writes": False,
                     "needs_note": True}
_ATTENTION_ACTIONS = (
    {"action_id": "acknowledge", "label": "知道了，不用处理", "kind": "owner", "writes": False, "primary": True},
    {"action_id": "handoff", "label": "交给值班台", "kind": "owner", "writes": False, "needs_note": True},
)
# 每一行都有的同一个结案：写原因，这一轮算处理完；不改业务数据，有新情况会重新出现。
_CLOSE = {"action_id": "close", "label": "结案", "kind": "owner", "writes": False, "needs_note": True,
          "consequence": "这一轮算处理完，不改业务数据；有新情况会重新出现"}
_ANOMALY_ACTIONS = (
    {"action_id": "as_is", "label": "没问题，按原样", "kind": "owner", "writes": False,
     "consequence": "数据不改，转到“需要关注”，对上后自动结束"},
    {"action_id": "handoff", "label": "交给值班台", "kind": "owner", "writes": False, "needs_note": True},
)


# 带提示重读这一件（三方合议 6.3 三类受控提议之一）：提示记成所有者的话交值班台，由值班台按原链让员工带提示重读；
# 只出比较或待确认候选，不经自动重跑旁路改账。只给有原件、能重读的微信和邮件待审。
_RERUN_HINT = {"action_id": "rerun_hint", "label": "带提示重读这一件", "kind": "owner", "writes": False,
               "needs_note": True, "consequence": "值班台让员工带这句提示重读，只出待确认的新候选，不直接改账"}
# 暂停或恢复值班（同上，第三类）：只停或恢复领新件，在途的照常收尾；恢复只恢复原有授权。
DUTY_CONTROL_ITEM_KEY = "control:duty-desk"
_PAUSE_DUTY = {"action_id": "pause_duty", "label": "暂停值班领新件", "kind": "owner", "writes": False,
               "needs_note": True, "consequence": "值班台办完手上这件就不再领新件，任务不删"}
_RESUME_DUTY = {"action_id": "resume_duty", "label": "恢复值班", "kind": "owner", "writes": False,
                "consequence": "值班台按原有授权恢复领件，不加权限"}


# 值班台在问你：回一句话进值班台收件箱（“所有者的话”），值班台据此办并回读。
_ANSWER_DUTY = {"action_id": "answer_duty", "label": "回答值班台", "kind": "owner", "writes": False,
                "needs_note": True, "primary": True}


def _generic_only(spec: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    """总管调度的新动作先在通用档案上线；已在跑 7×24 单消费者的企业跟不跟进按原发布合同另办（三方合议 6.3 末段）。"""
    return (spec,) if settings.generic_runtime else ()


def work_item_target(item: Mapping[str, Any]) -> str:
    """待办归哪个 Owner 处理；不认识的待办没有统一处理按钮。"""

    kind = str(item.get("kind") or "")
    key = str(item.get("item_key") or "")
    if key == DUTY_CONTROL_ITEM_KEY and kind == "control" and settings.generic_runtime:
        return "duty_control"
    if (item.get("source_identity") or {}).get("todo_key"):
        return "native_todo"
    if kind == "review" and key.startswith("review:wechat:"):
        return "wechat_review"
    if kind == "review" and key.startswith("review:mail:"):
        return "mail_review"
    if kind == "review" and key.startswith("reply:"):
        return "communication_followup"
    if kind == "anomaly" and key.startswith("anomaly:"):
        return "anomaly_notice"
    if kind == "duty" and (item.get("source_identity") or {}).get("duty_event_key"):
        return "duty_task"
    return ""


def work_item_actions(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    """这条待办现在能做的处理。

    所有者点的处理本身就是答复（带登录身份和预览指纹）；
    值班台在问的（``duty_question``）只有“回答值班台”和“结案”。
    """

    target = work_item_target(item)
    owner_resolution = (item.get("source_identity") or {}).get("owner_resolution", True)
    if item.get("duty_question"):
        specs = (_ANSWER_DUTY, _CLOSE) if owner_resolution else (_ANSWER_DUTY,)
        return [{**spec, "target": target, "version": WORK_ITEM_ACTIONS_VERSION} for spec in specs]
    if target == "duty_control":
        spec = _RESUME_DUTY if item.get("control_state") == "paused" else _PAUSE_DUTY
        return [{**spec, "target": target, "version": WORK_ITEM_ACTIONS_VERSION}]
    if target == "duty_task":
        return [{**_ANOMALY_ACTIONS[1], "target": target, "version": WORK_ITEM_ACTIONS_VERSION}]
    if target == "native_todo":
        handoff = _ANOMALY_ACTIONS[1]
        if not owner_resolution:
            return [{**handoff, "target": target, "version": WORK_ITEM_ACTIONS_VERSION}]
        specs = [handoff]
        # 关注 ⇄ 异常双向对称（所有者 2026-12-01）：异常能转为关注（要写原因）；关注——值班台转来的和规则天生默认的
        # 都算——能转为异常（原因可不写）。两个都在待办上当场改分类，巡检同步不会刷回去。
        if item["kind"] == "anomaly":
            specs.insert(0, {"action_id": "as_is", "label": "持续关注", "kind": "owner", "writes": True, "needs_note": True})
        elif item["kind"] == "attention":
            specs.insert(0, {"action_id": "restore", "label": "转为异常", "kind": "owner", "writes": True})
        return [{**spec, "target": target, "version": WORK_ITEM_ACTIONS_VERSION} for spec in [*specs, _CLOSE]]
    if target == "wechat_review":
        specs = [*_WECHAT_REVIEW_ACTIONS, _WECHAT_REVIEW_EDIT, *_generic_only(_RERUN_HINT)]
    elif target == "mail_review":
        specs = [*_MAIL_REVIEW_ACTIONS, *_generic_only(_RERUN_HINT)]
        if (item.get("source_identity") or {}).get("review_round"):
            specs.insert(1, _MAIL_REVIEW_APPLY)
    elif target == "communication_followup":
        specs = [*_FOLLOWUP_ACTIONS, *([_FOLLOWUP_HANDOFF] if item.get("handoff_watch") else [])]
        return [{**spec, "target": target, "version": WORK_ITEM_ACTIONS_VERSION} for spec in specs]
    elif target == "anomaly_notice":
        specs = []
    else:
        return []
    return [{**spec, "target": target, "version": WORK_ITEM_ACTIONS_VERSION} for spec in [*specs, _CLOSE]]


def find_work_item_action(item: Mapping[str, Any], action_id: str) -> dict[str, Any] | None:
    return next((spec for spec in work_item_actions(item) if spec["action_id"] == action_id), None)
