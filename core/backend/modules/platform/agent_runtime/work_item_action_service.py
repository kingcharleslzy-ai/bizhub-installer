"""待办处理的唯一入口：网页卡片、微信回复、外部 Agent 转交、总监对话都调这里。

``preview -> apply -> readback``：预览只读、给出这一刻的指纹；执行时必须带回预览指纹，
待办或它背后的正式数据在这期间变了就拒绝。真正写不写库、写什么，由各类待办自己的 Owner 决定：

- 微信待审：所有者点的处理本身就是答复（登录身份 + 预览指纹），走答复执行；
- 邮件待审：邮件审核 Owner（“已读，不用写库”即它的“跳过”终态）；
- 沟通待办（数据已处理完、对方在等回信）：已回复/无需回复由渠道 Owner 记沟通关闭，回读不再待回复；
  “交给值班台”落在大屏那条待回复提醒的观察上；
- 关注事项：关注反馈 Owner；
- 业务异常：“没问题，按原样”“交给值班台”走关注反馈 Owner；要改数由值班台问一句、按所有者的话办；
- 编号待办（ERPNext ToDo）：转为关注（``as_is``）、转为异常（``restore``）、结案走 ``resolve_native_todo``，
  在待办上当场改分类标签并回读，巡检同步不会刷回去；
- 结案（每一行都有）：写原因结掉这一轮，记在工作事项投影的结案记录里，挂着的值班台案件
  一并手动结案；不改业务数据，来源出新版本时这一行重新出现。
"""

from __future__ import annotations

from backend.modules.platform.agent_attention.public import require_mail_channel

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import get_runtime_registry
from backend.config import settings
from backend.modules.platform.agent_attention.public import (
    attention_policy,
    close_work_item,
    find_work_item_action,
    read_work_queue,
    resolve_native_todo,
    sync_attention_todos,
)
from .review_todo_store import WechatReview, get_wechat_review

WORK_ITEM_ACTION_SCHEMA_VERSION = "work_item_action.v2"
_AI_PATROL_CAPABILITY = "attention.ai_patrol.platform.message_operations"
_MAX_NOTE_LENGTH = 1000


class WorkItemActionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _ai_patrol(symbol: str) -> Any:
    return get_runtime_registry().resolve_capability(_AI_PATROL_CAPABILITY, symbol)


def _digest(content: Any, length: int = 32) -> str:
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:length]


def _item_id(item_key: str, prefix: str) -> int:
    raw = item_key[len(prefix):]
    if not raw.isdigit() or int(raw) <= 0:
        raise WorkItemActionError("work_item_key_invalid", f"待办编号不对：{item_key}")
    return int(raw)


async def _wechat_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    review_id = _item_id(item_key, "review:wechat:")
    review = await get_wechat_review(review_id)
    if review is None or review.review_status != "pending":
        raise WorkItemActionError("work_item_not_open", "这条待审已经处理过了，请刷新")
    return {
        "kind": "review",
        "item_key": item_key,
        "state_version": f"{review.id}:{review.review_status}:{_digest(review.suggested_data_json or '')}",
        "_review": review,
        "_event_key": f"wechat-review:{review_id}",
    }


async def _mail_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    if attention_policy().mail_channel is None:
        raise WorkItemActionError("work_item_owner_missing", "本企业没有邮件功能")
    message_key, separator, requested_round = item_key.removeprefix("review:mail:").partition(":")
    message_id = _item_id(message_key, "")
    message = next(iter(await require_mail_channel().read_messages(db, message_ids=[message_id])), None)
    open_statuses = set(attention_policy().open_mail_review_statuses or ())
    if message is None or message.review_status not in open_statuses:
        raise WorkItemActionError("work_item_not_open", "这封邮件已经处理过了，请刷新")
    updated = message.updated_at.isoformat() if message.updated_at else ""
    # 这一轮 = 这封邮件最新一份还在待审的代理审核单（与“要你处理”那一行同一口径）。
    rounds = await require_mail_channel().read_reviews(
        db, message_ids=[message_id], source="agent", statuses=["needs_review"], limit=10_000)
    review_round = rounds[0].id if rounds else None
    if separator and _item_id(requested_round, "") != review_round:
        raise WorkItemActionError("work_item_not_open", "这张邮件待审已变更，请刷新")
    return {
        "kind": "review",
        "item_key": item_key,
        "source_identity": {"review_round": review_round},
        "state_version": f"{message.id}:{message.review_status}:{review_round}:{updated}",
        "_message_id": int(message.id),
        "_event_key": f"mail-review:{message_id}:{review_round or message.review_status}",
    }


