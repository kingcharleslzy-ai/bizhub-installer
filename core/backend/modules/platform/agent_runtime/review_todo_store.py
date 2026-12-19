"""待审记在 ERPNext 自带的待办（ToDo）上：一张待审一条待办（消息块读单线第二轮第三波）。

和老表一栏对一栏，调用方只换取法、不换用法：
- 微信待审（老表 ``wechat_parse_reviews``）→ ``WechatReview``，邮件待审（老表 ``mail_review_decisions``）→ ``MailReview``，
  属性名和老模型一样；
- 编号 ``bizhub_todo_key``：微信 ``wechat-review:pending:<审核号>``、邮件 ``mail-review:pending:<审核号>``（和整库搬迁建开着的
  待审同一种写法；``pending`` 是类型不是状态，结了编号也不变）；审核号照老号往下接，各处记的审核号（决定、经验、值班台事件
  ``wechat-review:<号>``）不变；
- 来源键 ``bizhub_source_key``：``opening:wechat_parse_reviews:<号>``、``opening:mail_review_decisions:<号>``（和搬迁同一种写法），
  待办上这一栏是唯一栏，审核号撞了插入报重复，重取下一个号；
- 状态：开着（微信 pending、review_failed；邮件 needs_review）＝Open；被新一轮换掉（superseded）＝Cancelled；其余＝Closed。
  精确状态和全部栏照值班台待办的隐藏标记写法藏在待办说明里（``data-bizhub-review="<转义的 JSON>"``），
  另带查找用的 ``data-bizhub-review-index``（几个短摘要，``|`` 隔开），按它缩小范围再在程序里逐栏核对；
  说明正文给人看一句（哪个群/哪封邮件、建议是什么）；
- 待办挂到来源往来记录（``reference_type=Communication``），共用入口分派给值班台（领活时照旧建它自己的 ``duty:`` 待办）；
- 时刻：老表是世界时、不带时区，这里对外照旧；待办自带的建立时刻是站点时间，只作兜底。

建单走 ERPNext 自带建单接口（``ErpClient.insert``）：统一写入口现成的 ``sync_todos`` 对同编号已有的待办会认成同一条去改、
重开，装不下“审核号唯一、撞了换号”；改单一律“读出整张单 → 核 → 改 → 原生保存整单”（``frappe.client.save`` 核修改时间），
中间有人改过当冲突（``ReviewStoreConflict``），由调用方走原来的冲突分支。

ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用），群消息、邮件经来源接入登记的
组合能力取（来源接入依赖本模块），做法和读单决定、人工纠正经验同一处。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, fields as dataclass_fields
from datetime import datetime
from html import escape, unescape
from typing import Any, Callable, ClassVar, Iterable, Mapping
from time import time
from uuid import uuid4

from backend.timeutils import utc_now
from backend.kernel.runtime.public import decode_comment_payload

from .source_cluster_store import site_text, utc_value

DOCTYPE = "ToDo"
WECHAT = "wechat"
MAIL = "mail"
_MARK_ATTR = "data-bizhub-review"
_INDEX_ATTR = "data-bizhub-review-index"
_MARK = re.compile(_MARK_ATTR + r'="([^"]*)"')
_INDEX = re.compile(_INDEX_ATTR + r'="([^"]*)"')
_TODO_FIELDS = ["name", "bizhub_todo_key", "bizhub_source_key", "status", "description", "reference_type",
                "reference_name", "creation", "modified"]
CANCELLED_STATES = frozenset({"superseded"})
_INSERT_ATTEMPTS = 5
_SAVE_ATTEMPTS = 3
_OR_TOKEN_LIMIT = 200


@dataclass(frozen=True)
class _Kind:
    name: str
    key_prefix: str
    source_prefix: str
    label: str
    open_states: frozenset[str]


KINDS = {
    WECHAT: _Kind(WECHAT, "wechat-review:pending:", "opening:wechat_parse_reviews:",
                  "微信待审", frozenset({"pending", "review_failed"})),
    MAIL: _Kind(MAIL, "mail-review:pending:", "opening:mail_review_decisions:",
                "邮件待审", frozenset({"needs_review"})),
}


class ReviewStoreUnavailable(RuntimeError):
    """ERPNext 待审读写不通：这一轮不写，下次再来（不许退回老库）。"""


class ReviewStoreConflict(ReviewStoreUnavailable):
    """改待审时撞上别人刚改过（修改时间对不上）：交调用方按原来的冲突处理。"""


@dataclass(eq=False)
class WechatReview:
    """一张微信待审。属性名和老模型 ``WechatParseReview`` 一样；和老模型对象一样按对象本身比较、可放进集合。"""

    kind: ClassVar[str] = WECHAT
    id: int = 0
    wechat_message_id: int | None = None
    suggested_type: str | None = None
    suggested_data_json: str | None = None
    reviewer: str | None = None
    review_status: str = "pending"
    final_type: str | None = None
    final_data_json: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime | None = None
    # 存在哪条待办上、挂在哪条往来记录上（不进隐藏标记）。
    name: str = field(default="", compare=False)
    modified: str = field(default="", compare=False)
    communication: str = field(default="", compare=False)
    subject: str = field(default="", compare=False)
    # 待办说明里有没有整份隐藏标记（整库搬迁建的开着的待审只有一句说明，等补搬补齐）。
    marked: bool = field(default=True, compare=False)

    # 每份正式答复的执行凭据随原待审保存，复用 ToDo 的修改时间并发校验。
    continuations: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def status(self) -> str:
        return self.review_status

    @property
    def record_type(self) -> str | None:
        return self.suggested_type

    @property
    def source_id(self) -> int | None:
        return self.wechat_message_id

    @property
    def payload_json(self) -> str | None:
        return self.suggested_data_json


@dataclass(eq=False)
class MailReview:
    """一张邮件待审。属性名和老模型 ``MailReviewDecision`` 一样。"""

    kind: ClassVar[str] = MAIL
    id: int = 0
    mail_message_id: int | None = None
    mail_attachment_id: int | None = None
    decision_status: str = "needs_review"
    decision_type: str | None = None
    reviewer: str | None = None
    source: str = "manual"
    final_data_json: str | None = None
    notes: str | None = None
    created_at: datetime | None = None
    reviewed_at: datetime | None = None
    name: str = field(default="", compare=False)
    modified: str = field(default="", compare=False)
    communication: str = field(default="", compare=False)
    subject: str = field(default="", compare=False)
    # 待办说明里有没有整份隐藏标记（整库搬迁建的开着的待审只有一句说明，等补搬补齐）。
    marked: bool = field(default=True, compare=False)

    @property
    def status(self) -> str:
        return self.decision_status

    @property
    def record_type(self) -> str | None:
        return self.decision_type

    @property
    def source_id(self) -> int | None:
        return self.mail_message_id

    @property
    def payload_json(self) -> str | None:
        return self.final_data_json


Review = WechatReview | MailReview
_CLASSES: dict[str, type] = {WECHAT: WechatReview, MAIL: MailReview}
_LOCAL = frozenset({"name", "modified", "communication", "subject", "marked"})
_TIME_FIELDS = frozenset({"reviewed_at", "created_at"})
_INT_FIELDS = frozenset({"id", "wechat_message_id", "mail_message_id", "mail_attachment_id"})


def _stored_fields(kind: str) -> tuple[str, ...]:
    return tuple(item.name for item in dataclass_fields(_CLASSES[kind]) if item.name not in _LOCAL)


def _status_field(kind: str) -> str:
    return "review_status" if kind == WECHAT else "decision_status"


def _type_field(kind: str) -> str:
    return "suggested_type" if kind == WECHAT else "decision_type"


# ---------------------------------------------------------------- 编号、状态


def todo_key(kind: str, review_id: int) -> str:
    return f"{KINDS[kind].key_prefix}{int(review_id)}"


def source_key(kind: str, review_id: int) -> str:
    return f"{KINDS[kind].source_prefix}{int(review_id)}"


def review_number(kind: str, key: Any) -> int | None:
    text = str(key or "")
    for prefix in (KINDS[kind].key_prefix, KINDS[kind].source_prefix):
        if text.startswith(prefix):
            tail = text[len(prefix):]
            return int(tail) if tail.isdigit() else None
    return None


def is_open(review: Review) -> bool:
    return review.status in KINDS[review.kind].open_states


def native_status(kind: str, state: str | None) -> str:
    text = str(state or "")
    if text in KINDS[kind].open_states:
        return "Open"
    return "Cancelled" if text in CANCELLED_STATES else "Closed"


# ---------------------------------------------------------------- 待办说明 ↔ 老表那一栏一栏


def _token(kind: str, value: Any) -> str:
    return kind + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:16]


def _index(review: Review) -> str:
    kind = review.kind
    tokens = [_token("i", review.id), _token("s", review.status)]
    for letter, value in (("m", review.source_id), ("t", review.record_type)):
        if value is not None:
            tokens.append(_token(letter, value))
    if review.reviewer is not None:
        tokens.append(_token("v", review.reviewer))
    if kind == WECHAT and review.final_type is not None:
        tokens.append(_token("f", review.final_type))
    if kind == MAIL:
        tokens.append(_token("o", review.source))
        if review.mail_attachment_id is not None:
            tokens.append(_token("a", review.mail_attachment_id))
    return "|" + "|".join(tokens) + "|"


def _stored(review: Review) -> dict[str, Any]:
    stored: dict[str, Any] = {}
    for name in _stored_fields(review.kind):
        value = getattr(review, name)
        stored[name] = value.replace(tzinfo=None).isoformat() if isinstance(value, datetime) else value
    stored["subject"] = review.subject or None
    return stored


def _human(review: Review) -> str:
    """说明正文给人看的一句：哪个群/哪封邮件、什么时候、建议是什么、结了没有。"""
    label = KINDS[review.kind].label
    origin = review.subject or (f"消息 {review.source_id}" if review.kind == WECHAT else f"邮件 {review.source_id}")
    when = site_text(review.created_at)
    line = f"{label} {review.id} · {origin}" + (f"（{when[:16]}）" if when else "")
    line += f"：建议 {review.record_type or '待核'}"
    if review.kind == MAIL and review.notes:
        note = str(review.notes).splitlines()[0]
        line += f"（{note[:120]}{'…' if len(note) > 120 else ''}）"
    if not is_open(review):
        final = getattr(review, "final_type", None)
        line += f"；已结：{review.status}" + (f"，最终 {final}" if final else "")
    return line


def description(review: Review) -> str:
    payload = escape(json.dumps(_stored(review), ensure_ascii=False, sort_keys=True, default=str), quote=True)
    return f'<p {_INDEX_ATTR}="{_index(review)}" {_MARK_ATTR}="{payload}">{escape(_human(review))}</p>'


def _value(name: str, value: Any) -> Any:
    if name in _TIME_FIELDS:
        if isinstance(value, datetime):
            return value.replace(tzinfo=None)
        text = str(value or "").strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    if name in _INT_FIELDS and value not in (None, ""):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    return value


_MIGRATED_TYPE = re.compile(r"待审\s*\d+\s*·\s*([^。<]+)。")


def _record(kind: str, row: Mapping[str, Any]) -> Review | None:
    number = review_number(kind, row.get("bizhub_todo_key")) or review_number(kind, row.get("bizhub_source_key"))
    if number is None:
        return None
    text = str(row.get("description") or "")
    data: dict[str, Any] = {}
    if match := _MARK.search(text):
        try:
            parsed = decode_comment_payload(match.group(1))
        except ValueError:
            parsed = None
        data = parsed if isinstance(parsed, dict) else {}
    cls = _CLASSES[kind]
    values = {name: _value(name, data[name]) for name in _stored_fields(kind) if name in data}
    values["id"] = number
    if not data:
        # 整库搬迁建的开着的待审（只有一句说明、没有隐藏标记）：先按待办状态认；补搬入口会把整份栏补齐。
        values[_status_field(kind)] = (sorted(KINDS[kind].open_states)[0] if row.get("status") == "Open"
                                       else "superseded" if row.get("status") == "Cancelled" else "closed")
        if found := _MIGRATED_TYPE.search(unescape(text)):
            values[_type_field(kind)] = None if found.group(1).strip() == "待核" else found.group(1).strip()
    if values.get("created_at") is None:
        values["created_at"] = utc_value(row.get("creation"))
    communication = str(row.get("reference_name") or "") if row.get("reference_type") == "Communication" else ""
    return cls(**values, name=str(row.get("name") or ""), modified=str(row.get("modified") or ""),
               communication=communication, subject=str(data.get("subject") or ""), marked=bool(data))


# ---------------------------------------------------------------- ERPNext 读写


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _source_ingress(symbol: str) -> Any:
    """来源接入依赖读单平台层，不能反过来直接引用：经它登记的组合能力取（和消息口同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", symbol)


