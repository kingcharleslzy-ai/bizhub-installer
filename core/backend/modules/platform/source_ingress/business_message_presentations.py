"""Generic read model for business message presentations (消息块读单线第二轮).

展示摘要不再存小库的展示表，改成那条消息（群消息、邮件）往来记录上的【读单】评论：
- 第一行 ``【读单】<标题>``（给人看的标题），往下是来源摘要、``建议：`` 开头的建议，最后一行写展示版本；
- 机器用的整份展示（老展示表的各栏，含整份 payload）照值班台评论的隐藏标记写法藏在同一条评论里
  （``data-bizhub-presentation="<转义的 JSON>"``）；
- 另带一个小标记 ``data-bizhub-presentation-index``：工作台列表要的两样（事件包主消息是不是自己、
  是不是标了隐藏），列表按它筛，不用整份读回；
- 分类用往来记录自带的标签：标签只用固定的 11 个词，取分类说法里出现的那几个，一个都没有就是“其他”。

展示内容没变就不再记一条；变了另记一条，读的时候取每条往来记录最新那条。
可重建：重算一遍照样记出来。各业务的投影服务算内容，这里只管存、取。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, fields
from datetime import datetime
from html import escape
import re
from typing import Any, Iterable, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import decode_comment_payload

PRESENTATION_SCHEMA_VERSION = "business_message_presentation.v1"
PREFIX = "【读单】"
TAG_WORDS = ("销售", "采购", "收付款", "库存", "生长", "加工", "外协", "物流", "办公", "闲聊", "其他")
_FALLBACK_TAG = "其他"
_MARK_ATTR = "data-bizhub-presentation"
_INDEX_ATTR = "data-bizhub-presentation-index"
_MARK = re.compile(_MARK_ATTR + r'="([^"]*)"')
_CANONICAL_SELF, _CANONICAL_OTHER, _HIDDEN = "|c:self|", "|c:other|", "|s:hidden|"
_LIGHT_FIELDS = ["name", "reference_name", "creation"]
_CONTENT_FIELDS = ["name", "reference_name", "creation", "content"]
_TIME_FIELDS = ("source_updated_at", "last_good_at", "created_at", "updated_at")
# 比“内容变没变”时不算的栏（每次重算都会变的时刻）。
_VOLATILE_FIELDS = frozenset({"last_good_at", "updated_at", "created_at"})


class PresentationStoreUnavailable(RuntimeError):
    """ERPNext 读写不通，或这条消息还没有往来记录：这一轮不记、不读，原样往上报。"""


@dataclass
class MessagePresentation:
    """一条消息最近的展示摘要。属性名和老展示表的栏一样。"""

    source_channel: str
    source_id: int
    schema_version: str = PRESENTATION_SCHEMA_VERSION
    category: str = "other"
    category_label: str = "其他"
    headline: str = ""
    source_summary: str = ""
    ai_advice: str = ""
    payload_json: str = "{}"
    content_status: str = "source_fallback"
    technical_status: str = "not_run"
    source_updated_at: datetime | None = None
    last_good_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    # 这条展示给往来记录打上的标签（只记固定词里的）。
    tags: tuple[str, ...] = ()
    communication: str = field(default="", compare=False)
    comment: str = field(default="", compare=False)


_STORED_FIELDS = tuple(item.name for item in fields(MessagePresentation)
                       if item.name not in {"communication", "comment"})


def presentation_tags(category_label: Any) -> tuple[str, ...]:
    """分类说法里出现的固定标签词（按固定顺序）；一个都没有就是“其他”。"""
    label = str(category_label or "")
    found = tuple(word for word in TAG_WORDS if word != _FALLBACK_TAG and word in label)
    return found or (_FALLBACK_TAG,)


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger_errors() -> tuple[type[BaseException], ...]:
    from .message_store import MessageStoreUnavailable

    return _operations("LedgerError"), _operations("LedgerUnavailable"), MessageStoreUnavailable


async def _communications(source_channel: str, source_ids: Iterable[int]) -> dict[int, str]:
    """消息号 → 它那条往来记录号（群消息经消息口；邮件按来源键经扩展包找）；没有的不在结果里。"""
    ids = sorted({int(value) for value in source_ids})
    if not ids:
        return {}
    try:
        if source_channel == "wechat":
            from . import message_store

            return {number: message.name for number, message in (await message_store.get_messages(ids)).items()
                    if message.name}
        from .mail_communications import read_mail_communications

        erp = _operations("ErpClient").from_settings()
        try:
            rows = await read_mail_communications(erp, ids)
        finally:
            await erp.close()
        return {int(number): str(row["name"]) for number, row in rows.items() if row.get("name")}
    except _ledger_errors() as exc:
        raise PresentationStoreUnavailable(f"ERPNext 消息往来记录找不到：{exc}") from exc


async def _comments(names: Iterable[str], *, fields: list[str], token: str | None = None,
                    only: Iterable[str] | None = None) -> list[dict[str, Any]]:
    wanted = sorted({str(name) for name in names if name})
    if not wanted:
        return []
    filters: list = [["reference_doctype", "=", "Communication"], ["comment_type", "=", "Comment"],
                     ["reference_name", "in", wanted], ["content", "like", f"%{PREFIX}%"],
                     ["content", "like", f'%{_MARK_ATTR}="%']]
    if token:
        filters.append(["content", "like", f"%{token}%"])
    if only is not None:
        chosen = sorted({str(name) for name in only if name})
        if not chosen:
            return []
        filters.append(["name", "in", chosen])
    try:
        erp = _operations("ErpClient").from_settings()
        try:
            return await erp.list("Comment", fields=fields, filters=filters,
                                  order_by="creation asc, name asc", live=True)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise PresentationStoreUnavailable(f"ERPNext 展示摘要读不到：{exc}") from exc


async def _latest_names(names: Iterable[str]) -> dict[str, str]:
    """每条往来记录最新那条展示评论的评论号（只取号、不取正文）。"""
    latest: dict[str, str] = {}
    for row in await _comments(names, fields=_LIGHT_FIELDS):
        latest[str(row.get("reference_name") or "")] = str(row["name"])  # 从早到晚排，后面的盖前面的
    return latest


def _when(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _parse(row: Mapping[str, Any], *, source_channel: str, source_id: int) -> MessagePresentation | None:
    match = _MARK.search(str(row.get("content") or ""))
    if not match:
        return None
    try:
        data = decode_comment_payload(match.group(1))
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    values = {name: data[name] for name in _STORED_FIELDS if name in data}
    for name in _TIME_FIELDS:
        values[name] = _when(values.get(name))
    values["tags"] = tuple(values.get("tags") or ())
    values.update(source_channel=source_channel, source_id=int(source_id))
    return MessagePresentation(**values, communication=str(row.get("reference_name") or ""),
                               comment=str(row.get("name") or ""))


async def load_business_message_presentations(
    db: AsyncSession | None,
    *,
    source_channel: str,
    source_ids: Iterable[int],
) -> dict[int, MessagePresentation]:
    """每条消息最新的展示摘要（没有的不在结果里）。``db`` 不再用到，留着给原来的调用方。"""
    communications = await _communications(source_channel, source_ids)
    return await latest_communication_presentations(source_channel, communications)


async def latest_communication_presentations(
    source_channel: str, communications: Mapping[int, str],
) -> dict[int, MessagePresentation]:
    if not communications:
        return {}
    latest = await _latest_names(communications.values())
    by_name = {name: number for number, name in communications.items()}
    found: dict[int, MessagePresentation] = {}
    for row in await _comments(latest, fields=_CONTENT_FIELDS, only=latest.values()):
        number = by_name.get(str(row.get("reference_name") or ""))
        if number is not None and (record := _parse(row, source_channel=source_channel, source_id=number)):
            found[number] = record
    return found


async def load_presentation_marks(
    source_channel: str,
    source_ids: Iterable[int],
) -> dict[int, tuple[str | None, str | None]]:
    """工作台列表要的两样（只读小标记，不读整份）：事件包主消息（是自己就是自己的号，是别的消息就是 ``other``，
    没认就是空）、可见状态（标了隐藏就是 ``hidden``，否则空）。没有展示摘要的不在结果里。"""
    communications = await _communications(source_channel, source_ids)
    if not communications:
        return {}
    latest = await _latest_names(communications.values())
    if not latest:
        return {}
    hidden = {str(row["name"]) for row in await _comments(latest, fields=["name"], token=_HIDDEN,
                                                           only=latest.values())}
    selves = {str(row["name"]) for row in await _comments(latest, fields=["name"], token=_CANONICAL_SELF,
                                                           only=latest.values())}
    others = {str(row["name"]) for row in await _comments(latest, fields=["name"], token=_CANONICAL_OTHER,
                                                           only=latest.values())}
    marks: dict[int, tuple[str | None, str | None]] = {}
    for number, name in communications.items():
        comment = latest.get(name)
        if comment is None:
            continue
        canonical = str(number) if comment in selves else "other" if comment in others else None
        marks[number] = (canonical, "hidden" if comment in hidden else None)
    return marks


def _payload(record: MessagePresentation) -> dict[str, Any]:
    try:
        payload = json.loads(record.payload_json or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _index(record: MessagePresentation) -> str:
    payload = _payload(record)
    canonical = (payload.get("event_package") or {}).get("canonical_source_id")
    state = (payload.get("workbench_visibility") or {}).get("state")
    marks = ""
    if canonical is not None:
        marks += _CANONICAL_SELF if str(canonical) == str(int(record.source_id)) else _CANONICAL_OTHER
    if state == "hidden":
        marks += _HIDDEN
    return marks or "|"


def _stored(record: MessagePresentation) -> dict[str, Any]:
    stored = {name: getattr(record, name) for name in _STORED_FIELDS}
    for name in _TIME_FIELDS:
        value = stored.get(name)
        stored[name] = value.replace(tzinfo=None).isoformat() if isinstance(value, datetime) else value
    stored["tags"] = list(record.tags)
    return stored


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def comment_content(record: MessagePresentation) -> str:
    lines = [f"{PREFIX}{_one_line(record.headline) or '消息待核对'}"]
    if _one_line(record.source_summary):
        lines.append(_one_line(record.source_summary))
    if _one_line(record.ai_advice):
        lines.append(f"建议：{_one_line(record.ai_advice)}")
    lines.append(f"分类：{record.category_label}；展示版本 {record.schema_version}")
    payload = escape(json.dumps(_stored(record), ensure_ascii=False, sort_keys=True, default=str), quote=True)
    text = "<br>".join(escape(line) for line in lines)
    return f'<p {_INDEX_ATTR}="{_index(record)}" {_MARK_ATTR}="{payload}">{text}</p>'


def _unchanged(previous: MessagePresentation | None, record: MessagePresentation) -> bool:
    if previous is None:
        return False
    return all(getattr(previous, name) == getattr(record, name)
               for name in _STORED_FIELDS if name not in _VOLATILE_FIELDS)


async def save_business_message_presentations(
    records: Iterable[MessagePresentation],
    *,
    previous: Mapping[int, MessagePresentation],
) -> int:
    """把这几条展示摘要记成【读单】评论（内容和上一条一样的不再记），并按分类改往来记录的标签。
    评论一次办完（要么全记上、要么全没记）；返回新记了几条。"""
    records = list(records)
    for record in records:
        record.tags = presentation_tags(record.category_label)
    changed = [record for record in records if not _unchanged(previous.get(int(record.source_id)), record)]
    if not changed:
        return 0
    by_channel: dict[str, list[MessagePresentation]] = {}
    for record in changed:
        by_channel.setdefault(record.source_channel, []).append(record)
    names: dict[tuple[str, int], str] = {}
    for channel, items in by_channel.items():
        found = await _communications(channel, (item.source_id for item in items))
        names.update(((channel, number), name) for number, name in found.items())
    missing = sorted(f"{record.source_channel}:{record.source_id}" for record in changed
                     if (record.source_channel, int(record.source_id)) not in names)
    if missing:
        raise PresentationStoreUnavailable(f"这几条消息还没有往来记录，展示摘要记不上：{'、'.join(missing[:20])}")
    try:
        erp = _operations("ErpClient").from_settings()
        try:
            await erp.apply([{"op": "comment", "doctype": "Communication",
                              "name": names[(record.source_channel, int(record.source_id))],
                              "note": comment_content(record)} for record in changed])
            for record in changed:
                name = names[(record.source_channel, int(record.source_id))]
                before = set(previous[int(record.source_id)].tags) if int(record.source_id) in previous else set()
                for tag in sorted(before - set(record.tags)):
                    await erp.call("frappe.desk.doctype.tag.tag.remove_tag", tag=tag, dt="Communication", dn=name)
                for tag in record.tags:
                    if tag not in before:
                        await erp.call("frappe.desk.doctype.tag.tag.add_tag", tag=tag, dt="Communication", dn=name)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise PresentationStoreUnavailable(f"ERPNext 展示摘要记不进去：{exc}") from exc
    return len(changed)


def persisted_presentation_payload(
    row: MessagePresentation | None,
) -> dict[str, Any]:
    """Read a shared persisted snapshot without rebuilding or applying facts."""
    if row is None:
        return {}
    value = row.payload_json
    try:
        payload = value if isinstance(value, dict) else json.loads(value)
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("schema_version") != PRESENTATION_SCHEMA_VERSION:
        return {}
    return payload


def presentation_summary(
    payload: dict[str, Any],
    *,
    default_headline: str,
    default_ai_advice: str,
    default_source_summary: str,
) -> dict[str, Any]:
    return {
        "schema_version": payload.get("schema_version") or PRESENTATION_SCHEMA_VERSION,
        "category": payload.get("category") or "other",
        "category_label": payload.get("category_label") or "其他",
        "headline": payload.get("headline") or default_headline,
        "ai_advice": payload.get("ai_advice") or default_ai_advice,
        "source_summary": payload.get("source_summary") or default_source_summary,
        "technical": payload.get("technical") or {},
        "fallback_level": payload.get("fallback_level") or "source",
        "content_status": payload.get("content_status") or "source_fallback",
        "business_state": payload.get("business_state") or "",
        "business_status_label": payload.get("business_status_label") or "",
        "business_date": payload.get("business_date") or "",
        "formal_status": payload.get("formal_status") or "",
        "formal_status_label": payload.get("formal_status_label") or "",
        "requires_action": bool(payload.get("requires_action")),
        "event_message_count": int(
            (payload.get("event_package") or {}).get("message_count") or 1
        ),
        # 列表一句话标题与详情共用同一读时重算：压缩摘要必须带上正式回读
        # sections，否则旧持久化行在列表里只能退回旧 headline 文案。
        "formal_result": {
            "sections": (payload.get("formal_result") or {}).get("sections") or [],
        },
    }
