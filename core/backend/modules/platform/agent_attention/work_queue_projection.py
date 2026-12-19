"""Current numbered business ToDos, read-message reviews and duty progress."""

from __future__ import annotations

from contextlib import nullcontext

from backend.modules.platform.agent_attention.public import require_mail_channel

import asyncio
import hashlib
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import AsyncReadModelCache, current_acting_agent, decode_comment_payload
from backend.kernel.runtime.public import find_crystal_ids
from .work_item_actions import (
    work_item_actions,
)

from .attention_policy import attention_policy, attention_runtime_registry
from .attention_rule_catalog import annotate_rule_catalog, group_attention_items, module_label, module_route
from .current_anomaly_projection_service import current_anomaly_identity_count

WORK_QUEUE_SCHEMA_VERSION = "work_queue_item.v1"
WORK_QUEUE_RESPONSE_SCHEMA_VERSION = "work_queue.response.v1"

WORK_QUEUE_KINDS = ("anomaly", "attention", "todo", "review")
HANDED_TO_DUTY_DESK = "handed_to_duty_desk"
_STAMP = re.compile(r"\d{4}-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})")


def _iso(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _text(value: Any, *, limit: int = 200) -> str:
    text = str(value or "").strip()
    return text[:limit]


# Pure rule-code / internal-key text (``rough_sale_detail_pending``,
# ``bizhub.sales.x.v1``, ``OCCURRENCE_KEY:…``) is an action identity, never an
# outward reason or title (#877/#936 之后持续关注行曾把它带进标题)。
_RULE_CODE_TEXT = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*$")
_INTERNAL_MARKERS = ("OCCURRENCE_KEY", "occ:")


def _human_text(value: Any, *, limit: int = 200) -> str:
    text = _text(value, limit=limit)
    if not text:
        return ""
    if any(marker in text for marker in _INTERNAL_MARKERS):
        return ""
    return "" if _RULE_CODE_TEXT.fullmatch(text) else text


def _next_human_text(*candidates: Any) -> str:
    for candidate in candidates:
        text = _human_text(candidate)
        if text:
            return text
    return ""


def _drop_subject_head(subject_label: str, text: str) -> str:
    """Drop a leading ``主体：`` head the text inherited from an older title."""

    if subject_label and text.startswith(subject_label):
        remainder = text[len(subject_label):]
        if remainder[:1] in {"：", ":", "，", ",", "、"}:
            return remainder.lstrip(" ：:，,、")
    return text


def _title_text(subject_label: str, reason: str) -> str:
    """One outward title ``主体：原因`` with the subject never repeated twice."""

    if not reason:
        return subject_label
    if not subject_label:
        return reason
    # An older title shape ``主体：原因`` survives inside fact_text; drop that
    # repeated subject head before composing, so the subject shows once.
    text = _drop_subject_head(subject_label, reason)
    if subject_label in text:
        return text
    # W71：label 与 reason 共用同一「日期＋主体」标题头（如「8/19 某某外发单（…）」）
    # 时，标题只保留简短 label 这一句；原因全文由条目正文/what_happened_zh 承载，
    # 不再把同一个头拼两遍。
    head, colon, _tail = subject_label.partition("：")
    if colon and len(head.strip()) >= 4 and text.startswith(head) and text[len(head):][:1] in {"：", ":"}:
        return subject_label
    # A snapshot subject often carries a ``规则标签 · 业务主体`` head while the
    # current reason starts with the same business subject.  The title keeps
    # only the repeated business segment and drops it from the reason head.
    segments = [segment.strip() for segment in subject_label.split("·") if segment.strip()]
    for start in range(1, len(segments)):
        tail = " · ".join(segments[start:])
        if text.startswith(tail):
            remainder = text[len(tail):].lstrip(" ：:，,、")
            return f"{tail}：{remainder}" if remainder else tail
    # The reason may also open with the subject's business identifier (crystal
    # number, PO number); Chinese-only words are never mistaken for one.
    for head in (subject_label, *segments):
        token = head.split(" ", 1)[0] if " " in head else ""
        if token and re.search(r"[0-9A-Za-z]", token) and text.startswith(token):
            remainder = text[len(token):].lstrip(" ：:，,、")
            return f"{subject_label}：{remainder}" if remainder else subject_label
    return f"{subject_label}：{text}"


def _make_item(
    *,
    kind: str,
    item_key: str,
    owner_module_id: str,
    source_ref: str,
    occurrence_key: str | None = None,
    incident_seq: int | None = None,
    subject_refs: list[str] | None = None,
    subject_items: list[dict[str, Any]] | None = None,
    subject_count: int | None = None,
    subject_label: str = "",
    layer: str = "business_anomaly",
    presentation_modules: list[str] | None = None,
    source_state: str = "open",
    lifecycle_status: str = "open",
    severity: str = "warning",
    priority_score: int = 0,
    feedback_status: str = "",
    notification_class: str = "dashboard_only",
    reason: str = "",
    anomaly_type: str = "",
    note: str | None = None,
    evidence_refs: list[str] | None = None,
    close_rule: Any = "",
    route: str = settings.ops_attention_route,
    source_updated_at: str = "",
    observed_at: str = "",
    human_answer_id: int | None = None,
    delivery_fingerprint: str | None = None,
    standing_policy_ref: str | None = None,
    source_identity: dict[str, Any] | None = None,
    answer_binding: dict[str, Any] | None = None,
    execution_progress: list[dict[str, Any]] | None = None,
    retained_context: dict[str, Any] | None = None,
    subject_keys: list[str] | None = None,
) -> dict[str, Any]:
    # The one outward title every consumer shows: "主体：原因".  Callers pass
    # a readable_subject_label; subject_refs stay action identities.  Rule
    # codes and internal keys never survive into outward copy.
    reason = _human_text(reason)
    reason = _drop_subject_head(subject_label, reason)
    if note:
        note = _human_text(note) or None
    title = _title_text(subject_label, reason)
    return {
        "schema_version": WORK_QUEUE_SCHEMA_VERSION,
        "kind": kind,
        "item_key": item_key,
        "owner_module_id": owner_module_id,
        "source_ref": source_ref,
        "occurrence_key": occurrence_key,
        "incident_seq": incident_seq,
        "subject_refs": [str(ref) for ref in (subject_refs or []) if str(ref).strip()],
        "subject_items": list(subject_items or []),
        "subject_count": max(0, int(subject_count if subject_count is not None else len(subject_refs or []))),
        "subject_label": subject_label,
        "title": title,
        "layer": layer,
        "presentation_modules": list(dict.fromkeys(str(value) for value in (presentation_modules or []) if str(value).strip())),
        "source_state": source_state,
        "lifecycle_status": lifecycle_status,
        "severity": severity,
        "priority_score": priority_score,
        "feedback_status": feedback_status,
        "notification_class": notification_class,
        "reason": reason,
        # Formal anomaly rule type (``cutting_idle``, ``early_terminal`` …) so
        # narrow surfaces can fold same-cause rows into one line instead of
        # listing every subject.
        "anomaly_type": anomaly_type,
        "note": note,
        "evidence_refs": [str(ref) for ref in (evidence_refs or []) if str(ref).strip()],
        "close_rule": close_rule,
        "route": route,
        "source_updated_at": source_updated_at,
        "observed_at": observed_at,
        "human_answer_id": human_answer_id,
        "delivery_fingerprint": delivery_fingerprint,
        "standing_policy_ref": standing_policy_ref,
        "source_identity": source_identity or {"status": "known", "source_ref": source_ref},
        "answer_binding": answer_binding or {},
        "execution_progress": list(execution_progress or []),
        "retained_context": dict(retained_context or {}),
        # 这一行是哪件事：来源在收集时就给定的正式身份（消息、邮件、关注、异常发生），
        # 值班台案件带的是它所办那件事的身份；同一身份就是同一件事。
        "subject_keys": list(dict.fromkeys(str(key) for key in (subject_keys or []) if str(key).strip())),
    }


def _short_stamp(value: Any) -> str:
    match = _STAMP.search(str(value or ""))
    return f"{int(match[1])}/{int(match[2])} {match[3]}:{match[4]}" if match else ""


def _review_question(payload: Any) -> str:
    """待审消息要你定的那件事：审核说明里的“要确认什么”。"""

    explanation = payload.get("case_explanation") if isinstance(payload, Mapping) else None
    needed = _text(explanation.get("decision_needed_zh")) if isinstance(explanation, Mapping) else ""
    question = needed.removeprefix("只需")
    if not question and isinstance(payload, Mapping) and payload.get("schema_version") == "business_agent_review.v2":
        question = "；".join(_text(risk.get("audit_note_zh") or risk.get("risk_title_zh")).removeprefix("系统说明：")
                            for risk in payload.get("risks", []) if isinstance(risk, Mapping))
    return question or "这条消息要你确认"


async def collect_work_queue_review_items(
    db: AsyncSession, *, observed_at: str = ""
) -> list[dict[str, Any]]:
    """Project the current pending WeChat parse and customer mail reviews."""

    items: list[dict[str, Any]] = []
    # 待审在 ERPNext 待办上（读单平台层的存取口；它依赖本模块，经它登记的组合能力取）。
    review_store = attention_runtime_registry().resolve_capability("platform.agent_runtime.composition", "review_todo_store")
    pending_reviews = await review_store.list_reviews(review_store.WECHAT, statuses=["pending"], newest_first=True)
    # 群消息在消息口（来源模块依赖本模块，经它登记的组合能力取）；找不到来源消息的待审单不列（同原来的连查）。
    messages = await attention_runtime_registry().resolve_capability(
        "platform.source_ingress.composition", "message_store",
    ).get_messages(int(review.wechat_message_id) for review in pending_reviews) if pending_reviews else {}
    wechat_rows = [(review, messages[int(review.wechat_message_id)]) for review in pending_reviews
                   if int(review.wechat_message_id) in messages]
    for review, message in wechat_rows:
        try:
            review_payload = json.loads(review.suggested_data_json or "{}")
        except (TypeError, ValueError):
            review_payload = {}
        items.append(
            _make_item(
                kind="review",
                item_key=f"review:wechat:{review.id}",
                    subject_keys=[f"wechat_parse_review:{review.id}"],
                owner_module_id="wechat",
                source_ref=f"wechat_parse_review:{review.id}",
                subject_refs=[],
                layer="workflow_wait",
                presentation_modules=["wechat"],
                source_state="pending",
                lifecycle_status="open",
                severity="warning",
                priority_score=200,
                subject_label=" ".join(part for part in (
                    _text(message.group_name, limit=60), _short_stamp(message.occurred_at)) if part),
                reason=_review_question(review_payload),
                evidence_refs=[f"wechat_parse_review:{review.id}", f"wechat_message:{message.id}"],
                route="/messages",
                source_identity={"status": "known", "source_ref": f"wechat_parse_review:{review.id}",
                                 "review_id": review.id, "message_id": message.id,
                                 "review_version": _iso(review.created_at)},
                # 微信待审由值班台接手（先看原图、能办就办），要你定的由值班台问一句才进“要你处理”。
                answer_binding={"requires_judgment": False, "target": "wechat_review", "review_id": review.id,
                                "status": HANDED_TO_DUTY_DESK},
                source_updated_at=_iso(review.created_at),
                observed_at=observed_at,
            )
        )

    mail_policy = attention_policy()
    open_statuses = tuple(mail_policy.open_mail_review_statuses)
    mail_rows = await mail_policy.open_mail_review_rows(db, limit=None)
    if mail_rows:
        decision_rows = await require_mail_channel().read_reviews(db, message_ids=[row.id for row in mail_rows])
        latest_decision_by_message = {}
        for decision in decision_rows:
            latest_decision_by_message.setdefault(decision.mail_message_id, decision)
        for row in mail_rows:
            decision = latest_decision_by_message.get(row.id)
            # Historical decisions never reopen a terminal message review; only
            # the message's current review status decides pending work.
            if decision is not None and decision.decision_status not in open_statuses:
                continue
            items.append(
                _make_item(
                    kind="review",
                    item_key=f"review:mail:{row.id}",
                    subject_keys=[f"mail-review:{row.id}:{decision.id if decision and decision.source == 'agent' else row.review_status}"],
                    owner_module_id="mail",
                    source_ref=f"mail_message:{row.id}",
                    subject_refs=[],
                    layer="workflow_wait",
                    presentation_modules=["mail"],
                    source_state=str(decision.decision_status if decision else row.review_status),
                    lifecycle_status="open",
                    severity="warning",
                    priority_score=200,
                    subject_label=f"邮件「{_text(row.subject or row.external_message_id, limit=60)}」",
                    reason=_text(row.review_reason) or "要你看一下",
                    evidence_refs=[
                        f"mail_message:{row.id}",
                        f"mail_review_decision:{decision.id}" if decision else "",
                    ],
                    route="/messages",
                    source_identity={"status": "known", "source_ref": f"mail_message:{row.id}",
                                     "review_version": str(decision.id) if decision else _iso(row.updated_at),
                                     "review_round": decision.id if decision is not None and decision.source == "agent"
                                     and decision.decision_status == "needs_review" else None},
                    answer_binding={"requires_judgment": True, "target": "mail_review",
                                    "status": "review_editor"},
                    source_updated_at=_iso(row.updated_at or row.received_at),
                    observed_at=observed_at,
                )
            )

    # 沟通待办与数据处理分开：数据处理完、对方还在等我方回信的，一封一张“回复了吗”卡。
    # 数据还在待审的先答那张，处理完再出这张。
    followups = mail_policy.communication_followups
    open_reviews = {item["source_ref"] for item in items}
    # 点了“交给值班台”的待回复卡已交给值班台（同微信待审）：等值班台。待回复卡本身都在“进度”
    # （值班台在卡下问了才进“要你处理”，见 ``_classify_item``）。
    handed_off_replies = set() if _duty_desk_absent() else {
        str(item_key) for comment in await _queue_resident_comments("owner_words", scope="codex_patrol", contains="reply:")
        if str(item_key := (comment["action_result"] or {}).get("item_key") or "").startswith("reply:")
    }
    for row in ({} if _duty_desk_absent() else await read_legacy_resident_feedback()).values():
        if row["scope"] == "codex_patrol" and row["feedback_type"] == "owner_words":
            key = row["metadata"].get("item_key")
            if isinstance(key, str) and key.startswith("reply:"):
                handed_off_replies.add(key)
    for row in (await followups(db)) if followups is not None else []:
        channel, source_id = str(row["channel"]), int(row["source_id"])
        source_ref = f"{channel}_message:{source_id}"
        if source_ref in open_reviews:
            continue
        sender = _text(row.get("sender"), limit=60)
        received_at = row.get("received_at")
        received = f"{received_at.month}/{received_at.day}" if received_at else ""
        items.append(
            _make_item(
                kind="review",
                item_key=f"reply:{channel}:{source_id}",
                subject_keys=[f"reply:{source_ref}"],
                owner_module_id=channel,
                source_ref=source_ref,
                subject_refs=[],
                layer="action_required",
                presentation_modules=[channel],
                source_state="reply_required",
                lifecycle_status="open",
                severity="warning",
                priority_score=200,
                subject_label=f"{module_label(channel)}「{_text(row.get('subject'), limit=60)}」",
                reason=f"{sender} {received} 来信，数据已处理完，还没回复对方".strip(),
                evidence_refs=[source_ref],
                route="/messages",
                source_identity={"status": "known", "source_ref": source_ref,
                                 "review_version": _iso(row.get("updated_at"))},
                answer_binding=(
                    {"requires_judgment": False, "target": "communication_followup", "status": HANDED_TO_DUTY_DESK}
                    if f"reply:{channel}:{source_id}" in handed_off_replies else
                    {"requires_judgment": True, "target": "communication_followup", "status": "owner_card"}
                ),
                source_updated_at=_iso(row.get("updated_at")),
                observed_at=observed_at,
            )
        )
    return items


async def collect_work_queue_duty_history(
    db: AsyncSession, *, observed_at: str = "", offset: int = 0, limit: int = 200,
    allowed_modules: frozenset[str] | None = None, metadata: dict[str, Any] | None = None,
    completed_date: date | None = None,
) -> list[dict[str, Any]]:
    """处理记录：值班任务板上已办完的事，一件一行（现读任务板）。"""

    read = attention_runtime_registry().resolve_capability(
        "attention.ai_patrol.platform.message_operations", "duty_board_finished_tasks")
    payload = await read(db, offset=offset, limit=limit, completed_date=completed_date)
    if metadata is not None:
        metadata.update(total=payload["total"])
    labels = {"done": "已办结", "not_needed": "来源已关，不用办", "shelved": "所有者说先放着", "dev": "交开发",
              "watch": "值班台转为关注"}
    items = []
    for task in payload["items"]:
        event = task["event"]
        # 待审单和技术失败的 scope 是群名，归微信；关注的 scope 就是它的模块。
        module = str(event.get("scope") or "system") if event.get("event_kind") == "resident_attention" else "wechat"
        if allowed_modules is not None and module not in allowed_modules:
            continue
        item = _make_item(
            kind="duty", item_key=f"duty:{task['task_id']}", owner_module_id=module,
            source_ref=str(event.get("event_key") or ""), subject_keys=[str(event.get("incident_key") or "")],
            layer="workflow_wait", presentation_modules=["platform.agent_attention"],
            source_state=str(task.get("outcome") or ""), lifecycle_status="resolved", severity="info",
            subject_label=_text(" ".join(part for part in (str(event.get("scope") or ""), _short_stamp(event.get("occurred_at")))
                                         if part), limit=80),
            # 值班台替所有者改了账（第 1 级）：处理记录里说它替你改了什么（所有者 12-06“动账的事后通知”）。
            reason=task.get("owner_notice") or task.get("summary") or labels.get(str(task.get("outcome")), "已结束"),
            close_rule="已替你改" if task.get("owner_notice") else labels.get(str(task.get("outcome")), ""),
            evidence_refs=[str(task["task_id"])],
            source_updated_at=str(task.get("at") or ""), observed_at=observed_at,
        )
        items.append({**item, "category": "progress", "requires_judgment": False, "handling_label": "已结束",
                      "actions": []})
    return items


# 一条结案规矩：所有者写原因结掉“这一轮”，同一行在来源出新版本（新一次发生、新一轮
# 待审、关注证据变了）前不再出现；业务数据不动，值班台在办的案件一并结掉。
WORK_ITEM_CLOSE_SCOPE = "work_queue"
WORK_ITEM_CLOSED = "work_item_closed"


def _message_close_key(item: Mapping[str, Any]) -> str:
    """消息和任务板的关闭记录仍识别来源版本。ERPNext 待办以自身状态结案。"""

    identity = item.get("source_identity") or {}
    version = str(identity.get("source_hash") or identity.get("review_version") or "")
    row = item["item_key"]
    return "close:" + hashlib.sha256(f"{row}@{version}".encode("utf-8")).hexdigest()[:40]


async def _closed_work_item_keys(db: AsyncSession | None = None) -> set[str]:
    # 与各来源读取同一口径：读不到结案记录宁可多显示，不让整张清单读挂
    closed: set[str] = set()
    if _duty_desk_absent():
        return closed
    try:
        closed.update(row["observation_key"] for row in (await read_legacy_resident_feedback()).values()
                      if row["scope"] == WORK_ITEM_CLOSE_SCOPE and row["feedback_type"] == WORK_ITEM_CLOSED)
    except Exception:
        pass
    try:
        closed.update(str(comment["action_id"]) for comment in await _queue_resident_comments(
            WORK_ITEM_CLOSED, scope=WORK_ITEM_CLOSE_SCOPE) if comment["action_id"])
    except Exception:
        pass
    return closed


def _drop_closed(items: list[dict[str, Any]], closed: set[str]) -> list[dict[str, Any]]:
    return [item for item in items if (item.get("source_identity") or {}).get("todo_key")
            or _message_close_key(item) not in closed]


async def close_work_item(db: AsyncSession, *, item: Mapping[str, Any], note: str, actor: str) -> str:
    """记下所有者结掉这一行这一轮：一条【常驻助手】评论，挂在这一行对应的待办上（找不到待办挂在来源单据上）；
    都找不到就写一条报错日志，并照实报错（不当成记上了）。写评论即落账，不等调用方提交。"""

    key = _message_close_key(item)
    action_result = {"item_key": item["item_key"], "note": note,
                     "subject_keys": list(item.get("subject_keys") or []),
                     "source_identity": dict(item.get("source_identity") or {})}
    target = await _resident_comment_target(item)
    if target is None:
        detail = json.dumps({"action_id": key, "actor": actor, **action_result}, ensure_ascii=False, default=str)
        await _resident_error_log("常驻助手结案找不到挂评论的待办或来源单据", detail)
        raise WorkItemCloseUnrecorded(f"这一行找不到对应的待办或来源单据，结案没记上：{item['item_key']}")
    content = resident_comment_body(
        WORK_ITEM_CLOSED, f"所有者结掉这一行：{note}", scope=WORK_ITEM_CLOSE_SCOPE, action_id=key,
        status="recorded", actor=actor, summary=note[:220], action_result=action_result)
    await _resident_apply([{"op": "comment", "doctype": target[0], "name": target[1], "note": content}])
    _QUEUE_COMMENT_CACHE.clear()
    _QUEUE_SCANS.clear()
    from backend.kernel.runtime.public import forget_summaries

    forget_summaries()
    return key


# ----------------------------------------------------------------- 常驻助手动作：【常驻助手】评论
# 原来记在后台小库 resident_ai_action_logs，现在记成 ERPNext 评论：开头【常驻助手】，机器要的数据照值班台评论的
# 写法藏在隐藏标记里（``data-bizhub-resident``，JSON：t＝动作种类，另有 scope、action_id、status、actor、summary、
# action_result）。只认默认那把钥匙的账号记的（和值班台评论同一个防冒充口径）。

RESIDENT_COMMENT_LABEL = "【常驻助手】"
_RESIDENT_MARK = re.compile(r'data-bizhub-resident="([^"]*)"')
_RESIDENT_SERVICE_USER: dict[str, str] = {}


class WorkItemCloseUnrecorded(RuntimeError):
    """结案评论没处挂（对应的待办和来源单据都找不到）：已写报错日志，结案没记上。"""


class ResidentCommentsUnavailable(RuntimeError):
    """ERPNext 评论读写不通。"""


def _resident_ledger(symbol: str) -> Any:
    return attention_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _resident_ledger_errors() -> tuple[type[BaseException], ...]:
    return _resident_ledger("LedgerError"), _resident_ledger("LedgerUnavailable")


def _duty_desk_absent() -> bool:
    """通用站没开云端值班台：这套部署没有值班台，常驻助手评论、值班任务板都不存在，按“没有”算，不算读不到。

    为什么：安装器只给通用站后端一把核对身份的钥匙，值班台那把（任务服务）只发给单独的云端值班容器，且默认不开
    （所有者 12-12 首日真机：工作台这两块回 403、早报“要你处理：暂未读到”）。没开就不会有值班台的待办和评论，
    照“0 件”报才是实情；开了照旧去读，读不到照实标出来。企业站不走这里。"""
    from backend.config import settings

    return settings.generic_runtime and not settings.cloud_duty_desk_enabled


def _resident_identity():
    """常驻助手的评论一律用默认那把钥匙读写（同值班台：别的助手顺带来写、来读时也一样）。"""
    from backend.kernel.runtime.public import acting_agent

    return acting_agent("duty_desk")


async def _resident_call(work):
    try:
        with _resident_identity():
            erp = _resident_ledger("ErpClient").from_settings()
        try:
            return await work(erp)
        finally:
            await erp.close()
    except _resident_ledger_errors() as exc:
        raise ResidentCommentsUnavailable(f"ERPNext 常驻助手评论读写不通：{exc}") from exc


async def read_legacy_resident_feedback(change=None):
    return await _resident_call(lambda erp: erp.private_note_state(
        "resident-feedback-history:v1", "常驻助手历史反馈", change))


async def _resident_apply(actions: list[dict[str, Any]]) -> Any:
    return await _resident_call(lambda erp: erp.apply(actions))


async def _resident_list(doctype: str, *, fields: list[str], filters: list, order_by: str) -> list[dict[str, Any]]:
    return await _resident_call(lambda erp: erp.list(doctype, fields=fields, filters=filters, order_by=order_by, live=True))


async def _resident_error_log(title: str, detail: str) -> None:
    await _resident_call(lambda erp: erp.insert("Error Log", {"method": title[:140], "error": detail}))


async def _resident_service_user() -> str:
    if "user" not in _RESIDENT_SERVICE_USER:
        user = await _resident_call(lambda erp: erp.read_method("frappe.auth.get_logged_user"))
        if not isinstance(user, str) or not user:
            raise ResidentCommentsUnavailable("ERPNext 认不出常驻助手记评论的账号")
        _RESIDENT_SERVICE_USER["user"] = user
    return _RESIDENT_SERVICE_USER["user"]


def resident_comment_body(decision: str, text: str, /, **meta: Any) -> str:
    """评论正文：开头【常驻助手】的一句人话，外加机器认的隐藏标记（照值班台评论 ``duty_todo_store.body`` 的写法）。"""
    from html import escape
    from uuid import uuid4

    from backend.timeutils import utc_now

    payload = escape(json.dumps({"t": decision, "id": uuid4().hex, "at": utc_now().isoformat(), **meta},
                                ensure_ascii=False, default=str), quote=True)
    lines = "<br>".join(escape(line) for line in f"{RESIDENT_COMMENT_LABEL}{text}".splitlines())
    return f'<p data-bizhub-resident-tag="{escape(decision, quote=True)}" data-bizhub-resident="{payload}">{lines}</p>'


# 工作队列每读一次要按评论正文查两遍常驻助手评论（结案、交给值班台的回复）：ERPNext 评论表十几万条，
# 按正文“包含”查用不上索引，一遍 7～8 秒，大屏、总监摘要、工作队列接口都卡在这里（11-30 正式站计时）。
# 只给工作队列这两处读记住结果：一分钟内直接用；过了一分钟先用上一份、后台再读一遍新的（不让大屏每分钟卡一次）；
# 本进程结案时清掉。按动作号认案件、防重复的读法照旧现读。
_QUEUE_COMMENT_TTL_SECONDS = 60
_QUEUE_COMMENT_CACHE: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]]]] = {}
_QUEUE_SCANS = AsyncReadModelCache()
_QUEUE_BACKGROUND: dict[tuple, asyncio.Task] = {}


