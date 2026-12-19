"""读单尝试只留出错的：记成那条群消息往来记录上的一条【读单出错】评论（消息块读单线第二轮）。

原来每读一次在读单尝试老表记一行（成功、失败都记）；现在成功的不再记，失败的经消息口
``comment_on_message`` 在那条群消息上记一句：第几次、读单程序、原因。

评论正文（纯文字，消息口按行转成网页写法）：
- 第一行 ``【读单出错】第 N 次，读单程序 <版本>``；
- 第二行起 ``原因：<出错原因>``（原因有几行就几行）。

调用方原来拿到的“读单尝试”行换成 ``ParseAttempt``（栏名照旧）；没有行号了，``id`` 为空。
消息口和 ERPNext 客户端都经组合能力借（消息平台、运维模块依赖本模块，不能反过来直接引用）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from typing import Any, Iterable

from backend.timeutils import utc_now

from .original_source_read import source_message_store

PREFIX = "【读单出错】"
# 消息停在这两种读单状态才算读坏了（值班台的重读入口也只认已隔离）。
READ_FAILURE_STATES = ("semantic_quarantined", "failed")
_REASON = "原因："
_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li)>", re.I)
_TAG = re.compile(r"<[^>]*>")
_COMMENT_FIELDS = ["name", "content", "creation", "reference_name"]


@dataclass
class ParseAttempt:
    """一次读单尝试（栏名和老读单尝试表一样）。只有失败的会记下来。"""

    wechat_message_id: int
    parser_version: str = "v1"
    status: str = "pending"
    raw_output_json: str | None = None
    parsed_type: str | None = None
    parsed_data_json: str | None = None
    confidence: float | None = None
    error: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    id: int | None = None


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _store_unavailable() -> type[BaseException]:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", "MessageStoreUnavailable")


def _lines(content: Any) -> list[str]:
    return [unescape(_TAG.sub("", part)) for part in _BREAK.split(str(content or ""))]


def failure_reason(content: Any) -> str:
    """从【读单出错】评论里取出原因（第二行起，去掉“原因：”）。"""
    lines = _lines(content)
    for index, line in enumerate(lines):
        if line.startswith(_REASON):
            return "\n".join([line[len(_REASON):], *lines[index + 1:]]).strip()
    return ""


async def _failure_comments(names: Iterable[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """每条往来记录上的【读单出错】评论，从早到晚。"""
    wanted = sorted({str(name) for name in names or () if name})
    found: dict[str, list[dict[str, Any]]] = {name: [] for name in wanted}
    if names is not None and not wanted:
        return found
    filters = [["reference_doctype", "=", "Communication"], ["comment_type", "=", "Comment"],
               ["content", "like", f"%{PREFIX}%"]]
    if wanted:
        filters.append(["reference_name", "in", wanted])
    try:
        erp = _operations("ErpClient").from_settings()
        try:
            rows = await erp.list("Comment", fields=_COMMENT_FIELDS, live=True,
                                  filters=filters, order_by="creation asc, name asc")
        finally:
            await erp.close()
    except (_operations("LedgerError"), _operations("LedgerUnavailable")) as exc:
        raise _store_unavailable()(f"ERPNext 读单出错记录读不到：{exc}") from exc
    for row in rows:
        if _lines(row.get("content"))[0].startswith(PREFIX):
            found.setdefault(str(row.get("reference_name") or ""), []).append(row)
    return found


async def record_parse_failure(attempt: ParseAttempt, *, message: Any = None) -> ParseAttempt:
    """在这条群消息上记一条【读单出错】（第几次、原因）；``status`` 不是失败的不记。
    消息口读写不通原样往上抛（不吞）。"""
    if attempt.status != "failed":
        return attempt
    store = source_message_store()
    if message is None or not getattr(message, "name", ""):
        message = await store.get_message(int(attempt.wechat_message_id))
    if message is None or not message.name:
        raise _store_unavailable()(f"ERPNext 里没有群消息 {attempt.wechat_message_id}")
    times = len((await _failure_comments([message.name])).get(message.name) or ()) + 1
    reason = str(attempt.error or "").strip() or "没写原因"
    await store.comment_on_message(
        message, f"{PREFIX}第 {times} 次，读单程序 {attempt.parser_version}\n{_REASON}{reason}")
    return attempt


async def record_parse_failures(attempts: Iterable[ParseAttempt]) -> None:
    """一批读单尝试里失败的各记一条（同一批的群消息一次取齐）。"""
    failed = [attempt for attempt in attempts if attempt.status == "failed"]
    if not failed:
        return
    messages = await source_message_store().get_messages(sorted({int(item.wechat_message_id) for item in failed}))
    for attempt in failed:
        await record_parse_failure(attempt, message=messages.get(int(attempt.wechat_message_id)))


async def open_wechat_read_failures(source_ids: Iterable[int] | None = None) -> dict[int, dict[str, Any]]:
    """Find failures on the still-open message itself, independently of its cluster.

    读坏了只按消息当前的读单状态认（已隔离、失败）；【读单出错】评论只是历史，用来写原因。
    12-07 按“有出错评论”派给值班台的消息其实已自动排回重读，值班台重读入口按状态拒收，四件只好交开发（所有者批改成一种判法）。
    """
    from . import review_todo_store

    store = source_message_store()
    filters = [["status", "=", "Open"], ["bizhub_source_key", "like", store.KEY_PREFIX + "%"],
               [store.STATE_FIELD, "in", list(READ_FAILURE_STATES)]]
    if source_ids is not None:
        keys = sorted({store.source_key(value) for value in source_ids})
        if not keys:
            return {}
        filters.append(["bizhub_source_key", "in", keys])
    rows = await store._list(filters)
    comments = await _failure_comments(row["name"] for row in rows)
    messages = {message.id: message for row in rows if (message := store._record(row)) is not None}
    failures: dict[int, dict[str, Any]] = {}
    for number, message in messages.items():
        history = comments.get(message.name) or ()
        latest = history[-1] if history else {}
        when = message.occurred_at
        failures[number] = {
            "event_kind": "wechat_technical_failure", "event_key": f"wechat-technical:{number}:semantic_quarantined",
            "object_id": number, "source_id": number, "scope": message.group_name,
            "subject": message.group_name, "status": message.parse_status,
            "occurred_at": when.strftime("%Y-%m-%d %H:%M:%S.%f") if when else None,
            "fingerprint": str(latest.get("name") or message.parse_status),
            "incident_key": f"incident:wechat:{number}",
            "reason": failure_reason(latest.get("content")) or "读单出错，尚未入账",
        }
    covered: set[int] = set()
    if failures:
        for review in await review_todo_store.list_reviews(review_todo_store.WECHAT, statuses=["pending"]):
            if review.wechat_message_id is not None:
                covered.add(int(review.wechat_message_id))
            try:
                payload = json.loads(review.suggested_data_json or "{}")
            except ValueError:
                continue
            if isinstance(payload, dict):
                for ref in payload.get("source_refs") or ():
                    kind, _, number = str(ref).partition(":")
                    if kind == "wechat" and number.isdecimal():
                        covered.add(int(number))
    failed_ids = sorted(failures.keys() - covered)
    for start in range(0, len(failed_ids), 200):
        for message in (await store.get_messages(failed_ids[start:start + 200], with_links=True)).values():
            if message.links:
                covered.add(message.id)
    return {number: failures[number] for number in failed_ids if number not in covered}