def _ledger():
    return _operations("ErpClient").from_settings()


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


class _PreviewLedger:
    """“只预览”时交出去的账本：读照常读，新建、保存、删除只算不存（待审和待办是外部账本，预演回滚不了）。"""

    def __init__(self, erp: Any):
        self._erp = erp

    def __getattr__(self, name: str) -> Any:
        return getattr(self._erp, name)

    async def insert(self, doctype: str, doc: Mapping[str, Any]) -> dict[str, Any]:
        return dict(doc)

    async def save(self, doc: Mapping[str, Any]) -> None:
        return None

    async def delete(self, doctype: str, name: str) -> None:
        return None


def _is_preview_only() -> bool:
    from backend.kernel.runtime.public import is_preview_only

    return is_preview_only()


async def _with_ledger(label: str, work: Callable[[Any], Any]) -> Any:
    try:
        erp = _ledger()
        if _is_preview_only():
            erp = _PreviewLedger(erp)
        try:
            return await work(erp)
        finally:
            await erp.close()
    except ReviewStoreUnavailable:
        raise
    except _ledger_errors() as exc:
        raise ReviewStoreUnavailable(f"ERPNext 待审{label}：{exc}") from exc


async def _rows(erp: Any, filters: list, *, or_filters: list | None = None, order_by: str = "creation asc, name asc",
                limit: int | None = None, fields: list[str] | None = None) -> list[dict[str, Any]]:
    return await erp.list_pages(DOCTYPE, fields=fields or _TODO_FIELDS, or_filters=or_filters,
                                filters=filters, order_by=order_by, limit=limit)


