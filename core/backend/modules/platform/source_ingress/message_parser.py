"""Route formal business sources to Business Agent semantic.

Bound text sources enter the durable SourceCluster runtime. Unbound sources
remain pending and produce grouped attention through its formal Owner.
"""

import logging
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from . import message_store
from .message_store import SourceMessage
from backend.modules.platform.agent_runtime.public import bindings_in_digest_order, binding_for_group
from backend.modules.platform.agent_runtime.public import ParseAttempt, record_parse_failure

logger = logging.getLogger(__name__)

PARSER_VERSION = "v2"


def _formal_agent_binding(
    message: SourceMessage,
):
    return binding_for_group(str(message.group_name or ""))


async def parse_text_message(message: SourceMessage, db: AsyncSession) -> ParseAttempt | None:
    """Queue bound sources; leave unbound text pending with grouped attention."""
    if not message_store.ready_for_reader(message):
        return None
    formal_binding = _formal_agent_binding(message)
    if formal_binding is None:
        message.parse_status = "pending"
        await db.commit()
        await message_store.save_message(message)
        return None

    from backend.config import settings
    if settings.generic_runtime and not message_store.verified_sender(message.sender):
        message.parse_status = "pending_review"
        await message_store.save_message(message)
        return None
    content = message.content.strip() if message.content else ""
    if not content:
        task = ParseAttempt(
            wechat_message_id=message.id,
            parser_version=PARSER_VERSION,
            status="failed",
            error="Empty content",
        )
        message.parse_status = "failed"
        await db.commit()
        await message_store.save_message(message)
        # 读单出错记在这条消息上（成功的不记）。
        return await record_parse_failure(task, message=message)
    return await formal_binding.queue_text(message=message, db=db)


async def parse_pending_text_messages(
    db: AsyncSession,
    *,
    limit: int = 200,
) -> int:
    """只解析 pending 文本消息。"""
    from backend.database import async_session

    rows = await _select_pending_message_rows(db, limit=limit)

    count = 0
    for msg_id, msg_type in rows:
        if msg_type != "text":
            continue

        async with async_session() as session:
            msg = await message_store.get_message(msg_id)
            if not msg or msg.parse_status != "pending" or msg.msg_type != "text":
                continue
            task = await parse_text_message(msg, session)
            if task is not None:
                count += 1

    return count


async def _select_pending_message_rows(
    db: AsyncSession,
    *,
    group_name: str | None = None,
    only_images: bool = False,
    limit: int = 50,
):
    bound_groups = {
        group for binding in bindings_in_digest_order()
        for group in binding.runtime_spec.group_names
    }
    # 先把绑定群条件下推到 ERPNext 查询再限制条数，避免非绑定群长期停在 pending 饿死绑定群文本（#3854）。
    target_groups = [group_name] if group_name else (None if only_images else sorted(bound_groups))
    if target_groups == []:
        return []
    candidates = await message_store.list_messages(
        states=["pending"],
        groups=target_groups,
        newest_first=True,
        limit=None if only_images else max(200, int(limit) * 4),
        with_content=False,
    )
    rows = [
        message for message in candidates
        if (message.msg_type == "image" or (message.msg_type == "text" and message.group_name in bound_groups))
        and (not only_images or message.msg_type == "image")
    ]
    rows.sort(key=lambda message: message.collected_at or datetime.min, reverse=True)
    return [(message.id, message.msg_type) for message in rows[:limit]]