async def _refresh_queue_comments(key: tuple[Any, ...]) -> list[dict[str, Any]]:
    generation, _agent, decision, scope, contains = key

    async def refresh():
        rows = await read_resident_comments(decision, scope=scope, contains=contains)
        if generation == _QUEUE_SCANS.generation:
            _QUEUE_COMMENT_CACHE[key] = (time.monotonic() + _QUEUE_COMMENT_TTL_SECONDS, rows)
        return rows

    return await _QUEUE_SCANS.singleflight(("comments", *key), refresh, detached=True)


async def _refresh_queue_comments_quietly(key: tuple[Any, ...]) -> None:
    try:
        await _refresh_queue_comments(key)
    except Exception:
        pass  # 保留上一份，下次读取再刷新。


async def _queue_resident_comments(decision: str, *, scope: str, contains: str | None = None) -> list[dict[str, Any]]:
    key = (_QUEUE_SCANS.generation, current_acting_agent(), decision, scope, contains)
    hit = _QUEUE_COMMENT_CACHE.get(key)
    if hit is None:
        return await _refresh_queue_comments(key)
    if hit[0] <= time.monotonic() and key not in _QUEUE_BACKGROUND:
        task = asyncio.create_task(_refresh_queue_comments_quietly(key))
        _QUEUE_BACKGROUND[key] = task
        task.add_done_callback(lambda _: _QUEUE_BACKGROUND.pop(key, None))
    return [dict(row) for row in hit[1]]


