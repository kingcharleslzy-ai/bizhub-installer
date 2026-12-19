"""值班台从邮件发现的事件：这一轮待审、代理技术失败（含自己发出的邮件被当成来件）。

邮件表归本模块，所以在这里登记；客户键和“谁是我方”由企业的邮件渠道参数给。
邮件记在 ERPNext 往来记录上（邮件口），发现改成按事件读（``read_events``）；邮件待审记在 ERPNext 待办上，
“这一轮”的审核号经读单平台层的待审存取口查。当前状态按同一套判断读这封邮件：
办完了（所有者已读、已入账）值班台那条待办就按“来源已关”收掉，跟微信待审一样。
"""

from __future__ import annotations

from typing import Any

from .mail_channel_profile import classify_mail_direction, mail_channel_profile_for

_REVIEW_STATUSES = ("pending", "needs_review", "failed")


def _text(value: Any) -> str | None:
    """和原 SQL ``cast(x as text)`` 一样的时间文字（老库存的是“日期 时间”）。"""
    return value.strftime("%Y-%m-%d %H:%M:%S.%f") if value is not None else None


def duty_desk_source(registry: Any, *, include_recent_closed: bool, cutoff: str, recent_minutes: int) -> dict[str, Any]:
    profile = mail_channel_profile_for(registry)
    if profile is None:
        # 本企业没有邮件功能：不产生任何事件。
        return {"live_state": {}}
    customer_key = profile.customer_key
    direction = profile.direction

    def outgoing_self(mail: Any) -> bool:
        return classify_mail_direction(direction, from_email=mail.from_email, folder=mail.folder)[0] == "outgoing_self"

    def open_kind(mail: Any) -> str | None:
        """这封邮件现在算哪类值班事件（待审、技术失败），已办完的不算。"""
        if mail.customer_key != customer_key:
            return None
        if (mail.agent_status == "semantic_quarantined" or mail.review_status == "failed"
                or (outgoing_self(mail) and mail.review_status in ("pending", "needs_review", "agent_processed"))):
            return "mail_technical_failure"
        return "mail_review" if mail.review_status in _REVIEW_STATUSES else None

    async def read_events() -> list[dict[str, Any]]:
        from backend.modules.platform.agent_runtime.public import review_todo_store

        from . import mail_store

        mails = [mail for mail in await mail_store.list_mails(with_body=False) if open_kind(mail)]
        if not mails:
            return []
        # 邮件这一轮待审 = 最新一份还在待审的代理审核单（同微信待审单号）；换轮即新事件。
        rounds: dict[int, int] = {}
        for review in await review_todo_store.list_reviews(
                review_todo_store.MAIL, sources=["agent"], statuses=["needs_review"],
                source_ids=[mail.id for mail in mails]):
            rounds[review.mail_message_id] = max(review.id, rounds.get(review.mail_message_id, 0))
        events = []
        for mail in mails:
            round_id = rounds.get(mail.id)
            failure = open_kind(mail) == "mail_technical_failure"
            if not failure and round_id is None:
                continue
            events.append({
                "event_kind": "mail_technical_failure" if failure else "mail_review",
                "event_key": (f"mail-technical:{mail.id}:{mail.agent_status or mail.review_status}" if failure
                              else f"mail-review:{mail.id}:{round_id}"),
                "object_id": mail.id, "source_id": mail.id, "scope": mail.customer_key,
                "subject": mail.agent_classification or "",
                "status": mail.agent_status if mail.agent_status == "semantic_quarantined" else mail.review_status,
                "occurred_at": _text(mail.received_at or mail.created_at),
                "fingerprint": f"{mail.agent_status or ''}:{mail.review_status or ''}:{round_id if round_id is not None else ''}",
                "incident_key": f"incident:mail:{mail.id}",
                "owner_todo_keys": [review_todo_store.todo_key(review_todo_store.MAIL, round_id)] if round_id else [],
            })
        return events

    async def mail_state(event: dict[str, Any]) -> str:
        # 跟微信一样给当前状态：这封邮件办完了（所有者已读不用写库、已入账），值班台那条待办就按“来源已关”收掉。
        from . import mail_store

        mail = await mail_store.get_mail(int(event.get("object_id") or 0), with_body=False)
        if mail is None:
            return "missing"
        return "active" if open_kind(mail) == event.get("event_kind") else "inactive"

    return {"read_events": read_events, "live_state": {"mail_review": mail_state, "mail_technical_failure": mail_state}}