async def _todo_doc(erp: Any, kind: str, review_id: int) -> dict[str, Any] | None:
    rows = await _rows(erp, [["bizhub_todo_key", "=", todo_key(kind, review_id)]], fields=["name"])
    if not rows:
        return None
    try:
        return await erp.get(DOCTYPE, str(rows[0]["name"]), live=True)
    except _operations("LedgerError") as exc:
        if getattr(exc, "status_code", None) == 404:
            return None
        raise


def _like_text(text: str) -> str:
    """按说明里隐藏标记的写法转过（先按 JSON 字符串、再按网页属性转义）；网页清洗会改写的几个字符换成通配。"""
    escaped = escape(json.dumps(str(text), ensure_ascii=False)[1:-1], quote=True)
    for entity in ("&lt;", "&gt;", "&#x27;"):
        escaped = escaped.replace(entity, "%")
    return escaped


def _members(values: Iterable[Any] | None) -> list[Any] | None:
    if values is None:
        return None
    return list(dict.fromkeys(value for value in values))


def _filters(kind: str, *, ids: Iterable[int] | None = None, source_ids: Iterable[int] | None = None,
             statuses: Iterable[str] | None = None,
             types: Iterable[str | None] | None = None, final_types: Iterable[str | None] | None = None,
             reviewers: Iterable[str | None] | None = None,
             sources: Iterable[str] | None = None, attachment_ids: Iterable[int | None] | None = None,
             open_only: bool | None = None, json_contains: str | Iterable[str] | None = None,
             notes_contains: str | Iterable[str] | None = None,
             **_python_only: Any) -> tuple[list, list | None] | None:
    """能交给 ERPNext 的条件（缩小范围用，程序里再逐栏核）；某一项给了空集合（一定查不到）返回 None。
    交不了的（排除状态、任一类型、号的范围、时刻……）只在程序里核（``_matches``）。"""
    spec = KINDS[kind]
    filters: list = [["bizhub_todo_key", "like", spec.key_prefix + "%"]]
    or_filters: list | None = None
    if ids is not None:
        keys = sorted({todo_key(kind, int(value)) for value in ids if value is not None})
        if not keys:
            return None
        filters.append(["bizhub_todo_key", "in", keys])
    if source_ids is not None:
        numbers = sorted({int(value) for value in source_ids if value is not None})
        if not numbers:
            return None
        if len(numbers) == 1:
            filters.append(["description", "like", f"%|{_token('m', numbers[0])}|%"])
        elif len(numbers) <= _OR_TOKEN_LIMIT:
            or_filters = [["description", "like", f"%|{_token('m', number)}|%"] for number in numbers]
    if statuses is not None:
        wanted = sorted({str(value) for value in statuses if value is not None})
        if not wanted:
            return None
        filters.append(["status", "in", sorted({native_status(kind, value) for value in wanted})])
        if len(wanted) == 1:
            filters.append(["description", "like", f"%|{_token('s', wanted[0])}|%"])
    if open_only is not None:
        filters.append(["status", "=" if open_only else "!=", "Open"])
    for letter, values in (("t", types), ("f", final_types), ("v", reviewers), ("o", sources), ("a", attachment_ids)):
        wanted = _members(values)
        if wanted is None:
            continue
        if not wanted and not _python_only.get("include_untyped"):
            return None
        if len(wanted) == 1 and wanted[0] is not None and not (letter == "t" and _python_only.get("include_untyped")):
            filters.append(["description", "like", f"%|{_token(letter, wanted[0])}|%"])
    for tokens in (json_contains, notes_contains):
        for token in ([tokens] if isinstance(tokens, str) else (tokens or ())):
            if token:
                filters.append(["description", "like", f"%{_like_text(token)}%"])
    return filters, or_filters