async def _anomaly_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    queue = await read_work_queue(db, item_key=item_key)
    item = next((row for row in queue.get("items") or []
                 if row.get("item_key") == item_key and row.get("kind") == "anomaly"), None)
    if item is None or item.get("lifecycle_status") == "resolved":
        raise WorkItemActionError("work_item_not_open", "这条异常已经不在了，请刷新")
    return {
        **item,
        "state_version": _digest([item_key, item.get("source_updated_at"), item.get("answer_binding")]),
    }


async def _duty_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    """值班台正在问的那一行（现读任务板）；所有者已回话或值班台不再等，就不能再答。"""
    queue = await read_work_queue(db, item_key=item_key)
    item = next((row for row in queue.get("items") or []
                 if row.get("item_key") == item_key and row.get("duty_question")), None)
    if item is None:
        raise WorkItemActionError("work_item_not_open", "值班台已经不在等这个回答了，请刷新")
    return {**item, "state_version": _digest([item_key, item["duty_question"]])}


async def _open_followup_ids(db: AsyncSession, channel: str) -> set[int]:
    """渠道 Owner 现在算作待回复的那几封（与计数、大屏同一份），直接读正式来源，不读快照。"""

    followups = attention_policy().communication_followups
    if followups is None:
        raise WorkItemActionError("work_item_owner_missing", "这个渠道没有启用")
    return {int(row["source_id"]) for row in await followups(db) if str(row["channel"]) == channel}


async def _followup_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    _, channel, raw_id = (item_key.split(":", 2) + ["", ""])[:3]
    source_id = _item_id(raw_id, "")
    queue = await read_work_queue(db, item_key=item_key)
    item = next((row for row in queue.get("items") or [] if row.get("item_key") == item_key), None)
    if item is None or source_id not in await _open_followup_ids(db, channel):
        raise WorkItemActionError("work_item_not_open", "这条已经不用回复了，请刷新")
    return {**item, "state_version": _digest([item_key, item.get("source_updated_at")]),
            "_channel": channel, "_source_id": source_id}


async def _duty_control_item() -> dict[str, Any]:
    """值班开关这一“件”：现读开关；读不到不出卡（调度那头读不到同样按暂停处理）。"""
    from backend.modules.platform.agent_attention.public import DUTY_CONTROL_ITEM_KEY
    from .group_agent_runtime_service import read_duty_control

    try:
        control = await read_duty_control()
    except Exception as exc:  # noqa: BLE001
        raise WorkItemActionError("work_item_owner_missing", "值班开关现在读不到，没法暂停或恢复") from exc
    return {"kind": "control", "item_key": DUTY_CONTROL_ITEM_KEY, "control_state": control["state"],
            "state_version": control["version"], "_control": control}


async def _resolve_item(db: AsyncSession, item_key: str) -> dict[str, Any]:
    key = str(item_key or "").strip()
    if key.startswith("control:"):
        from backend.modules.platform.agent_attention.public import DUTY_CONTROL_ITEM_KEY

        if key != DUTY_CONTROL_ITEM_KEY or not settings.generic_runtime:
            raise WorkItemActionError("work_item_kind_unsupported", "这类待办还不能在这里处理")
        return await _duty_control_item()
    if ":erpnext:" in key:
        queue = await read_work_queue(db, item_key=key)
        item = next(iter(queue["items"]), None)
        if item is None or not (item.get("source_identity") or {}).get("todo_key"):
            raise WorkItemActionError("work_item_not_open", "这条待办已经不在了，请刷新")
        return {**item, "state_version": _digest([key, item["source_updated_at"], item["source_identity"]])}
    if key.startswith("reply:"):
        return await _followup_item(db, key)
    if key.startswith("review:wechat:"):
        return await _wechat_item(db, key)
    if key.startswith("review:mail:"):
        return await _mail_item(db, key)
    if key.startswith("anomaly:"):
        return await _anomaly_item(db, key)
    if key.startswith("duty:duty:"):
        queue = await read_work_queue(db, item_key=key)
        item = next((row for row in queue["items"] if row["item_key"] == key and row["kind"] == "duty"), None)
        if item is not None:
            return {**item, "state_version": _digest(item["source_identity"])}
    raise WorkItemActionError("work_item_kind_unsupported", "这类待办还不能在这里处理")