async def read_resident_comments(decision: str | None = None, *, scope: str | None = None, action_id: str | None = None,
                                 contains: str | None = None, comment_id: str | None = None) -> list[dict[str, Any]]:
    """常驻助手动作评论（最新的在前）：按动作种类、范围、动作号、标记里含的一段文字筛。每条给
    id、at、reference_doctype、reference_name、decision、scope、action_id、status、actor、summary、action_result。"""
    from html import escape

    service = await _resident_service_user()
    filters: list = [["comment_type", "=", "Comment"], ["comment_email", "=", service],
                     ["content", "like", f'%data-bizhub-resident-tag="{escape(decision, quote=True)}"%' if decision
                      else "%data-bizhub-resident-tag=%"]]
    if comment_id is not None:
        filters.append(["name", "=", comment_id])
    for part in (action_id, contains):
        if part:
            filters.append(["content", "like", "%" + escape(json.dumps(part, ensure_ascii=False)[1:-1], quote=True) + "%"])
    rows = await _resident_list("Comment", fields=["name", "content", "comment_email", "creation", "reference_doctype",
                                                   "reference_name"], filters=filters,
                                order_by="creation desc, name desc")
    found = []
    for row in rows:
        match = _RESIDENT_MARK.search(str(row.get("content") or ""))
        if not match or str(row.get("comment_email") or "") != service:
            continue
        try:
            meta = decode_comment_payload(match.group(1))
        except ValueError:
            continue
        if not isinstance(meta, dict) or (decision and meta.get("t") != decision):
            continue
        if (scope and meta.get("scope") != scope) or (action_id and meta.get("action_id") != action_id):
            continue
        result = meta.get("action_result")
        found.append({"id": str(row["name"]), "at": str(meta.get("at") or row.get("creation") or ""),
                      "reference_doctype": row.get("reference_doctype"), "reference_name": row.get("reference_name"),
                      "decision": meta.get("t"), "scope": meta.get("scope"), "action_id": meta.get("action_id"),
                      "status": meta.get("status"), "actor": meta.get("actor"), "summary": meta.get("summary"),
                      "action_result": result if isinstance(result, dict) else {}})
    return found


