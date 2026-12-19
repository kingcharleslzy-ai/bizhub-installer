"""Attention change feed for numbered ToDos and pending source reviews."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .read_scope import uses_local_business_history

STREAM_CONTRACT = "attention.stream.v1"
VERSION_CONTRACT = "attention.version.v1"

STREAM_POLL_SECONDS = 15.0
STREAM_HEARTBEAT_SECONDS = 20.0
# Mail part of the version for an enterprise without a mail channel.
NO_MAIL_CHANNEL = "-"

async def attention_stream_version(db: AsyncSession) -> str:
    from .attention_policy import attention_policy
    from .native_todo_reader import NativeAttentionUnavailable, read_native_attention

    try:
        items = await read_native_attention()
    except NativeAttentionUnavailable:
        items = None
    # 待审记在 ERPNext 待办上：读单平台层依赖本模块，经它登记的组合能力借待审存取口（开着的微信待审号，按号排）。
    from backend.architecture.profile_registry import get_runtime_registry

    review_store = get_runtime_registry().resolve_capability("platform.agent_runtime.composition", "review_todo_store")
    reviews = ",".join(str(review.id) for review in await review_store.list_reviews(
        review_store.WECHAT, statuses=["pending"])) or None
    policy = attention_policy()
    mail = (
        str(int(await policy.mail_channel().pending_count(db, customer_key=policy.mail_review_customer_key)))
        if policy.mail_channel is not None else NO_MAIL_CHANNEL
    )
    signature = None if items is None else [(item["key"], item["kind"], item["modified"]) for item in items]
    return "v7:" + hashlib.sha256(json.dumps([signature, reviews, mail]).encode()).hexdigest()[:20]


async def read_business_data_version(db: AsyncSession) -> dict[str, Any]:
    if not uses_local_business_history():
        # The client falls back to its normal cache TTL without a revision.
        return {}
    row = (await db.execute(text(
        "SELECT epoch, version, updated_at FROM business_data_revisions WHERE id = 1"
    ))).one()
    return {"epoch": row[0], "version": int(row[1]), "as_of": str(row[2]).replace(" ", "T")}


def _attention_changed_event(version: str, data_version: dict[str, Any]) -> str:
    payload = json.dumps(
        {"type": "attention_changed", "version": version, "data_version": data_version},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"event: attention_changed\ndata: {payload}\n\n"


async def attention_stream_events(
    *,
    is_disconnected: Any = None,
    poll_seconds: float = STREAM_POLL_SECONDS,
    heartbeat_seconds: float = STREAM_HEARTBEAT_SECONDS,
    shutdown_event: Any = None,
) -> AsyncIterator[str]:
    """Yield one SSE chunk whenever the attention-list version changes.

    The first chunk carries the current version so a reconnecting page can
    sync its baseline; afterwards only changes and heartbeats are sent.
    ERPNext supplies the open ToDo versions, and review versions come from their owners.
    """

    from backend.database import async_session

    yield "retry: 5000\n\n"
    last_version: str | None = None
    last_data_version = None
    last_heartbeat = 0.0
    while shutdown_event is None or not shutdown_event.is_set():
        try:
            async with (async_session() if uses_local_business_history() else AsyncSession()) as session:
                version = await attention_stream_version(session)
                current = await read_business_data_version(session)
                data_version = {key: current[key] for key in ("epoch", "version")} if current else {}
        except Exception:
            version = last_version
            data_version = last_data_version
        now = time.monotonic()
        if data_version is not None and (last_version is None or version != last_version or data_version != last_data_version):
            last_version = version
            last_data_version = data_version
            last_heartbeat = now
            yield _attention_changed_event(version, data_version)
        elif now - last_heartbeat >= heartbeat_seconds:
            last_heartbeat = now
            yield ": heartbeat\n\n"
        if is_disconnected is not None and await is_disconnected():
            return
        if shutdown_event is None:
            await asyncio.sleep(max(1.0, poll_seconds))
        else:
            # Wake on the server signal before Uvicorn waits for connections.
            # The short read above has exited its session before this wait.
            try:
                await asyncio.wait_for(
                    shutdown_event.wait(), timeout=max(1.0, poll_seconds)
                )
            except TimeoutError:
                pass
