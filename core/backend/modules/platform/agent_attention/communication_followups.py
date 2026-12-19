"""沟通待办（待回复跟踪）：数据处理完、对方还在等我方回信的邮件。

规则与企业无关，在这里：来自被跟踪对方、分类要回复、在起算日之后的来件，
数据已处理完（或待阅读且代理判断要回复），同一往来里没有我方更晚的回信、
没有人工记过沟通关闭、也没被正式单据办结，就算“待回复”。企业只填
``MailReplyTracking`` 参数（对方是谁、我方是谁、哪些分类要回、从哪天起算、
哪种正式单据算办结），由自己的邮件 Owner 把条件用进它的待处理投影。

所有者答“已回复 / 无需回复”时由邮件 Owner 现有的审核写入记一条沟通关闭
（``communication_closed:<outcome>``），只清待回复，不动业务审核结果。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from backend.modules.platform.agent_attention.public import require_mail_channel

COMMUNICATION_CLOSED_MARKER = "communication_closed"


@dataclass(frozen=True)
class MailReplyTracking:
    """一家企业的待回复跟踪设置（发件地址、文件夹按“包含”不分大小写比对）。"""

    counterparty_email_patterns: tuple[str, ...]
    own_email_patterns: tuple[str, ...]
    reply_classifications: tuple[str, ...]
    start_date: date
    # 邮件 Owner 的“数据已处理完”状态，以及“待阅读”状态（代理判断要回复时也算）。
    handled_review_statuses: tuple[str, ...]
    notice_review_statuses: tuple[str, ...]
    # 正式单据已办结的来件不再提醒回复：``await formally_closed(db, mails)`` 返回已办结的邮件号
    # （mails 是要判的邮件，企业按自己的正式单据认）。
    formally_closed: Callable[[Any, Sequence[Any]], Awaitable[set[int]]] | None = None
    own_sent_folder_patterns: tuple[str, ...] = ("sent", "已发送", "sent items")


def _mail_store() -> Any:
    """邮件口：来源接入依赖本模块，不能反过来直接引用，经来源接入登记的组合能力取。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", "mail_store")


def _contains_any(value: Any, patterns: Sequence[str]) -> bool:
    text = str(value or "").lower()
    return any(str(pattern).lower() in text for pattern in patterns)


def _requires_reply(suggestion_json: Any) -> bool:
    import json

    try:
        data = json.loads(suggestion_json or "{}")
    except (TypeError, ValueError):
        return False
    # 原来按 json_extract(...) == 1 判：真值 true 和数字 1 都算。
    return isinstance(data, dict) and data.get("requires_reply") == 1


def _candidate(tracking: MailReplyTracking, mail: Any) -> bool:
    status = str(mail.review_status or "")
    handled = status in tracking.handled_review_statuses or (
        status in tracking.notice_review_statuses and _requires_reply(mail.agent_suggestion_json)
    )
    start = datetime.combine(tracking.start_date, datetime.min.time())
    return bool(
        handled
        and mail.received_at is not None and mail.received_at >= start
        and _contains_any(mail.from_email, tracking.counterparty_email_patterns)
        and mail.agent_classification in tracking.reply_classifications
    )


async def _communication_closed_ids(db: Any, mail_ids: Iterable[int]) -> set[int]:
    ids = sorted({int(value) for value in mail_ids})
    if not ids:
        return set()
    # 邮件待审记在 ERPNext 待办上：读单平台层依赖本模块，经它登记的组合能力借待审存取口。
    from backend.architecture.profile_registry import get_runtime_registry

    review_store = get_runtime_registry().resolve_capability("platform.agent_runtime.composition", "review_todo_store")
    reviews = await review_store.list_reviews(review_store.MAIL, source_ids=ids,
                                              notes_contains=COMMUNICATION_CLOSED_MARKER)
    return {int(review.mail_message_id) for review in reviews}


async def mail_reply_required_ids(
    db: Any, tracking: MailReplyTracking, mails: Sequence[Any], *, thread_mails: Sequence[Any] | None = None,
) -> set[int]:
    """这几封来件里还在等我方回信的邮件号。

    ``thread_mails`` 是同会话的邮件（判“我方有没有更晚的回信”用）；不给就从邮件口按会话号筛。
    """

    candidates = [mail for mail in mails if _candidate(tracking, mail)]
    if not candidates:
        return set()
    if tracking.formally_closed is not None:
        closed = await tracking.formally_closed(db, candidates)
        candidates = [mail for mail in candidates if int(mail.id) not in closed]
    if not candidates:
        return set()
    if thread_mails is None:
        conversations = {mail.conversation_id for mail in candidates if mail.conversation_id}
        thread_mails = (
            await _mail_store().list_mails(with_body=False, conversation_ids=conversations)
            if conversations else []
        )
    replies: dict[tuple[str, str], list[datetime]] = {}
    for row in thread_mails:
        if not row.conversation_id or row.received_at is None:
            continue
        if _contains_any(row.from_email, tracking.own_email_patterns) or _contains_any(
            row.folder, tracking.own_sent_folder_patterns
        ):
            replies.setdefault((str(row.customer_key), str(row.conversation_id)), []).append(row.received_at)

    def answered(mail: Any) -> bool:
        if not mail.conversation_id:
            return False
        return any(at > mail.received_at for at in replies.get((str(mail.customer_key), str(mail.conversation_id)), ()))

    candidates = [mail for mail in candidates if not answered(mail)]
    closed_ids = await _communication_closed_ids(db, (mail.id for mail in candidates))
    return {int(mail.id) for mail in candidates if int(mail.id) not in closed_ids}


async def mail_communication_followups(db: Any, message_ids: Sequence[int]) -> list[dict[str, Any]]:
    """把邮件 Owner 的待回复名单整理成“要你处理”卡要的来源行，保持名单顺序。"""

    ids = [int(item) for item in message_ids]
    if not ids:
        return []
    rows = await require_mail_channel().read_messages(db, message_ids=ids)
    return [
        {
            "channel": "mail",
            "source_id": int(row.id),
            "subject": row.subject or row.external_message_id or "",
            "sender": row.from_name or row.from_email or "",
            "received_at": row.received_at,
            "updated_at": row.updated_at or row.received_at,
        }
        for row in sorted(rows, key=lambda row: ids.index(int(row.id)))
    ]


async def close_mail_communication_followup(
    db: Any, *, channel: str, source_id: int, outcome: str, actor: str, notes: str
) -> dict[str, Any]:
    """所有者说已回复/无需回复：邮件 Owner 现有的审核写入记一条沟通关闭。"""

    if channel != "mail":
        raise ValueError(f"unsupported communication channel: {channel}")
    from .attention_policy import attention_policy

    return await attention_policy().settle_mail_review(
        db,
        message_id=int(source_id),
        review_status="skipped",
        actor=actor,
        notes=f"{notes}\n{COMMUNICATION_CLOSED_MARKER}:{outcome}",
    )