async def read_resident_case(action_id: str, *, scope: str) -> dict[str, Any] | None:
    """一件常驻助手案件（如 ``REV-<待审号>``）最近一条动作评论里的动作结果；没有就是 None。"""
    found = await read_resident_comments(scope=scope, action_id=action_id)
    return found[0]["action_result"] if found else None


async def _resident_comment_target(item: Mapping[str, Any]) -> tuple[str, str] | None:
    """这一行对应的待办（值班台在问、交开发的那条，或按事项身份认的值班台待办）；没有就是来源群消息。"""
    keys = [str((item.get(name) or {}).get("task_id") or "") for name in ("duty_question", "duty_handoff")]
    subjects = [str(key) for key in item.get("subject_keys") or []]
    keys += ["duty:" + key[len("incident:"):] for key in subjects if key.startswith("incident:")]
    keys = sorted({key for key in keys if key})
    if keys:
        rows = await _resident_list("ToDo", fields=["name"], filters=[["bizhub_todo_key", "in", keys],
                                                                       ["status", "in", ["Open", "Closed"]]],
                                    order_by="modified desc, name desc")
        if rows:
            return "ToDo", str(rows[0]["name"])
    for key in subjects:
        if key.startswith("incident:wechat:") and key.rsplit(":", 1)[-1].isdigit():
            rows = await _resident_list("Communication", fields=["name"], filters=[
                ["bizhub_source_key", "=", "opening:wechat_messages:" + key.rsplit(":", 1)[-1]]],
                order_by="creation asc")
            if rows:
                return "Communication", str(rows[0]["name"])
    return None