def _clean_note(note: str | None) -> str:
    text = str(note or "").strip()
    if len(text) > _MAX_NOTE_LENGTH:
        raise WorkItemActionError("work_item_note_too_long", "补充的话太长了")
    return text


def _preview_hash(item: dict[str, Any], action_id: str, note: str) -> str:
    return _digest({"item_key": item["item_key"], "action_id": action_id, "state_version": item["state_version"],
                    "note": note})


# 沟通待办的两个处理：点了就由渠道 Owner 记沟通关闭。
_FOLLOWUP_OUTCOMES = frozenset({"replied", "not_needed"})


async def _prepare(db: AsyncSession, *, item_key: str, action_id: str, note: str | None) -> dict[str, Any]:
    item = await (_duty_item(db, item_key) if action_id == "answer_duty" else _resolve_item(db, item_key))
    spec = find_work_item_action(item, action_id)
    if spec is None or spec["kind"] == "client":
        raise WorkItemActionError("work_item_action_unavailable", "这条待办现在不能这样处理")
    clean_note = _clean_note(note)
    if spec.get("needs_note") and not clean_note:
        raise WorkItemActionError("work_item_note_required", "请补一句话")
    changes = ([{"label": "回复对方", "before": "待回复", "after": spec["label"]}]
               if spec["target"] == "communication_followup" and action_id in _FOLLOWUP_OUTCOMES else [])
    if action_id == "rerun_hint":
        changes = _rerun_changes(item)
    elif action_id in ("pause_duty", "resume_duty"):
        changes = await _control_changes(db, item, action_id)
    return {"item": item, "spec": spec, "note": clean_note, "changes": changes,
            "preview_hash": _preview_hash(item, action_id, clean_note)}


def _rerun_changes(item: dict[str, Any]) -> list[dict[str, str]]:
    """带提示重读的确认卡：先核有原件，再写清会发生什么（拒绝无原件）。"""
    review = item.get("_review")
    source = (int(review.wechat_message_id) if review is not None and review.wechat_message_id
              else item.get("_message_id"))
    if not source:
        raise WorkItemActionError("work_item_source_missing", "这一件没有原件可重读")
    return [{"label": "重读", "before": "待审", "after": "交值班台，让员工带这句提示重读这一件（约 1 次模型调用）"},
            {"label": "结果", "before": "", "after": "只出待你确认的新候选，不直接改账"}]


async def _control_changes(db: AsyncSession, item: dict[str, Any], action_id: str) -> list[dict[str, str]]:
    pause = action_id == "pause_duty"
    control = item["_control"]
    by = f"（{control['signer']} 暂停）" if control.get("signer") and control["state"] == "paused" else ""
    return [{"label": "值班", "before": ("已暂停领新件" + by) if control["state"] == "paused" else "照常领件",
             "after": "暂停领新件，手上这件照常收尾" if pause else "按原有授权恢复领件"}]


async def preview_work_item_action(
    db: AsyncSession, *, item_key: str, action_id: str, note: str | None = None,
) -> dict[str, Any]:
    """只读：这条待办现在能不能做这个处理、做了会怎样，以及执行时要带回的指纹。"""

    prepared = await _prepare(db, item_key=item_key, action_id=action_id, note=note)
    spec = prepared["spec"]
    return {
        "schema_version": WORK_ITEM_ACTION_SCHEMA_VERSION,
        "item_key": prepared["item"]["item_key"],
        "action": {key: spec[key] for key in ("action_id", "label", "kind", "writes", "target")},
        "changes": prepared["changes"],
        "preview_hash": prepared["preview_hash"],
    }


def _answer_text(spec: dict[str, Any], note: str) -> str:
    return f"{spec['label']}：{note}" if note else spec["label"]