def _contains(value: Any, tokens: str | Iterable[str] | None) -> bool:
    text = str(value or "")
    return all(token in text for token in ([tokens] if isinstance(tokens, str) else (tokens or ())) if token)


def _matches(review: Review, *, ids=None, source_ids=None, statuses=None, exclude_statuses=None, types=None,
             final_types=None, any_types=None, reviewers=None, sources=None, attachment_ids=None, open_only=None,
             json_contains=None, notes_contains=None, created_since=None, created_before=None, id_below=None,
             id_above=None, id_at_most=None, exclude_ids=None, include_untyped=False,
             reviewed=None, predicate=None) -> bool:
    kind = review.kind
    status = review.status
    record_type = review.record_type
    final_type = getattr(review, "final_type", None)
    checks = (
        ids is None or review.id in {int(value) for value in ids if value is not None},
        source_ids is None or review.source_id in {int(value) for value in source_ids if value is not None},
        statuses is None or status in set(statuses),
        not exclude_statuses or status not in set(exclude_statuses),
        types is None or record_type in set(types) or (include_untyped and record_type is None),
        final_types is None or final_type in set(final_types),
        any_types is None or record_type in set(any_types) or final_type in set(any_types),
        reviewers is None or review.reviewer in set(reviewers),
        sources is None or (kind == MAIL and review.source in set(sources)),
        attachment_ids is None or (kind == MAIL and review.mail_attachment_id in set(attachment_ids)),
        open_only is None or is_open(review) == open_only,
        not json_contains or _contains(review.payload_json, json_contains),
        not notes_contains or (kind == MAIL and _contains(review.notes, notes_contains)),
        created_since is None or (review.created_at is not None and review.created_at >= created_since),
        created_before is None or (review.created_at is not None and review.created_at < created_before),
        id_below is None or review.id < int(id_below),
        id_above is None or review.id > int(id_above),
        id_at_most is None or review.id <= int(id_at_most),
        not exclude_ids or review.id not in {int(value) for value in exclude_ids},
        reviewed is None or (review.reviewed_at is not None) == reviewed,
        predicate is None or bool(predicate(review)),
    )
    return all(checks)