async def _duty_board(db: AsyncSession | None) -> dict[str, dict[str, Any]]:
    """值班台手上还开着的事（在问你的、交开发的），按那件事在清单里的身份（现读任务板，不抄存）。"""

    read = attention_runtime_registry().resolve_capability(
        "attention.ai_patrol.platform.message_operations", "duty_board_open_tasks")
    tasks = await read(db)
    by_key: dict[str, dict[str, Any]] = {}
    # 同一件事既在问你又交过开发时，在问你的那条为准。
    for task in sorted(tasks, key=lambda t: t["state"] != "asking"):
        event = task["event"]
        kind, object_id = event["event_kind"], event.get("object_id")
        if kind == "wechat_review":
            keys = [f"wechat_parse_review:{object_id}"]
        elif kind == "mail_review":
            keys = [event["event_key"]]
        else:
            keys = [str(event.get("incident_key") or "")] if not kind.endswith("_technical_failure") else []
        # 每件事另带自己的任务号：清单里没有哪一行认得上它时，那句提问按任务号自己成一行
        # （``_standalone_duty_questions``）。
        for key in [*filter(None, keys), f"{_DUTY_TASK_KEY}{str(task['task_id'])}"]:
            by_key.setdefault(key, task)
    return by_key


_DUTY_TASK_KEY = "duty:"
_PAUSED_LABEL = "已暂停重领"


def _standalone_duty_questions(board: Mapping[str, dict[str, Any]], items: list[dict[str, Any]], *,
                               allowed_modules: frozenset[str] | None,
                               closed: set[str], observed_at: str) -> list[dict[str, Any]]:
    """值班台问所有者的每一句话都进“要你处理”，交开发的每一件都进“异常”，不要求清单里先有一行。

    清单里有哪一行认得上这件事（``items``：结案筛选之前的全部行），就挂在那一行上（``_with_duty_board``）；
    一行都认不上的（模块登记的值班台待办本身只是单据状态、不是提醒，不管它登记时带没带事项身份），
    自己成一行：在问的是那句问题，交开发的是“程序在修：……”（只给所有者看，没有按钮）。还在办的不在这里出现。"""

    kinds = attention_runtime_registry().duty_desk_event_kinds()
    attached = {str(board[key]["task_id"]) for item in items for key in item["subject_keys"] if key in board}
    rows = []
    for key, task in board.items():
        if (not key.startswith(_DUTY_TASK_KEY) or task["state"] not in ("asking", "dev", "paused", "technical")
                or str(task["task_id"]) in attached):
            continue
        event = task["event"]
        module = str((kinds.get(str(event.get("event_kind"))) or {}).get("module_id") or "")
        if not module or (allowed_modules is not None and module not in allowed_modules):
            continue
        item = _make_item(
            kind="duty", item_key=key, owner_module_id=module, source_ref=str(event.get("event_key") or ""),
            subject_keys=[key], presentation_modules=["platform.agent_attention"],
            subject_label=_text(str(event.get("subject") or ""), limit=80), reason=task["text"],
            evidence_refs=[f"erpnext-todo:{task['task_id']}"],
            source_updated_at=str(task.get("at") or ""), observed_at=observed_at,
            # 所有者结掉的是“这一问”：值班台再问一句（时刻变了）才重新出现。
            source_identity={"status": "known", "source_ref": str(event.get("event_key") or ""),
                             "source_hash": str(event.get("fingerprint") or task.get("at") or ""),
                             "duty_event_key": event["event_key"], "source_id": event.get("source_id")},
            answer_binding={"requires_judgment": True},
        )
        if task["state"] in ("dev", "paused", "technical"):
            paused = task["state"] == "paused"
            technical = str(event["event_kind"]).endswith("_technical_failure")
            dev_label = _dev_label(event["event_kind"], kinds)
            label = _PAUSED_LABEL if paused else dev_label if task["state"] == "dev" else "读单出错"
            headline = task["text"] if paused else "读单出错" if technical else _dev_headline(task["at"], dev_label)
            item = {**item, "title": _title_text(item["subject_label"], headline),
                    "reason": task["text"] or headline,
                    "answer_binding": {**item["answer_binding"], "requires_judgment": False},
                    "duty_handoff": {"task_id": task["task_id"], "state": task["state"], "at": task["at"],
                                     "label": label}}
        else:
            item = {**item, "title": task["text"], "reason": task["text"],
                    "duty_question": {"task_id": task["task_id"], "event_key": event["event_key"], "text": task["text"],
                                      "suggestions": task["suggestions"], "asked_at": task["at"]}}
        if _message_close_key(item) in closed:
            continue
        _classify_item(item)
        rows.append(item)
    return rows