async def _apply_wechat(
    db: AsyncSession, *, prepared: dict[str, Any], source: str, actor: str, relay: dict[str, Any] | None,
) -> dict[str, Any]:
    from .answered_review_execution_service import execute_answered_wechat_review
    from .original_source_read import load_source_message
    from .business_agent_owner_execution import refresh_promotion_presentations_after_commit

    item, spec, note = prepared["item"], prepared["spec"], prepared["note"]
    review: WechatReview = item["_review"]
    answer_text = _answer_text(spec, note)
    # 所有者点的处理本身就是答复。
    answer_id = f"work-item:{prepared['preview_hash'][:24]}"
    owner_action = {"actor": actor, "preview_hash": prepared["preview_hash"]}
    if relay:
        answer_text = f"{answer_text}（{relay['basis']}）"
    resolution: dict[str, Any] = {"record_type": str(review.suggested_type or "")}
    if spec["action_id"] == "apply_as_is":
        resolution.update(disposition="apply", confirm_as_is=True)
    else:
        resolution.update(disposition="ignore_source")
    result = await execute_answered_wechat_review(
        db, event_key=item["_event_key"], review_id=int(review.id),
        source_message_id=int(review.wechat_message_id), answer_id=answer_id,
        answer_text=answer_text, resolution=resolution, owner_action=owner_action,
    )
    await db.commit()
    await sync_attention_todos(db, record_type=resolution["record_type"])
    message = await load_source_message(db, int(review.wechat_message_id))
    if message is not None:
        await refresh_promotion_presentations_after_commit(db, source_ids=(int(message.id),))
    return {
        "status": result.get("status"),
        "answer_id": answer_id,
        "readback": {
            "review_status": result.get("review_status"),
            "formal_readback_verified": result.get("formal_readback_verified"),
        },
        "owner_result": result,
    }


async def _apply_mail(
    db: AsyncSession, *, prepared: dict[str, Any], actor: str, relay: dict[str, Any] | None,
) -> dict[str, Any]:
    item, note, spec = prepared["item"], prepared["note"], prepared["spec"]
    settle = attention_policy().settle_mail_review
    if settle is None:
        raise WorkItemActionError("work_item_owner_missing", "邮件模块没有启用")
    apply = spec["action_id"] == "apply_as_is"
    notes = note or ("所有者确认按原样入账" if apply else "所有者已读，不用写库")
    if relay:
        notes = f"{notes}（{relay['basis']}）"
    result = await settle(db, message_id=item["_message_id"], review_status="approved" if apply else "skipped",
                          actor=actor, notes=notes)
    message = next(iter(await require_mail_channel().read_messages(db, message_ids=[item["_message_id"]])), None)
    status = message.review_status if message is not None else None
    verified = status in ({"approved", "applied"} if apply else {"skipped"})
    return {"status": "applied" if verified else "still_blocked",
            "readback": {"review_status": status, "verified": verified}, "owner_result": result}


async def _apply_followup(
    db: AsyncSession, *, prepared: dict[str, Any], actor: str, source: str, relay: dict[str, Any] | None,
) -> dict[str, Any]:
    item, spec, note = (prepared[key] for key in ("item", "spec", "note"))
    quote = f"（{relay['basis']}）" if relay else ""
    result = await attention_policy().close_communication_followup(
        db, channel=item["_channel"], source_id=item["_source_id"], outcome=spec["action_id"], actor=actor,
        notes=f"所有者在待办卡片上选：{spec['label']}{quote}",
    )
    closed = item["_source_id"] not in await _open_followup_ids(db, item["_channel"])
    return {"status": "applied" if closed else "still_blocked", "changes": prepared["changes"],
            "readback": {"closed": closed, "verified": closed}, "owner_result": result}


async def _apply_native_todo(db, *, prepared, actor, source, relay):
    item, spec, note = (prepared[key] for key in ("item", "spec", "note"))
    if relay:
        note += f"（{relay['basis']}）"
    identity = item["source_identity"]
    if spec["action_id"] == "handoff":
        recorded = await _ai_patrol("record_owner_words")(
            db, event_key=item["subject_keys"][0], words=note, channel=source, actor=actor,
            item_key=item["item_key"], owner_relay=relay, decision_id=prepared["preview_hash"],
        )
        return {"status": "handed_off", "readback": {"owner_words": recorded}}
    outcome = {"as_is": "watch", "restore": "restore", "close": "close"}[spec["action_id"]]
    if outcome == "restore" and not note:
        # 转为异常原因可不写，但待办下要留一句痕（扩展包记成“转为异常：<原因>”）。
        note = "所有者点的，没写原因"
    try:
        readback = await resolve_native_todo(identity["todo_key"], outcome=outcome, note=note,
                                             opened_at=identity["opened_at"], modified=item["source_updated_at"])
    except ValueError as exc:
        raise WorkItemActionError("work_item_not_open", str(exc)) from exc
    return {"status": "applied" if readback["verified"] else "still_blocked", "readback": readback}