def _sort_key(order: str) -> Callable[[Review], tuple]:
    if order == "created":
        return lambda review: (review.created_at or datetime.min, review.id)
    if order == "reviewed":
        return lambda review: (review.reviewed_at or datetime.min, review.id)
    return lambda review: (review.id,)


async def list_reviews(kind: str, *, newest_first: bool = False, order: str = "id", limit: int | None = None,
                       offset: int = 0, **conditions: Any) -> list[Review]:
    """按条件查待审（老写法里的 where 都能表达），默认按审核号先后（``newest_first`` 新的在前），
    ``order="created"`` 按建立时刻、``order="reviewed"`` 按审核时刻。

    条件：``ids``（审核号）、``source_ids``（消息号或邮件号）、``statuses``／``exclude_statuses``（老表状态）、
    ``types``（建议类型，邮件是决定类型；``include_untyped`` 连类型空着的）、``final_types``、``any_types``（建议或最终类型是其中之一）、
    ``reviewers``、``sources``（邮件来源 agent/manual/communication）、``attachment_ids``、``open_only``（只要开着的／只要结了的）、
    ``json_contains``（建议内容里包含这段文字，邮件是结果内容；给几段都要包含）、``notes_contains``（邮件备注）、
    ``created_since``（含）、``created_before``（不含）、``id_below``／``id_above``／``id_at_most``、``exclude_ids``、
    ``reviewed``（审核时刻有没有）、``predicate``（程序里再筛一道）。
    什么条件都不给就是这一种的全部待审（慎用）。"""
    built = _filters(kind, **conditions)
    if built is None:
        return []
    filters, or_filters = built
    exact_ids = conditions.get("ids")
    exact_limit = max(1, len({int(v) for v in exact_ids if v is not None}) * 2) if exact_ids is not None else None
    rows = await _with_ledger("读不到", lambda erp: _rows(erp, filters, or_filters=or_filters, limit=exact_limit))
    found = [review for row in rows if (review := _record(kind, row)) is not None and _matches(review, **conditions)]
    # 同一审核号只认一条（防同号副本）。
    unique: dict[int, Review] = {}
    for review in found:
        unique.setdefault(review.id, review)
    ordered = sorted(unique.values(), key=_sort_key(order), reverse=newest_first)
    start = max(0, int(offset or 0))
    return ordered[start:start + int(limit)] if limit else ordered[start:]


async def count_reviews(kind: str, **conditions: Any) -> int:
    if not conditions or (set(conditions) == {"statuses"} and isinstance(conditions["statuses"], (tuple, list))
                          and len(conditions["statuses"]) == 1):
        built = _filters(kind, **conditions)
        if not built:
            return 0
        return int(await _with_ledger("计数失败", lambda erp: erp.read_method(
            "frappe.client.get_count", doctype=DOCTYPE, filters=built[0])))
    return len(await list_reviews(kind, **conditions))


async def latest_review(kind: str, **conditions: Any) -> Review | None:
    """符合条件的审核号最大的那张（老写法 ``order_by(id.desc()).limit(1)``）。"""
    # 审核号是键尾的十进制数，不能按文本或迁入时刻倒排。先比轻量键，再只取最大号的详情。
    if set(conditions) <= {"source_ids"} and (built := _filters(kind, **conditions)):
        filters, or_filters = built
        keys = await _with_ledger("读不到", lambda erp: _rows(
            erp, filters, or_filters=or_filters, fields=["bizhub_todo_key"]))
        latest = max((review_number(kind, row.get("bizhub_todo_key")) or 0 for row in keys), default=0)
        if not latest:
            return None
        rows = await _with_ledger("读不到", lambda erp: _rows(
            erp, [["bizhub_todo_key", "=", todo_key(kind, latest)]], limit=1))
        if rows and (candidate := _record(kind, rows[0])) and _matches(candidate, **conditions):
            return candidate
    found = await list_reviews(kind, newest_first=True, limit=1, **conditions)
    return found[0] if found else None