_DEV_LABEL = "入账受阻"
_DEV_HANDOFF_LABEL = "交开发处理"


def dev_handoff_label(event_kind: Any, kinds: Mapping[str, Any] | None = None) -> str:
    """交开发的那一行叫什么：读消息入账的（微信、邮件，登记带 ``source_alias``）才是“入账受阻”；
    系统每日体检、生长异常这类只是程序的事，叫“交开发处理”，不吓所有者。

    唯一出处是模块登记；值班台交开发时写进结果评论（``handoff_label``），客户端工作台只读那条评论，大屏、早报读这里。"""
    declared = (kinds or attention_runtime_registry().duty_desk_event_kinds()).get(str(event_kind or "")) or {}
    return _DEV_LABEL if declared.get("source_alias") else _DEV_HANDOFF_LABEL


def _dev_label(event_kind: Any, kinds: Mapping[str, Mapping[str, Any]]) -> str:
    return dev_handoff_label(event_kind, kinds)


def _dev_headline(at: Any, label: str = _DEV_LABEL) -> str:
    """交开发的那一行怎么说：程序在修（几点起）。"""
    _, stamp = _duty_since(at)
    return f"{label}（{stamp} 起）" if stamp else label


def _duty_since(value: Any) -> tuple[datetime | None, str]:
    """任务板记的时刻（UTC）和给所有者看的本地时刻。"""

    try:
        at = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None, ""
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    local = at.astimezone(ZoneInfo(settings.business_timezone))
    return at, f"{local.month}/{local.day} {local:%H:%M}"


