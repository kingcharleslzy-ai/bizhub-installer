"""人工纠正经验记在 ERPNext 自带的评论（Comment）上（消息块读单线第二轮）。

一条经验＝一条【人工纠正经验】评论，挂在这条经验的来源往来记录上（群消息、邮件各自那条往来记录；
来源有几条就每条各挂一份同样的，按来源查时走往来记录这一栏的索引）。整份事件（老经验表的所有栏）
照值班台评论的隐藏标记写法藏在评论里（``data-bizhub-experience="<转义的 JSON>"``），人看的是第一行起的几句话。

另带一个查找用的标记 ``data-bizhub-experience-index``：几个短摘要（防重键、事件号、撤回了谁、哪张待审、
助手、单据种类、来源种类、真值状态、人工决定），用 ``|`` 隔开；按它们缩小范围，再在程序里逐栏核对。

和老表的对应：
- 老表的整数号 ``id`` 不再有；历史搬过来的保留在 ``id``（新记的为空）。
- ``invalidates_event_id`` 记被撤回那条的事件号（``event_id``，字符串），不再是整数号。
- 时刻 ``created_at``、``confirmed_at`` 照老表记世界时、不带时区。

ERPNext 客户端从运维模块登记的组合能力借（做法和值班台待办同一处）；来源往来记录经消息平台登记的组合能力找。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from backend.config import settings
from backend.kernel.runtime.public import decode_comment_payload

PREFIX = "【人工纠正经验】"
_MARK_ATTR = "data-bizhub-experience"
_INDEX_ATTR = "data-bizhub-experience-index"
_MARK = re.compile(_MARK_ATTR + r'="([^"]*)"')
_COMMENT_FIELDS = ["name", "content", "creation", "reference_doctype", "reference_name"]
# 来源种类 → 往来记录来源键的写法（和整库搬迁写进去的同一种）。
_SOURCE_KINDS = ("wechat", "mail")
_SUMMARY_FIELDS = 6
_SUMMARY_VALUE_CHARS = 80
# 按评论建立时刻缩小范围时多放宽的一段（后端和 ERPNext 两边的钟差一点也不漏），再按事件自己的时刻精确筛。
_CREATION_MARGIN = timedelta(days=1)


class ReviewExperienceStoreUnavailable(RuntimeError):
    """ERPNext 读写不通，或经验没有可挂的来源往来记录：这一笔不记、不读，原样往上报。"""


@dataclass
class ReviewExperienceEvent:
    """一条人工纠正经验。属性名和老经验表的栏一样（``invalidates_event_id`` 改成被撤回那条的事件号）。"""

    event_id: str
    event_key: str
    schema_version: str = ""
    truth_gate_version: str = ""
    source_kind: str = ""
    source_refs_json: str = "[]"
    source_identity_hash_version: str | None = None
    source_sha256_json: str = "{}"
    source_manifest_hash: str | None = None
    source_cluster_id: str | None = None
    agent_name: str = ""
    record_type: str = ""
    review_kind: str = ""
    review_id: str | None = None
    resolution_kind: str = ""
    resolution_reason_code: str | None = None
    truth_status: str = "report_only"
    experience_category: str = ""
    original_decision_id: str | None = None
    human_decision_id: str | None = None
    human_decision_consumed: bool = False
    owner_command_hash: str | None = None
    owner_readback_hash: str | None = None
    owner_readback_verified: bool = False
    field_diff_verified: bool = False
    suggested_payload_hash: str | None = None
    final_payload_hash: str | None = None
    confirmed_fields_json: str = "[]"
    confirmed_values_json: str = "{}"
    source_original_values_json: str = "{}"
    applicability_boundary_json: str = "{}"
    truth_gate_reasons_json: str = "[]"
    authenticated_actor: str | None = None
    confirmed_at: datetime | None = None
    invalidates_event_id: str | None = None
    content_hash: str = ""
    created_at: datetime | None = None
    # 历史搬过来的老表整数号（新记的为空）。
    id: int | None = None
    # 存在哪条评论、挂在哪条往来记录上（不进隐藏标记）。
    comment: str = field(default="", compare=False)
    communication: str = field(default="", compare=False)
    comment_creation: str = field(default="", compare=False)

    @property
    def source_refs(self) -> tuple[str, ...]:
        try:
            refs = json.loads(self.source_refs_json or "[]")
        except ValueError:
            return ()
        return tuple(str(item) for item in refs) if isinstance(refs, list) else ()


_EVENT_FIELDS = tuple(item.name for item in fields(ReviewExperienceEvent)
                      if item.name not in {"comment", "communication", "comment_creation"})
_TIME_FIELDS = ("confirmed_at", "created_at")


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _source_ingress(symbol: str) -> Any:
    """消息平台依赖读单平台层，不能反过来直接引用：经它登记的组合能力取（和 ``original_source_read`` 同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", symbol)