async def get_review(kind: str, review_id: Any) -> Review | None:
    try:
        number = int(review_id)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    doc = await _with_ledger("读不到", lambda erp: _todo_doc(erp, kind, number))
    return _record(kind, doc) if doc else None


async def get_wechat_review(review_id: Any) -> WechatReview | None:
    return await get_review(WECHAT, review_id)  # type: ignore[return-value]


async def get_mail_review(review_id: Any) -> MailReview | None:
    return await get_review(MAIL, review_id)  # type: ignore[return-value]


async def list_wechat_reviews(**conditions: Any) -> list[WechatReview]:
    return await list_reviews(WECHAT, **conditions)  # type: ignore[return-value]


# ---------------------------------------------------------------- 写


async def _source_communication(review: Review) -> tuple[str, str]:
    """来源那条往来记录号和给人看的来源（群名或邮件标题）；找不到留空，不挡写待审。"""
    source_id = review.source_id
    if source_id is None:
        return "", ""
    try:
        if review.kind == WECHAT:
            message = await _source_ingress("message_store").get_message(int(source_id))
            return (message.name, message.group_name) if message is not None else ("", "")
        mail = await _source_ingress("mail_store").get_mail(int(source_id), with_body=False)
        return (mail.name, str(mail.subject or "")) if mail is not None else ("", "")
    except (_source_ingress("MessageStoreUnavailable"), _source_ingress("MailStoreUnavailable")) as exc:
        raise ReviewStoreUnavailable(f"ERPNext 待审来源的往来记录找不到：{exc}") from exc


async def _archived_ceiling(erp: Any, kind: str) -> int:
    """整库搬迁把已结的老待审存成私有附件（来源键 ``opening:<老表>:<号>``），号不能和它们撞。"""
    if kind not in _ARCHIVED_CEILING:
        rows = await erp.list("File", fields=["bizhub_source_key"],
                              filters=[["bizhub_source_key", "like", KINDS[kind].source_prefix + "%"]], live=True)
        _ARCHIVED_CEILING[kind] = max((number for row in rows
                                       if (number := review_number(kind, row.get("bizhub_source_key"))) is not None),
                                      default=0)
    return _ARCHIVED_CEILING[kind]


_ARCHIVED_CEILING: dict[str, int] = {}


async def next_review_number(kind: str) -> int:
    """下一个审核号：最新建的那几条待审和搬迁存档里的最大号＋1（撞号由来源键唯一约束挡住再取）。"""

    async def work(erp):
        rows = await _rows(erp, [["bizhub_todo_key", "like", KINDS[kind].key_prefix + "%"]],
                           order_by="creation desc, name desc", limit=50, fields=["bizhub_todo_key"])
        numbers = [number for row in rows if (number := review_number(kind, row.get("bizhub_todo_key"))) is not None]
        return max([*numbers, await _archived_ceiling(erp, kind)], default=0) + 1

    return await _with_ledger("号取不到", work)


def _new_doc(review: Review) -> dict[str, Any]:
    status = native_status(review.kind, review.status)
    doc = {
        "bizhub_todo_key": todo_key(review.kind, review.id), "bizhub_source_key": source_key(review.kind, review.id),
        "status": status, "priority": "Medium", "description": description(review),
    }
    if review.communication:
        doc.update(reference_type="Communication", reference_name=review.communication)
    if status == "Open":
        doc["bizhub_attention_since"] = site_text(review.created_at)
    return doc


def _duplicate(exc: BaseException) -> bool:
    text = str(exc)
    return "Duplicate entry" in text or "DuplicateEntryError" in text or "UniqueValidationError" in text


async def insert_review(review: Review) -> Review:
    """写一张新待审：审核号没给（0）就取下一个号，撞了重取；给了号（补搬）撞了报重复。返回读回的那张。"""
    if review.created_at is None:
        review.created_at = utc_now()
    if not review.communication or not review.subject:
        communication, subject = await _source_communication(review)
        review.communication = review.communication or communication
        review.subject = review.subject or subject
    fixed = bool(review.id)
    last_error: BaseException | None = None
    for _attempt in range(1 if fixed else _INSERT_ATTEMPTS):
        if not fixed:
            review.id = await next_review_number(review.kind)

        async def work(erp):
            doc = await erp.insert(DOCTYPE, _new_doc(review))
            # 只预览时没真写，读不回：按要写的那张算出来交回。
            return await _todo_doc(erp, review.kind, review.id) or (doc if isinstance(erp, _PreviewLedger) else None)

        try:
            saved = await _with_ledger("写不进去", work)
        except ReviewStoreUnavailable as exc:
            if not _duplicate(exc):
                raise
            last_error = exc
            continue
        if not saved:
            raise ReviewStoreUnavailable(f"ERPNext 待审写了但读不回：{todo_key(review.kind, review.id)}")
        return _refresh(review, saved)
    raise ReviewStoreUnavailable(f"ERPNext 待审连撞 {_INSERT_ATTEMPTS if not fixed else 1} 次号：{last_error}")