async def _apply_close(
    db: AsyncSession, *, prepared: dict[str, Any], actor: str, relay: dict[str, Any] | None,
) -> dict[str, Any]:
    item, note = prepared["item"], prepared["note"]
    if relay:
        note = f"{note}（{relay['basis']}）"
    queue = await read_work_queue(db, item_key=item["item_key"])
    row = next((entry for entry in queue.get("items") or [] if entry.get("item_key") == item["item_key"]), None)
    if row is None:
        raise WorkItemActionError("work_item_not_open", "这件事已经不在了，请刷新")
    await close_work_item(db, item=row, note=note, actor=actor)
    await db.commit()
    after = await read_work_queue(db, item_key=item["item_key"])
    gone = not any(entry.get("item_key") == item["item_key"] for entry in after.get("items") or [])
    return {"status": "applied", "readback": {"closed": gone, "verified": gone}}


async def _apply_duty_control(*, prepared: dict[str, Any], actor: str) -> dict[str, Any]:
    """暂停或恢复：签发人取服务端核过的登录人；开关在预演之后变过就拒绝（写入时再核一次版本）。"""
    from .group_agent_runtime_service import write_duty_control

    pause = prepared["spec"]["action_id"] == "pause_duty"
    try:
        saved = await write_duty_control(state="paused" if pause else "running", signer=actor,
                                         reason=prepared["note"], expected_version=prepared["item"]["state_version"])
    except ValueError as exc:
        raise WorkItemActionError("work_item_preview_mismatch", str(exc)) from exc
    return {"status": "applied", "readback": {"control": saved, "verified": True}}