def _ledger():
    return _operations("ErpClient").from_settings()


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


def _token(kind: str, value: Any) -> str:
    return kind + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:20]


def _review_identity(review_kind: Any, review_id: Any) -> str:
    return f"{review_kind}\x00{review_id}"


def _index(event: Mapping[str, Any]) -> str:
    tokens = [_token("k", event["event_key"]), _token("i", event["event_id"]),
              _token("a", event.get("agent_name")), _token("t", event.get("record_type")),
              _token("s", event.get("source_kind")), _token("v", event.get("truth_status"))]
    if event.get("review_id") is not None:
        tokens.append(_token("w", _review_identity(event.get("review_kind"), event.get("review_id"))))
    if event.get("invalidates_event_id"):
        tokens.append(_token("x", event["invalidates_event_id"]))
    if event.get("human_decision_id"):
        tokens.append(_token("h", event["human_decision_id"]))
    return "|" + "|".join(tokens) + "|"


def _stored(event: Mapping[str, Any]) -> dict[str, Any]:
    stored = {name: event.get(name) for name in _EVENT_FIELDS}
    for name in _TIME_FIELDS:
        value = stored.get(name)
        stored[name] = value.replace(tzinfo=None).isoformat() if isinstance(value, datetime) else value
    return stored


def _when(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _shown(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= _SUMMARY_VALUE_CHARS else text[:_SUMMARY_VALUE_CHARS] + "…"


def _summary(event: Mapping[str, Any]) -> list[str]:
    """给人看的几句：第一行开头是固定字样。"""
    try:
        values = json.loads(event.get("confirmed_values_json") or "{}")
        originals = json.loads(event.get("source_original_values_json") or "{}")
    except ValueError:
        values, originals = {}, {}
    record = " ".join(str(part) for part in (event.get("agent_name"), event.get("record_type")) if part)
    if event.get("invalidates_event_id"):
        head = f"{PREFIX}撤回之前那条经验（{event['invalidates_event_id']}），模型不再参考"
    elif event.get("truth_status") == "confirmed":
        action = "改了" if event.get("resolution_kind") == "field_corrected" else "确认了"
        head = f"{PREFIX}人工{action} {len(values)} 处，模型以后照这个读"
    else:
        head = f"{PREFIX}只留记录（{event.get('resolution_kind')}），不当真值"
    lines = [head, f"读单：{record}；待审：{event.get('review_kind')} {event.get('review_id') or ''}".rstrip()]
    for path in list(values)[:_SUMMARY_FIELDS]:
        before = f"（原来 {_shown(originals[path])}）" if path in originals else ""
        lines.append(f"{path}：{_shown(values[path])}{before}")
    if len(values) > _SUMMARY_FIELDS:
        lines.append(f"另有 {len(values) - _SUMMARY_FIELDS} 处没列出")
    if event.get("authenticated_actor"):
        lines.append(f"确认人：{event['authenticated_actor']}")
    return lines


def comment_content(event: Mapping[str, Any]) -> str:
    """评论正文：人看的几句，外加整份事件（隐藏标记）和查找标记。"""
    payload = escape(json.dumps(_stored(event), ensure_ascii=False, sort_keys=True, default=str), quote=True)
    lines = "<br>".join(escape(line) for line in _summary(event))
    return f'<p {_INDEX_ATTR}="{_index(event)}" {_MARK_ATTR}="{payload}">{lines}</p>'


def _parse(row: Mapping[str, Any]) -> ReviewExperienceEvent | None:
    match = _MARK.search(str(row.get("content") or ""))
    if not match:
        return None
    try:
        data = decode_comment_payload(match.group(1))
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("event_id") or not data.get("event_key"):
        return None
    values = {name: data.get(name) for name in _EVENT_FIELDS if name in data}
    for name in _TIME_FIELDS:
        values[name] = _when(values.get(name))
    return ReviewExperienceEvent(**values, comment=str(row.get("name") or ""),
                                 communication=str(row.get("reference_name") or ""),
                                 comment_creation=str(row.get("creation") or ""))


def _site_wall(instant: datetime) -> str:
    """世界时（不带时区）→ ERPNext 站点时间（评论建立时刻按站点时间存）。"""
    aware = instant.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(settings.business_timezone))
    return aware.replace(tzinfo=None).isoformat(sep=" ")


async def _comments(*, tokens: Iterable[str] = (), communications: Iterable[str] | None = None,
                    created_since: datetime | None = None) -> list[dict[str, Any]]:
    filters: list = [["reference_doctype", "=", "Communication"], ["comment_type", "=", "Comment"],
                     ["content", "like", f"%{PREFIX}%"]]
    filters.extend(["content", "like", f"%|{token}|%"] for token in tokens)
    if communications is not None:
        names = sorted({str(name) for name in communications if name})
        if not names:
            return []
        filters.append(["reference_name", "in", names])
    if created_since is not None:
        filters.append(["creation", ">=", _site_wall(created_since - _CREATION_MARGIN)])
    try:
        erp = _ledger()
        try:
            return await erp.list("Comment", fields=_COMMENT_FIELDS, filters=filters,
                                  order_by="creation asc, name asc", live=True)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise ReviewExperienceStoreUnavailable(f"ERPNext 人工纠正经验读不到：{exc}") from exc


def _events(rows: Iterable[Mapping[str, Any]]) -> list[ReviewExperienceEvent]:
    """同一条经验挂在几条来源上就有几份：按事件号只留最早那份。按事件时刻（同刻按老表号、评论先后）从早到晚排。"""
    found: dict[str, ReviewExperienceEvent] = {}
    for row in rows:
        event = _parse(row)
        if event is not None and event.event_id not in found:
            found[event.event_id] = event
    return sorted(found.values(), key=order_key)


def order_key(event: ReviewExperienceEvent) -> tuple:
    """老表按 ``created_at, id`` 排；新记的没有整数号，排在同一时刻的老记录后面，再按评论先后。"""
    return (event.created_at or datetime.min, event.id if event.id is not None else float("inf"),
            event.comment_creation, event.comment)


async def find_by_key(event_key: str) -> ReviewExperienceEvent | None:
    found = [event for event in _events(await _comments(tokens=[_token("k", event_key)]))
             if event.event_key == event_key]
    return found[0] if found else None


async def find_by_event_id(event_id: str) -> ReviewExperienceEvent | None:
    found = [event for event in _events(await _comments(tokens=[_token("i", event_id)]))
             if event.event_id == event_id]
    return found[0] if found else None


async def find_invalidations(target_event_ids: Iterable[str]) -> dict[str, ReviewExperienceEvent]:
    """被撤回的事件号 → 最早那条撤回。"""
    found: dict[str, ReviewExperienceEvent] = {}
    for target in sorted({str(value) for value in target_event_ids if value}):
        for event in _events(await _comments(tokens=[_token("x", target)])):
            if event.invalidates_event_id == target:
                found.setdefault(target, event)
    return found


async def list_for_review(review_kind: str, review_id: Any, *,
                          truth_status: str | None = None) -> list[ReviewExperienceEvent]:
    """一张待审单的经验（从早到晚）。"""
    tokens = [_token("w", _review_identity(review_kind, review_id))]
    if truth_status is not None:
        tokens.append(_token("v", truth_status))
    return [event for event in _events(await _comments(tokens=tokens))
            if event.review_kind == review_kind and event.review_id == str(review_id)
            and (truth_status is None or event.truth_status == truth_status)]


async def list_matching(*, agent_name: str, source_kind: str, record_type: str | None = None,
                        truth_status: str | None = None) -> list[ReviewExperienceEvent]:
    """同助手、同来源种类（给了就再按单据种类、真值状态）的全部经验，不按来源缩小（从早到晚）。"""
    tokens = [_token("a", agent_name), _token("s", source_kind)]
    if record_type is not None:
        tokens.append(_token("t", record_type))
    if truth_status is not None:
        tokens.append(_token("v", truth_status))
    return [event for event in _events(await _comments(tokens=tokens))
            if event.agent_name == agent_name and event.source_kind == source_kind
            and (record_type is None or event.record_type == record_type)
            and (truth_status is None or event.truth_status == truth_status)]


async def list_all() -> list[ReviewExperienceEvent]:
    return _events(await _comments())


async def _source_communications(source_refs: Iterable[str]) -> dict[str, str]:
    """来源（``wechat:<消息号>``、``mail:<邮件号>``）→ 它那条往来记录号；找不到的不在结果里。"""
    numbers: dict[str, dict[int, str]] = {kind: {} for kind in _SOURCE_KINDS}
    for ref in source_refs:
        kind, _, tail = str(ref).partition(":")
        if kind in numbers and tail.isdigit():
            numbers[kind][int(tail)] = str(ref)
    found: dict[str, str] = {}
    try:
        if numbers["wechat"]:
            messages = await _source_ingress("message_store").get_messages(sorted(numbers["wechat"]))
            found.update((numbers["wechat"][number], message.name) for number, message in messages.items()
                         if number in numbers["wechat"] and message.name)
        if numbers["mail"]:
            erp = _ledger()
            try:
                rows = await _source_ingress("read_mail_communications")(erp, sorted(numbers["mail"]))
            finally:
                await erp.close()
            found.update((numbers["mail"][number], str(row.get("name") or "")) for number, row in rows.items()
                         if number in numbers["mail"] and row.get("name"))
    except (*_ledger_errors(), _source_ingress("MessageStoreUnavailable")) as exc:
        raise ReviewExperienceStoreUnavailable(f"ERPNext 经验来源的往来记录找不到：{exc}") from exc
    return found


async def append(event: Mapping[str, Any]) -> None:
    """记一条经验：来源有几条往来记录就各挂一份（一次办完，要么全记上、要么全没记）。
    一条来源往来记录都找不到就不记，报不可用。"""
    stored = _stored(event)
    refs = json.loads(stored.get("source_refs_json") or "[]")
    communications = await _source_communications(refs)
    names = list(dict.fromkeys(communications[ref] for ref in refs if ref in communications))
    if not names:
        raise ReviewExperienceStoreUnavailable(f"人工纠正经验没有可挂的来源往来记录：{stored['event_key']}")
    content = comment_content(stored)
    try:
        erp = _ledger()
        try:
            await erp.apply([{"op": "comment", "doctype": "Communication", "name": name, "note": content}
                             for name in names])
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise ReviewExperienceStoreUnavailable(f"ERPNext 人工纠正经验记不进去：{exc}") from exc