def _refresh(review: Review, doc: Mapping[str, Any]) -> Review:
    """写完读回：手上这条换上单号、修改时间（同一轮后面接着改它时按这个核）。"""
    review.name = str(doc.get("name") or review.name)
    review.modified = str(doc.get("modified") or "")
    if doc.get("reference_type") == "Communication" and doc.get("reference_name"):
        review.communication = str(doc["reference_name"])
    return review


def _apply_to_doc(doc: dict[str, Any], review: Review) -> None:
    doc["description"] = description(review)
    doc["status"] = native_status(review.kind, review.status)
    if review.communication and not doc.get("reference_name"):
        doc["reference_type"], doc["reference_name"] = "Communication", review.communication


def _same(stored: Review, other: Review) -> bool:
    return all(getattr(stored, name) == getattr(other, name) for name in _stored_fields(other.kind))


async def save_review(review: Review) -> Review:
    """把手上这张待审（改过的栏）写回：读出整张待办，修改时间要和读出这张时一样，改完原生保存整单。
    单上现在的栏和手上这张已经一样（同一件事前面一步已写过）就不再写；栏不一样、中间又有人改过报
    ``ReviewStoreConflict``。没有这张（没建过）报不可用。"""

    async def work(erp):
        doc = await _todo_doc(erp, review.kind, review.id)
        if doc is None:
            raise ReviewStoreUnavailable(f"ERPNext 里没有待审 {todo_key(review.kind, review.id)}")
        current = _record(review.kind, doc)
        if current is not None:
            review.subject = review.subject or current.subject
            review.communication = review.communication or current.communication
            if current.marked and _same(current, review) and current.subject == review.subject:
                return doc
        if review.modified and str(doc.get("modified") or "") != review.modified:
            raise ReviewStoreConflict(f"待审 {todo_key(review.kind, review.id)} 已被改过")
        sent_modified = doc.get("modified")
        _apply_to_doc(doc, review)
        try:
            await erp.save(doc)
        except _operations("LedgerError"):
            fresh = await _todo_doc(erp, review.kind, review.id)
            if fresh is not None and fresh.get("modified") != sent_modified:
                raise ReviewStoreConflict(f"待审 {todo_key(review.kind, review.id)} 已被改过") from None
            raise
        return await _todo_doc(erp, review.kind, review.id)

    saved = await _with_ledger("改不了", work)
    return _refresh(review, saved) if saved else review


async def save_review_where(kind: str, review_id: int, *, when: Callable[[Review], bool],
                            values: Mapping[str, Any] | Callable[[Review], Mapping[str, Any]],
                            attempts: int = _SAVE_ATTEMPTS) -> Review | None:
    """比对再写一张待审（老写法 ``UPDATE … WHERE id、原状态没变``）：读出整张，``when(读出的这张)`` 为真才改，
    原生保存整单（核修改时间）。原状态对不上、单不在返回 None；中间被别人改过重读再核，最多 ``attempts`` 次，还撞返回 None。"""

    async def work(erp):
        for _attempt in range(max(1, attempts)):
            doc = await _todo_doc(erp, kind, review_id)
            if doc is None:
                return None
            current = _record(kind, doc)
            if current is None or not when(current):
                return None
            changes = values(current) if callable(values) else dict(values)
            for key, value in changes.items():
                if key in _LOCAL or key == "id":
                    continue
                setattr(current, key, value)
            sent_modified = doc.get("modified")
            _apply_to_doc(doc, current)
            try:
                await erp.save(doc)
            except _operations("LedgerError"):
                fresh = await _todo_doc(erp, kind, review_id)
                if fresh is not None and fresh.get("modified") != sent_modified:
                    continue
                raise
            saved = await _todo_doc(erp, kind, review_id)
            return _refresh(current, saved) if saved else current
        return None

    return await _with_ledger("改不了", work)