async def apply_work_item_action(
    db: AsyncSession,
    *,
    item_key: str,
    action_id: str,
    expected_preview_hash: str,
    actor: str,
    source: str,
    note: str | None = None,
    relay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """执行一条待办处理：必须带回预览指纹；转交（``relay``）时记下 Agent 名和所有者原话。

    转交的署名与统一更正入口同一处（``relay_attribution``）。待办处理是所有者的处理（答复、交值班台的话
    进“所有者的话”收件箱），只收调用方明说是所有者为这件事说的原话（``requested_by="owner"``）；
    别人的单子、拿通用规矩办某一件的，走统一更正入口或值班台，不在这里转交。
    """

    if relay:
        from backend.modules.platform.evidence.public import (
            OWNER_AGENT_EDITOR_PREFIX, BusinessEditError, relay_attribution,
        )

        try:
            editor, basis = await relay_attribution(
                db, relay_agent=str(relay.get("agent") or ""), owner_quote=str(relay.get("owner_quote") or ""),
                evidence_message_ids=None, action="转交", requested_by=relay.get("requested_by"))
        except BusinessEditError as exc:
            raise WorkItemActionError("work_item_relay_invalid", str(exc)) from exc
        if not editor.startswith(f"{OWNER_AGENT_EDITOR_PREFIX}:"):
            raise WorkItemActionError(
                "work_item_relay_not_owner",
                "待办处理只转交所有者为这件事说的原话（requested_by=owner）；别人的单子或套用通用规矩的，"
                "走统一更正入口或值班台")
        relay = {**relay, "agent": editor.split(":", 1)[1], "basis": basis}
        actor = editor
        source = OWNER_AGENT_EDITOR_PREFIX
    prepared = await _prepare(db, item_key=item_key, action_id=action_id, note=note)
    if str(expected_preview_hash or "").strip() != prepared["preview_hash"]:
        raise WorkItemActionError("work_item_preview_mismatch", "这条待办刚变过，请刷新后再处理")
    target = prepared["spec"]["target"]
    if (target == "duty_control" or action_id == "rerun_hint") and relay is None:
        # 暂停/恢复值班、带提示重读是本人确认的提议：页面上只认本人登录会话，接口钥匙不能替所有者点确认。
        from backend.routers.auth import current_request_is_personal_session

        if not current_request_is_personal_session():
            raise WorkItemActionError("work_item_needs_session", "请本人登录后在页面上确认")
    if target == "duty_control":
        result = await _apply_duty_control(prepared=prepared, actor=actor)
    elif action_id == "rerun_hint":
        item = prepared["item"]
        try:
            recorded = await _ai_patrol("record_owner_words")(
                db, event_key=item["_event_key"], channel=source, actor=actor, item_key=item_key, owner_relay=relay,
                words=f"请带这句提示重读这一件，只出待确认的新候选，不直接改账：{prepared['note']}"
                      + (f"（{relay['basis']}）" if relay else ""),
                decision_id=prepared["preview_hash"], request="rerun_hint",
            )
        except ValueError as exc:
            raise WorkItemActionError("work_item_rerun_pending", str(exc)) from exc
        result = {"status": "handed_off", "readback": {"owner_words": recorded}}
    elif target == "native_todo" and action_id != "answer_duty":
        result = await _apply_native_todo(db, prepared=prepared, actor=actor, source=source, relay=relay)
    elif prepared["spec"]["action_id"] == "close":
        result = await _apply_close(db, prepared=prepared, actor=actor, relay=relay)
    elif action_id == "answer_duty" or (action_id == "handoff" and target in {"duty_task", "wechat_review", "mail_review"}):
        # 所有者回值班台的那句话，原话进“所有者的话”收件箱，挂到值班台问的那件事上。
        item = prepared["item"]
        event_key = ((item.get("duty_question") or {}).get("event_key") or item.get("_event_key")
                     or item["source_identity"]["duty_event_key"])
        recorded = await _ai_patrol("record_owner_words")(
            db, event_key=event_key, channel=source, actor=actor,
            item_key=item_key, owner_relay=relay, decision_id=prepared["preview_hash"],
            words=prepared["note"] + (f"（{relay['basis']}）"
                                      if relay else ""),
        )
        result = {"status": "handed_off", "readback": {"owner_words": recorded}}
    elif target == "wechat_review":
        result = await _apply_wechat(db, prepared=prepared, source=source, actor=actor, relay=relay)
    elif target == "mail_review":
        result = await _apply_mail(db, prepared=prepared, actor=actor, relay=relay)
    elif target == "communication_followup":
        result = await _apply_followup(db, prepared=prepared, actor=actor, source=source, relay=relay)
    else:
        raise WorkItemActionError("work_item_kind_unsupported", "这类待办需要从负责方入口处理")
    # 本进程刚办完一条：给人看的队列和消息列表下次现算，不再先给办之前那份。
    from backend.kernel.runtime.public import forget_summaries

    forget_summaries()
    spec = prepared["spec"]
    return {
        "schema_version": WORK_ITEM_ACTION_SCHEMA_VERSION,
        "item_key": item_key,
        "action": {key: spec[key] for key in ("action_id", "label", "kind", "writes", "target")},
        "actor": actor,
        "source": source,
        # 网页据此判断工作队列快照是否已按这次处理重算（快照生成时间晚于它）。
        "applied_at": datetime.now(timezone.utc).isoformat(),
        **result,
    }


async def run_owner_work_item_action_relay(
    session_factory: Any,
    *,
    item_key: str,
    action_id: str,
    note: Any = None,
    mode: str = "preview",
    owner_quote: str,
    relay_agent: str,
    relay_session_ref: str | None = None,
    expected_preview_hash: str | None = None,
    requested_by: str | None = None,
) -> dict[str, Any]:
    """待办处理转交的事务编排入口（MCP 与云端值班台进程内直调共用）。"""

    if mode not in {"preview", "apply"}:
        raise WorkItemActionError("mode_invalid", "mode must be preview or apply")
    if not str(owner_quote or "").strip() or not str(relay_agent or "").strip():
        raise WorkItemActionError(
            "quote_missing",
            "owner_quote and relay_agent must name the owner's own words and this agent",
        )
    if mode == "apply" and not str(expected_preview_hash or "").strip():
        raise WorkItemActionError(
            "preview_required",
            "run mode=preview first and pass its preview_hash as expected_preview_hash",
        )
    relay = {
        "agent": str(relay_agent or ""),
        "owner_quote": str(owner_quote or ""),
        "session_ref": str(relay_session_ref or "") or None,
        "requested_by": str(requested_by or "") or None,
    }
    async with session_factory() as session:
        try:
            if mode == "preview":
                result = await preview_work_item_action(
                    session,
                    item_key=str(item_key or ""),
                    action_id=str(action_id or ""),
                    note=note,
                )
                await session.rollback()
            else:
                result = await apply_work_item_action(
                    session,
                    item_key=str(item_key or ""),
                    action_id=str(action_id or ""),
                    note=note,
                    expected_preview_hash=str(expected_preview_hash or ""),
                    actor="owner_via_agent",
                    source="owner_via_agent",
                    relay=relay,
                )
        except WorkItemActionError:
            await session.rollback()
            raise
        except (ValueError, LookupError, RuntimeError) as exc:
            await session.rollback()
            raise WorkItemActionError("rejected", str(exc)) from exc
    return result
