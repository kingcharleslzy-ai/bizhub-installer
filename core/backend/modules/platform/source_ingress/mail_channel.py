"""平台的邮件渠道：按企业交来的邮件渠道参数，给消息平台列表、计数、待处理投影、同步情况和有界读取。

合并两个来源、状态口径和计数是通用消息平台（platform.message_operations）的事；
客户键、邮件分类名、report 目录与同步文件清单由企业的邮件渠道参数给。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from functools import partial
from dataclasses import fields
from pathlib import Path
from typing import Any, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from backend.timeutils import utc_now
from backend.kernel.runtime.public import business_iso

from .mail_channel_profile import MailChannelProfile, require_mail_channel_profile
from .workbench_policy import MailMessageRead, MailReviewRead, MessageMailChannel
from . import mail_store


def latest_datetime(values: list[Any]) -> Any:
    candidates = [value for value in values if value is not None]
    if not candidates:
        return None
    return max(candidates)



def _mail_sync_time_from_batch(sync_batch_id: str | None) -> datetime | None:
    match = re.match(require_mail_channel_profile().sync_batch_pattern, str(sync_batch_id or "").strip())
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _file_mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).replace(microsecond=0)
    except OSError:
        return None


def _csv_row_count(path: Path) -> int:
    if not path.is_file() or path.stat().st_size == 0:
        return 0
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return max(0, sum(1 for _line in handle) - 1)
    except OSError:
        return 0


def report_file_status(report_dir: Path, filenames: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    status: dict[str, dict[str, Any]] = {}
    for filename in filenames:
        path = report_dir / filename
        item: dict[str, Any] = {
            "exists": path.is_file(),
            "updated_at": _file_mtime(path),
        }
        if filename.endswith(".csv"):
            item["row_count"] = _csv_row_count(path)
        status[filename] = item
    return status


def latest_file_time(files: dict[str, dict[str, Any]]) -> datetime | None:
    return latest_datetime([item.get("updated_at") for item in files.values()])


def _parse_iso_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def json_file_status(path: Path, *, manifest_extractor: Callable[[Any], Any] | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "exists": path.is_file(),
        "updated_at": _file_mtime(path),
    }
    if not path.is_file():
        return item
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        item["parse_status"] = "invalid_json"
        return item
    item["parse_status"] = "ok"
    item["schema"] = payload.get("schema") if isinstance(payload, dict) else None
    generated_at = _parse_iso_datetime(payload.get("generated_at")) if isinstance(payload, dict) else None
    item["generated_at"] = generated_at
    manifest = manifest_extractor(payload if isinstance(payload, dict) else None) if manifest_extractor else None
    if manifest:
        item["canonical_manifest"] = manifest
    return item


async def _customer_mails(customer_key: str, *, with_body: bool = False) -> list[mail_store.MailRecord]:
    """本客户的全部邮件（默认不取正文）。客户键记在读单结果里，取回后按属性筛（建议并进邮件口）。"""
    return [mail for mail in await mail_store.list_mails(with_body=with_body) if mail.customer_key == customer_key]


async def mail_sync_summary(db: AsyncSession) -> dict[str, Any]:
    profile = require_mail_channel_profile()
    mails = await _customer_mails(profile.customer_key)
    latest_received_at = latest_datetime([mail.received_at for mail in mails])
    latest_imported_at = latest_datetime([mail.created_at for mail in mails])
    latest_updated_at = latest_datetime([mail.updated_at for mail in mails])
    latest_batch_rows = [
        mail.sync_batch_id
        for mail in sorted(
            (mail for mail in mails if mail.sync_batch_id is not None),
            key=lambda mail: mail.updated_at or datetime.min,
            reverse=True,
        )[:20]
    ]
    latest_sync_batch_time = latest_datetime(
        [value for value in (_mail_sync_time_from_batch(row) for row in latest_batch_rows) if value is not None]
    )
    latest_synced_at = latest_sync_batch_time or latest_updated_at or latest_imported_at
    report_sync = profile.report_sync_summary(latest_raw_synced_at=latest_synced_at)
    raw_sync = report_sync["raw_mail_sync"]
    fact_sync = report_sync["fact_report_sync"]
    # 邮件存取口的时刻是世界时（不带时区），交给页面经内核统一出口带 +08:00（全站北京时间口径，#3880）。
    latest_received_at, latest_imported_at, latest_updated_at, latest_synced_at = (
        business_iso(value, naive="utc")
        for value in (latest_received_at, latest_imported_at, latest_updated_at, latest_synced_at)
    )
    return {
        "latest_mail_received_at": latest_received_at,
        "latest_mail_imported_at": latest_imported_at,
        "latest_mail_updated_at": latest_updated_at,
        "latest_mail_synced_at": latest_synced_at,
        "sync_frequency_label": profile.sync_frequency_label,
        "raw_mail_sync": {
            **raw_sync,
            "latest_mail_received_at": latest_received_at,
            "latest_mail_imported_at": latest_imported_at,
            "latest_mail_updated_at": latest_updated_at,
            "latest_mail_synced_at": latest_synced_at,
        },
        "fact_report_sync": fact_sync,
        "report_dir": report_sync.get("report_dir"),
        "source": "erpnext_communication",
    }


async def read_mail_messages(db, *, message_ids) -> list[MailMessageRead]:
    ids = tuple(set(int(value) for value in message_ids))
    if not ids:
        return []
    if len(ids) > 10_000:
        raise ValueError("mail_message_read_bound_exceeded")
    customer_key = require_mail_channel_profile().customer_key
    rows = [mail for mail in (await mail_store.get_mails(ids, with_body=False)).values()
            if mail.customer_key == customer_key]
    return [MailMessageRead(**{field.name: getattr(row, field.name) for field in fields(MailMessageRead)}) for row in rows]


async def read_mail_reviews(
    db, *, message_ids=None, review_ids=None, statuses=None, source=None,
    record_type=None, include_untyped=False, agent_name=None, before_id=None, limit=10_000,
) -> list[MailReviewRead]:
    if not 0 < limit <= 10_000:
        raise ValueError("mail_review_read_bound_invalid")
    # 邮件审核记录记在 ERPNext 待办上（待审存取口），邮件在 ERPNext 往来记录上：先查审核记录，再按邮件号核客户键。
    from backend.modules.platform.agent_runtime.public import review_todo_store

    of_agent = None
    predicate = None
    if agent_name is not None:
        from backend.modules.platform.agent_runtime.public import REVIEW_VERSION

        def predicate(row: Any) -> bool:
            # 建议里记着决定号、是这一版、还没写案情说明（读单助手对不对再按决定号查决定核，原来是连决定表）。
            try:
                payload = json.loads(row.final_data_json or "")
            except (TypeError, ValueError):
                return False
            return (isinstance(payload, dict) and payload.get("decision_id") is not None
                    and payload.get("schema_version") == REVIEW_VERSION and "case_explanation" not in payload)

        of_agent = partial(_reviews_of_agent, agent_name=agent_name)
    elif message_ids is None and review_ids is None:
        raise ValueError("mail_review_source_bound_required")
    found = await review_todo_store.list_reviews(
        "mail", source_ids=None if message_ids is None else tuple(message_ids),
        ids=None if review_ids is None else tuple(review_ids),
        statuses=None if statuses is None else tuple(statuses),
        sources=None if source is None else [source],
        types=None if record_type is None else [record_type], include_untyped=include_untyped,
        id_below=before_id, predicate=predicate, newest_first=True,
    )
    rows = await _customer_reviews(found, limit + 1, keep=of_agent)
    if len(rows) > limit and agent_name is None:
        raise ValueError("mail_review_read_incomplete")
    return [MailReviewRead(**{field.name: getattr(row, field.name) for field in fields(MailReviewRead)}) for row in rows[:limit]]


async def _reviews_of_agent(batch: list[Any], *, agent_name: str) -> list[Any]:
    """建议里记着的那张读单决定是这个读单助手的（原来连决定表 ``decision_id = 建议里的 decision_id``）。"""
    from backend.modules.platform.agent_runtime.public import read_decision_store

    def decision_id(row: Any) -> str:
        try:
            payload = json.loads(row.final_data_json or "")
        except (TypeError, ValueError):
            return ""
        return str(payload.get("decision_id") or "") if isinstance(payload, dict) else ""

    ids = [decision_id(row) for row in batch]
    decisions = await read_decision_store.get_decisions(ids, blobs=())
    return [row for row, key in zip(batch, ids) if key in decisions and decisions[key].agent_name == agent_name]


async def _customer_reviews(rows: list[Any], wanted: int, keep=None) -> list[Any]:
    """按原顺序分段看审核记录，只留本客户邮件的，取够 ``wanted`` 条为止（原来是连邮件表按客户键筛）。
    ``keep``：再按审核记录以外的条件筛一段（如决定的读单助手），原来连表做的。"""

    customer_key = require_mail_channel_profile().customer_key
    owned: dict[int, bool] = {}
    kept: list[Any] = []
    offset, step = 0, max(wanted, 200)
    while len(kept) < wanted:
        batch = rows[offset:offset + step]
        if not batch:
            break
        offset += len(batch)
        unknown = {int(row.mail_message_id) for row in batch} - set(owned)
        if unknown:
            found = await mail_store.get_mails(unknown, with_body=False)
            owned.update({number: number in found and found[number].customer_key == customer_key for number in unknown})
        owned_rows = [row for row in batch if owned[int(row.mail_message_id)]]
        kept.extend(await keep(owned_rows) if keep is not None and owned_rows else owned_rows)
    return kept[:wanted]


async def mail_pending_count(db, *, customer_key):
    from .mail_workbench_service import workbench_status_mails

    if customer_key != require_mail_channel_profile().customer_key:
        raise ValueError("mail_customer_not_registered")
    return len(await workbench_status_mails("pending", customer_key=customer_key, db=db))


async def mail_thread_message_ids(db, *, message_id) -> set[int]:
    """同一封邮件所在会话（同来源、同客户、同会话号）的全部邮件编号；没有这封或没有会话号时为空。"""

    message = await mail_store.get_mail(int(message_id), with_body=False)
    if message is None or not str(message.conversation_id or "").strip():
        return set()
    return {int(mail.id) for mail in await _customer_mails(message.customer_key)
            if mail.source == message.source and mail.conversation_id == message.conversation_id}


def message_mail_channel(profile: MailChannelProfile) -> MessageMailChannel:
    from .mail_workbench_service import (
        count_mail_workbench_conversations,
        list_mail_workbench_messages,
        summarize_mail_workbench_pending,
    )

    return MessageMailChannel(
        list_messages=partial(list_mail_workbench_messages, customer_key=profile.customer_key),
        count_conversations=partial(count_mail_workbench_conversations, customer_key=profile.customer_key),
        pending_summary=partial(summarize_mail_workbench_pending, customer_key=profile.customer_key),
        sync_summary=mail_sync_summary,
        read_messages=read_mail_messages,
        read_reviews=read_mail_reviews,
        pending_count=mail_pending_count,
        thread_message_ids=mail_thread_message_ids,
        class_labels=profile.class_labels,
        reply_required_label=profile.reply_required_label,
    )


async def open_mail_review_rows(db, *, limit: int | None) -> list[Any]:
    """The bounded list of mail messages still awaiting a human review."""

    from .mail_workbench_service import OPEN_REVIEW_STATUSES

    open_statuses = tuple(OPEN_REVIEW_STATUSES)
    customer = require_mail_channel_profile().customer_key
    candidates = [mail for mail in await mail_store.list_mails(with_review_result=True, with_body=False)
                  if mail.customer_key == customer and mail.review_status in open_statuses]
    # 收到时刻倒序、没时刻的排最后，同时刻按号倒序（同原来的排序）。
    candidates.sort(key=lambda mail: (mail.received_at is not None, mail.received_at or datetime.min, mail.id),
                    reverse=True)
    selected = candidates[:limit]
    if len(selected) > 10_000:
        raise ValueError("mail_message_read_bound_exceeded")
    return [MailMessageRead(**{field.name: getattr(mail, field.name) for field in fields(MailMessageRead)})
            for mail in selected]


async def settle_mail_review(db, *, message_id: int, review_status: str, actor: str, notes: str) -> dict[str, Any]:
    """所有者对这封邮件这一轮待审的处置，邮件审核 Owner 的终态：skipped＝看过、不用写库（往来邮件
    记为已读，带入账建议的作废那份建议）；approved＝按待审单原样入账。所有渠道经统一处理入口调这一个。"""

    detail = await require_mail_channel_profile().submit_review(
        db,
        message_id=int(message_id),
        review_status=review_status,
        reviewer=actor,
        notes=notes,
        authenticated_actor=actor,
    )
    if detail is None:
        raise LookupError("mail_message_not_found")
    return {"message_id": int(message_id), "review_status": detail.get("review_status")}


# 带提示重做的提示和微信一样记在“这封邮件的读单记录”里：读单员工每次读这封邮件都把记过的提示当成
# 这封邮件的澄清（同微信“这批来源的澄清”），提示一变执行身份就变，不复用旧结果。
MAIL_HINT_RUNNER = "duty_board_hint"
MAIL_HINT_MAX_CHARS = 2000


async def requeue_mail_with_hint(db, *, message_id: int, hint: str, actor: str,
                                 review_id: int | None = None) -> dict[str, Any]:
    """让读单员工带这段提示把这封邮件重新读一遍（排回读单队列，读完照常出结论或待审）。"""

    text = str(hint or "").strip()
    if not text or len(text) > MAIL_HINT_MAX_CHARS:
        raise ValueError(f"hint must be 1-{MAIL_HINT_MAX_CHARS} characters")
    message = await mail_store.get_mail(int(message_id), with_body=False)
    if message is None:
        raise ValueError("mail message not found")
    now = utc_now()
    # 先记提示、再排回队列：读单员工一读到“等重试”就要能读到这段提示。
    await mail_store.comment_on_mail(
        message, mail_store.HINT_TAG, text,
        runner=MAIL_HINT_RUNNER, status="hint", customer_key=message.customer_key, workflow_key=message.workflow_key,
        input_json=json.dumps({"owner_hint": text, "actor": str(actor or ""),
                               "review_id": int(review_id) if review_id else None}, ensure_ascii=False),
        started_at=now.isoformat(), completed_at=now.isoformat(),
    )
    message = await mail_store.update_mail(int(message.id), agent_status="retry_pending",
                                           agent_summary="hinted_reprocess")
    return {"message_id": int(message.id), "agent_status": message.agent_status, "hint": text}


async def mail_owner_hints(db, *, message_id: int) -> list[str]:
    """这封邮件记过的重做提示（按先后）。"""

    rows = [item.get("input_json") for item in await mail_store.mail_comments(int(message_id), mail_store.HINT_TAG)
            if item.get("runner") == MAIL_HINT_RUNNER]
    hints = []
    for raw in rows:
        try:
            value = str((json.loads(raw or "{}") or {}).get("owner_hint") or "").strip()
        except (TypeError, ValueError):
            value = ""
        if value:
            hints.append(value)
    return hints


async def mail_rereading(db, *, message_id: int) -> bool:
    """这封邮件还排在读单队列里（重做没读完）。"""

    message = await mail_store.get_mail(int(message_id), with_body=False)
    status = message.agent_status if message is not None else None
    return status in ("not_run", "retry_pending")


async def open_communication_followups(db) -> list[dict[str, Any]]:
    """待回复跟踪的通用规则用在邮件 Owner 的待处理投影里；名单与消息页“待回复”计数同一份。"""

    from backend.modules.platform.agent_attention.public import mail_communication_followups

    from .mail_workbench_service import summarize_mail_workbench_pending

    return await mail_communication_followups(db, (await summarize_mail_workbench_pending(db))["reply_required_ids"])