def _with_duty_board(items: list[dict[str, Any]], board: Mapping[str, dict[str, Any]], *,
                     now: datetime | None = None) -> list[dict[str, Any]]:
    """值班台在办的那一行按任务板说话：

    - 在问你的：这一行就是那句问题，进“要你处理”；
    - 卡住的（交了开发，或办了超过 ``duty_board_stuck_hours`` 小时还开着）：写清卡在哪、从几点起、谁在办，
      进“异常”；来源正式办结（入账、关单）或值班台办完，任务板不再列它，这一行自己离开；
    - 还在限时内办的：这一行不变。
    原来按规则拼的那句话只留作依据（``note``）。"""

    current = now or datetime.now(timezone.utc)
    limit = timedelta(hours=settings.duty_board_stuck_hours)
    kinds = attention_runtime_registry().duty_desk_event_kinds()
    rows = []
    for item in items:
        task = next((board[key] for key in item["subject_keys"] if key in board), None)
        if task is not None and item["kind"] == "attention" and task["state"] not in ("asking", "paused", "dev"):
            task = None
        since, stamp = _duty_since(task["at"]) if task is not None else (None, "")
        if task is not None and task["state"] == "working" and not (since and current - since >= limit):
            task = None
        if task is None or (task["state"] == "asking" and not task["text"]):
            rows.append(item)
            continue
        basis = _next_human_text(item.get("note"), item.get("reason")) or None
        if task["state"] == "asking":
            item = {**item, "reason": task["text"], "title": task["text"], "note": basis,
                    "answer_binding": {**item["answer_binding"], "requires_judgment": True},
                    "duty_question": {"task_id": task["task_id"], "event_key": task["event"]["event_key"],
                                      "text": task["text"], "suggestions": task["suggestions"], "asked_at": task["at"]}}
        else:
            from_when = f"（{stamp} 起）" if stamp else ""
            if task["state"] == "paused":
                label, headline = _PAUSED_LABEL, task["text"]
            elif task["state"] == "dev":
                label = _dev_label(task["event"].get("event_kind"), kinds)
                headline = _dev_headline(task["at"], label)
            else:
                hours = int((current - since).total_seconds() // 3600)
                label, headline = "值班台在办", f"值班台办了 {hours} 小时还没办完{from_when}，还在处理"
            item = {**item, "title": _title_text(item["subject_label"], headline),
                    "reason": f"{headline}：{task['text']}" if task["text"] and task["state"] != "paused" else headline,
                    "note": basis,
                    "answer_binding": {**item["answer_binding"], "requires_judgment": False},
                    "duty_handoff": {"task_id": task["task_id"], "state": task["state"], "at": task["at"],
                                     "label": label}}
        _classify_item(item)
        rows.append(item)
    return rows


def _classify_item(item: dict[str, Any]) -> None:
    """一行落在哪个标签：“要你处理”只放值班台在待办下问所有者、还没回的那句（``duty_question``）；
    值班台卡住的进“异常”；其余由那件事本身决定。

    和客户端工作台 ``attentionTabOf`` 同一口径（工作台“要你处理的”只认 ``asking``）：没被提问的待审
    （微信、邮件）和沟通待回复进“进度”（值班台接手，或所有者在卡片上自己办），不再掉进“要你处理”；
    大屏“需要你看”、早报“要你拿主意”读的就是这里的类别。"""

    if item.get("duty_question"):
        category = "processing_blocked"
    elif item.get("duty_handoff"):
        category = "business_anomaly"
    elif item["kind"] == "attention":
        category = "retained_attention"
    elif item["kind"] == "todo":
        # 没登记规则的编号待办：所有者自己能办的（知道了、持续关注、结案），工作台放“异常”栏；
        # 要回原单据办的（退货案按进度分流）进“进度”。
        category = "progress" if (item.get("source_identity") or {}).get("owner_resolution") is False else "business_anomaly"
    elif item["kind"] == "anomaly":
        # 程序层的（运行、写入保护、流程等待）是程序的事，进“进度”；业务异常值班台接手，留在“需要关注”。
        category = "business_anomaly" if item["layer"] == "business_anomaly" else "progress"
    else:
        category = "progress"
    item["category"] = category
    item["requires_judgment"] = bool(item["answer_binding"].get("requires_judgment"))
    item["handling_label"] = str((item.get("duty_handoff") or {}).get("label") or "")
    # 每类待办能做的处理：所有渠道看到同一份，执行走统一处理入口。
    item["actions"] = work_item_actions(item)


WORK_QUEUE_FULL_SET_VERSION = "work_queue.full.v1"


def _normalize_work_queue_query(
    category: str | None,
    requires_judgment: bool | None,
    execution_status: str,
) -> tuple[str | None, list[str] | None]:
    categories = ("business_anomaly", "processing_blocked", "retained_attention", "progress")
    # 多类别一次请求（如 business_anomaly+retained_attention）：按时间统一排序的服务端分页。
    requested_categories = None
    if category is not None:
        requested_categories = category.split("+") if category else []
        unknown = [item for item in requested_categories if item not in categories]
        if unknown or not requested_categories:
            raise ValueError("unknown work item category")
        if len(requested_categories) == 1:
            category = requested_categories[0]
        else:
            # 多类别由 requested_categories 过滤；category 归零避免双重过滤清空列表。
            category = None
    if requires_judgment is not None and not isinstance(requires_judgment, bool):
        raise ValueError("requires_judgment must be boolean")
    if execution_status not in {"open", "closed", "all"}:
        raise ValueError("unknown execution status")
    return category, requested_categories


async def _native_work_items(observed_at: str) -> list[dict[str, Any]]:
    from .attention_occurrence_service import normalize_attention_occurrence
    from .duty_desk_sources import native_duty_event_key
    from .native_todo_reader import read_native_attention

    from backend.routers.auth import current_authenticated_actor

    # 通用档案按本人凭证读待办（ToDo 自带权限按人分）：各人读到的各算各的，不合并给别人。
    reader = current_authenticated_actor() if settings.generic_runtime else None
    items = []
    for todo in await _QUEUE_SCANS.singleflight(
        ("todos", current_acting_agent(), _QUEUE_SCANS.generation, *((reader,) if reader else ())),
        read_native_attention, detached=True,
    ):
        key, module, kind = todo["key"], todo["module"], todo["kind"]
        row = todo["rows"][0]
        doctype, name = row.get("reference_type"), row.get("reference_name")
        reference = f"{doctype}:{name}" if doctype and name else f"ToDo:{row['name']}"
        subject_refs = [f"row_key:{name}"] if name else []
        subject_refs.extend(f"crystal_id:{value}" for value in find_crystal_ids(todo["subject"]))
        trace = {}
        if todo["subject"].startswith("msg:"):
            message_id = todo["subject"].split(":", 2)[1]
            if message_id.isdigit():
                trace = {"source_wechat_message_id": int(message_id)}
        item = _make_item(
            kind=kind, item_key=f"{kind}:erpnext:{key}", owner_module_id=module,
            source_ref=todo["rule_id"], occurrence_key=key,
            subject_refs=subject_refs, subject_keys=[native_duty_event_key(todo), key],
            subject_label=todo["label"], reason=todo["reason"], note=todo["watch_reason"],
            severity="critical" if any(copy["priority"] == "High" for copy in todo["rows"]) else "warning",
            notification_class="urgent_attention" if todo["push"] else "dashboard_only",
            route=module_route(module) or "/desk/todo", anomaly_type=todo["code"],
            evidence_refs=[reference], source_updated_at=todo["modified"], observed_at=observed_at,
            source_identity={"status": "known", "source_ref": reference, "todo_key": key, "opened_at": todo["opened_at"],
                             "owner_resolution": todo["owner_resolution"]},
            answer_binding={"target": "business_anomaly" if kind == "anomaly" else kind,
                            "requires_judgment": False},
            retained_context={"subject_ref": "|".join(subject_refs), "business_time": todo["business_time"],
                              **trace, "evidence": {
                "doctype": doctype, "name": name, "todo": row["name"],
            }},
        )
        item["attention_subject"] = normalize_attention_occurrence({
            "type": todo["code"], "occurrence_key": key, "rule_id": todo["rule_id"],
            "subject": todo["label"], "reason": todo["reason"], "row_key": reference,
            "waybill_no": todo["waybill_no"],
            "route": item["route"],
        }, owner_module=module)["attention_subject"]
        items.append(item)
    return items


async def collect_work_queue_full_set(
    db: AsyncSession | None,
    *,
    now: datetime | None = None,
    include_operational: bool = True,
    allowed_modules: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Project numbered business ToDos and the read-message review queue."""

    observed_at = _iso(now or datetime.now(timezone.utc))
    status = {kind: {"status": "ok", "error": None, "updated_at": observed_at}
              for kind in WORK_QUEUE_KINDS}
    try:
        items = list(await _native_work_items(observed_at))
    except Exception as exc:
        items = []
        for kind in ("anomaly", "attention", "todo"):
            status[kind].update(status="error", error=_text(f"{type(exc).__name__}: {exc}", limit=300))
    if include_operational and db is not None:
        try:
            async with db.begin_nested():
                reviews = await collect_work_queue_review_items(db, observed_at=observed_at)
            items.extend(reviews)
        except Exception as exc:
            status["review"].update(status="error", error=_text(f"{type(exc).__name__}: {exc}", limit=300))
    if allowed_modules is not None:
        items = [item for item in items if item["owner_module_id"] in allowed_modules]
    for item in items:
        _classify_item(item)
    counts, category_counts, judgment_count = _recount_work_queue_items(items, status)
    for kind, state in status.items():
        state["count"] = counts[kind]
    return {
        "schema_version": WORK_QUEUE_FULL_SET_VERSION,
        "observed_at": observed_at,
        "allowed_modules": sorted(allowed_modules) if allowed_modules is not None else None,
        "complete": all(state["status"] == "ok" for state in status.values()),
        "completeness": status,
        "counts": counts,
        "category_counts": category_counts,
        "requires_judgment_count": judgment_count,
        "items": items,
    }


def _recount_work_queue_items(
    items: list[dict[str, Any]], completeness: dict[str, dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any], Any]:
    """在一个（可能刚按读权限过滤过的）事项集上重算各类计数。"""

    categories = ("business_anomaly", "processing_blocked", "retained_attention", "progress")
    current_items = [item for item in items if item["lifecycle_status"] != "resolved"]
    counts = {kind: current_anomaly_identity_count([item for item in current_items if item["kind"] == kind])
              if completeness.get(kind, {}).get("status") == "ok" else None
              for kind in WORK_QUEUE_KINDS}
    complete = all(state["status"] == "ok" for state in completeness.values())
    category_counts = {category: (current_anomaly_identity_count([item for item in current_items if item["category"] == category])
                        if category in {"business_anomaly", "retained_attention"}
                        else sum(item["category"] == category for item in current_items))
                       if complete else None for category in categories}
    judgment_count = sum(item["requires_judgment"] for item in current_items) if complete else None
    return counts, category_counts, judgment_count


async def apply_work_queue_query(
    full: dict[str, Any],
    *,
    db: AsyncSession | None = None,
    offset: int = 0,
    limit: int | None = None,
    allowed_modules: frozenset[str] | None = None,
    category: str | None = None,
    requires_judgment: bool | None = None,
    item_key: str | None = None,
    execution_status: str = "open",
    execution_date: date | None = None,
    include_operational: bool = True,
) -> dict[str, Any]:
    """在一个已收集的完整事项集上做筛选、排序与分页，产出工作队列响应。

    ``full`` 来自 ``collect_work_queue_full_set``（现算或持久快照反序列化
    均可）。当前待办和提问读 ERPNext；带会话的调用还可查询迁移前的结案历史。
    """

    category, requested_categories = _normalize_work_queue_query(category, requires_judgment, execution_status)
    observed_at = str(full.get("observed_at") or "")
    completeness = dict(full.get("completeness") or {})
    counts = full.get("counts") or {}
    category_counts = full.get("category_counts") or {}
    judgment_count = full.get("requires_judgment_count")
    complete = bool(full.get("complete"))
    merged = list(full.get("items") or [])
    stored_allowed = full.get("allowed_modules")
    stored_allowed_set = frozenset(stored_allowed) if stored_allowed is not None else None
    if allowed_modules is not None and allowed_modules != stored_allowed_set:
        # 按请求的模块范围过滤，在该范围上重算各类计数。
        merged = [item for item in merged if item["owner_module_id"] in allowed_modules]
        counts, category_counts, judgment_count = _recount_work_queue_items(merged, completeness)
        for kind, state in completeness.items():
            if kind in counts:
                state["count"] = counts[kind]
    if include_operational:
        # 消息任务的结案记录跟正式待审分开读取。ERPNext 待办以自己的状态为准。
        closed = await _closed_work_item_keys(db)
        kept = _drop_closed(merged, closed)
        try:
            async with (db.begin_nested() if db is not None else nullcontext()):
                board = {} if _duty_desk_absent() else await _duty_board(db)
        except Exception as exc:  # 读不到任务板不让整张清单读挂，照实标出来
            board, complete = {}, False
            completeness["duty_board"] = {"status": "error", "count": None, "error": type(exc).__name__}
        if board:
            kept = _with_duty_board(kept, board) + _standalone_duty_questions(
                board, merged, allowed_modules=allowed_modules, closed=closed, observed_at=observed_at)
        if len(kept) != len(merged) or board:
            merged = kept
            counts, category_counts, judgment_count = _recount_work_queue_items(merged, completeness)
            for kind, state in completeness.items():
                if kind in counts:
                    state["count"] = counts[kind]
    counts = {**counts, "urgent_anomaly": None if counts.get("anomaly") is None else sum(
        item["kind"] == "anomaly" and item["notification_class"] == "urgent_attention" for item in merged
    )}
    merged.sort(key=lambda item: (-item["priority_score"], item["item_key"]))
    merged = [item for item in merged if (category is None or item["category"] == category)
              and (requested_categories is None or item["category"] in requested_categories)
              and (requires_judgment is None or item["requires_judgment"] == requires_judgment)
              and (item_key is None or item["item_key"] == item_key)]
    if requested_categories is not None and len(requested_categories) > 1:
        # 多类别统一列表按来源更新时间倒序（缺时间的行排在后面），一页里两类穿插。
        merged.sort(key=lambda item: (item.get("source_updated_at") or "", item["item_key"]), reverse=True)
    current_total = len(merged)
    # 规则清单的中文名/类别读时补上（快照不必重建）；分组按筛选后的整张清单算，不受分页影响。
    annotate_rule_catalog(merged)
    groups = group_attention_items(merged)
    page = merged[offset:offset + limit] if limit is not None else merged[offset:]
    known_total = current_total
    if execution_status != "open" and not item_key:
        history_meta: dict[str, Any] = {}
        # 已结案历史是 progress 类别：请求类别（单值或多类别）不含 progress 时
        # 不得加载/计入，分类边界与 items/total 口径一致（#856）。
        history_categories = (
            requested_categories if requested_categories is not None else ([category] if category else None)
        )
        include_history = (
            history_categories is None or "progress" in history_categories
        ) and requires_judgment is not True
        if execution_status == "closed":
            page, known_total, current_total = [], 0, 0
        if include_history:
            if db is None:
                raise ValueError("execution history query requires a database session")
            history_offset = max(offset - current_total, 0)
            try:
                async with db.begin_nested():
                    history = await collect_work_queue_duty_history(db, observed_at=observed_at,
                        offset=history_offset, limit=limit or 200, allowed_modules=allowed_modules, metadata=history_meta, completed_date=execution_date)
                annotate_rule_catalog(history)
                page += history[:max((limit or 200) - len(page), 0)]
                known_total += history_meta["total"]
                completeness["execution_history"] = {"status": "ok", "count": history_meta["total"], "updated_at": observed_at}
            except Exception as exc:
                complete = False
                completeness["execution_history"] = {"status": "error", "count": None,
                    "error": type(exc).__name__, "updated_at": observed_at}
    return {
        "schema_version": WORK_QUEUE_RESPONSE_SCHEMA_VERSION,
        "generated_at": observed_at, "data_as_of": observed_at,
        "scope": {"allowed_modules": sorted(allowed_modules) if allowed_modules is not None else "trusted_internal",
                  "include_operational": include_operational, "offset": offset, "limit": limit,
                  "category": category, "categories": requested_categories, "requires_judgment": requires_judgment,
                  "item_key": item_key,
                  "execution_status": execution_status, "execution_date":execution_date.isoformat() if execution_date else None},
        "lookup": {"ref": item_key, "status": "found" if merged else "unknown" if not complete else "not_found"} if item_key else None,
        "items": page, "groups": groups, "total": known_total if complete else None,
        "known_total": known_total, "category_counts": category_counts,
        "requires_judgment_count": judgment_count,
        "completeness": completeness,
        "truncated": known_total > offset + len(page), "truncated_domains": [], "counts": counts,
    }


async def read_work_queue(db: AsyncSession | None, **query: Any) -> dict[str, Any]:
    """Read current ToDos and pending reviews before applying the requested view."""
    from .read_scope import allowed_read_modules

    granted = allowed_read_modules()
    requested = query.get("allowed_modules")
    if granted is not None:
        query["allowed_modules"] = granted if requested is None else granted & requested
    return await build_work_queue(db, **query)


async def build_work_queue(
    db: AsyncSession | None,
    *,
    now: datetime | None = None,
    include_operational: bool = True,
    offset: int = 0,
    limit: int | None = None,
    allowed_modules: frozenset[str] | None = None,
    category: str | None = None,
    requires_judgment: bool | None = None,
    item_key: str | None = None,
    execution_status: str = "open",
    execution_date: date | None = None,
) -> dict[str, Any]:
    """Build the read-only unified work queue consumed by the duty dashboard."""

    from backend.routers.auth import current_authenticated_actor
    from .read_scope import uses_local_business_history

    async def project(session):
        full = await collect_work_queue_full_set(
            session, now=now, include_operational=include_operational, allowed_modules=allowed_modules
        )
        return await apply_work_queue_query(
            full,
            db=session,
            offset=offset,
            limit=limit,
            allowed_modules=allowed_modules,
            category=category,
            requires_judgment=requires_judgment,
            item_key=item_key,
            execution_status=execution_status,
            execution_date=execution_date,
            include_operational=include_operational,
        )

    # 办事前按事项号核对仍逐次现读。演示包沿用调用方的本地事务。
    if item_key or uses_local_business_history():
        return await project(db)

    async def read_native():
        async with (AsyncSession() if db is not None else nullcontext(None)) as session:
            return await project(session)

    key = ("work_queue", _QUEUE_SCANS.generation, current_authenticated_actor(), current_acting_agent(),
           frozenset(allowed_modules) if allowed_modules is not None else None, db is not None,
           now, include_operational, offset, limit, category, requires_judgment, execution_status, execution_date)
    from backend.kernel.runtime.public import once_per_read

    return await once_per_read("work_queue", key, lambda: _QUEUE_SCANS.singleflight(key, read_native, detached=True))