class AnsweredReviewOperation:
    """同一待审和答复只有一个写入者。重试只可核账，原答复与来源不可替换。"""

    def __init__(self):
        self.review: WechatReview
        self.key: str
        self.state: dict[str, Any]
        self.retry = False
        self.owns_claim = False
        self.attempt = uuid4().hex
        self.completion: dict[str, Any] = {}

    async def bind(self, review: WechatReview, answer_id: str, answer: str, source_id: int, resolution: dict):
        from .decision_journal import APPLY_STALE_AFTER

        self.review, self.key = review, answer_id
        raw = json.dumps([review.id, source_id, answer, resolution], ensure_ascii=False,
                         sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        if answer_id in review.continuations:
            self.state = review.continuations[answer_id]
            if self.state["source"] != f"wechat:{source_id}":
                raise ReviewStoreConflict("同一待审答复的来源已改变，已保留原执行凭据")
            changed = self.state["fingerprint"] != digest
            if changed and (self.state["phase"] == "complete" or self.state.get("lease_until", 0) > time()):
                raise ReviewStoreConflict("同一待审答复的内容已改变，已保留原执行凭据")
            self.retry = True
            if self.state["phase"] == "complete":
                return
            if self.state.get("lease_until", 0) > time():
                raise ReviewStoreConflict("原答复仍在执行，请在该次结束后核对")
            # 原执行中断（进程重启、超过接管期限）且没结案：这次接管。答复改过的，记下原指纹；
            # 原执行写没写进账由续办流程按原决定核实（写了按已入账回读，没写从头再办）。
            changes = {"fingerprint": digest, "superseded_fingerprint": self.state["fingerprint"]} if changed else {}
            await self.record(attempt=self.attempt, lease_until=time() + APPLY_STALE_AFTER.total_seconds(), **changes)
            self.owns_claim = True
            return
        self.state = {"fingerprint": digest, "source": f"wechat:{source_id}", "phase": "prepared",
                      "attempt": self.attempt, "lease_until": time() + APPLY_STALE_AFTER.total_seconds()}
        review.continuations[answer_id] = self.state
        await save_review(review)
        self.owns_claim = True

    async def release(self):
        # 进程中断时沿用决定账现有的接管期限；正常异常退出可立即重试。
        if self.owns_claim and self.state["phase"] != "complete":
            await self.record(lease_until=0)
        self.owns_claim = False

    async def record(self, **values):
        # 结案时原待审可能已经通过单据负责方保存，重新读取后只改这次答复。
        from .decision_journal import APPLY_STALE_AFTER

        old = dict(self.state)
        values.setdefault("lease_until", 0 if values.get("phase") == "complete" else time() + APPLY_STALE_AFTER.total_seconds())
        updated = json.loads(json.dumps({**old, **values}, ensure_ascii=False, default=str))
        if updated["phase"] == "complete":
            # 原命令、正式回读已存在决定单上；只保留重送所需的结果和身份。
            updated.pop("completion", None)
            updated.pop("effect", None)
        previous_version = None

        def changes(row):
            nonlocal previous_version
            previous_version = row.modified
            return {"continuations": {**row.continuations, self.key: updated}}

        saved = await save_review_where(
            WECHAT, self.review.id, when=lambda row: row.continuations.get(self.key) == old,
            values=changes,
        )
        if saved is None:
            raise ReviewStoreConflict("续办凭据已被另一处理更新，请重新核对")
        self.state = updated
        self.review.continuations = saved.continuations
        # 交回原流程的待审不得拿旧业务内容覆盖另一处理的修改。
        if self.review.modified == previous_version or _same(self.review, saved):
            self.review.modified = saved.modified

    async def restart(self):
        """原执行没写进账（已按原决定核实）：凭据回到起点，由这次从头办。"""
        await self.record(phase="prepared", attempt=self.attempt, decision_id=None, original_decision=None,
                          source_key=None, source_refs=None, command_hash=None, completion=None, effect=None,
                          restarted_from=self.state["phase"])

    async def owner_will_write(self, plan, candidate):
        await self.record(phase="checking_ledger", decision_id=plan.decision["decision_id"],
                          original_decision=plan.decision["human_override"]["original_decision_id"],
                          source_key=candidate.source_key, source_refs=list(candidate.source_refs),
                          command_hash=plan.command_hash, completion=self.completion)


async def save_reviews(reviews: Iterable[Review]) -> None:
    """几张一起写回（逐张比对再写；有一张撞上就报冲突，前面写成的不回滚）。"""
    for review in reviews:
        await save_review(review)


__all__ = [
    "CANCELLED_STATES", "DOCTYPE", "KINDS", "MAIL", "MailReview", "Review", "ReviewStoreConflict",
    "ReviewStoreUnavailable", "WECHAT", "WechatReview", "count_reviews", "description",
    "get_mail_review", "get_review", "get_wechat_review", "insert_review", "is_open", "latest_review",
    "list_reviews", "list_wechat_reviews", "native_status", "next_review_number",
    "review_number", "save_review", "save_review_where", "save_reviews", "source_key",
    "todo_key",
]
