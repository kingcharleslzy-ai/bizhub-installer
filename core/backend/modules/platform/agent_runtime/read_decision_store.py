"""读单决定记在扩展包的“读单决定”单据（BizHub Read Decision）上（消息块读单线第二轮）。

和老表 ``business_agent_decisions`` 一栏对一栏，栏名照旧：
- 单号＝决定号（单据按决定号命名）；老表的整数号 ``id`` 没有了，记录上的 ``id`` 给的也是决定号，
  老写法“按号先后”（``order_by(id)``、``id > 某张``）一律改按建单时刻（``creation``，再按单号）；
- 建单时刻、修改时刻＝自带的 ``creation``、``modified``（对外仍叫 ``created_at``、``updated_at``）；
- 时刻：单据里存站点时间（北京时间），这里对外一律给世界时、不带时区（和老表一样），调用方不用改；
- 长 JSON 栏（决定内容、授权、执行结果）原样存字符串。

“同一来源同一时间只能有一张有效决定”（老表那条带条件的唯一索引）靠单据的唯一栏“有效来源键”：状态有效
（current、review_pending、applying）时它等于来源键，变成终态时同一次整单保存里设成 None（不设空字符串，
空字符串也算一个值会撞唯一）。决定号、有效来源键撞了，插入报重复（``ReadDecisionDuplicate``），和老表唯一约束冲突同一种情况。

改单一律“读出整张单 → 核原状态 → 改 → 原生保存整单”：ERPNext 拿单上的修改时间比对，中间有人改过就拒，
这里重读再核一遍原状态，原状态变了就当“比对没对上”返回空，由调用方走原来的冲突分支。

写入方只有读单决定账（``ErpDecisionJournal``，``DecisionJournal`` 的 ERPNext 版本，状态机一条不改）和对账收尾那一处“比对再改”。
别的模块只读，经本模块对外入口（``public.read_decision_store``）或组合能力借。

ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用），做法和读单批次同一处。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields as dataclass_fields
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping

from .decision_journal import ACTIVE_STATES, BusinessAgentDecisionV2Error, DecisionJournal
from .source_cluster_store import site_text, utc_value

DOCTYPE = "BizHub Read Decision"

_TEXT = ("decision_id", "state", "source_key", "source_kind", "agent_name", "record_type", "action",
         "input_hash", "observed_facts_hash", "evidence_snapshot_hash", "formal_state_version", "policy_version")
_OPTIONAL_TEXT = ("source_id", "model", "supersedes_decision_id", "active_source_key", "source_communication")
_TIMES = ("expires_at", "apply_started_at", "consumed_at", "invalidated_at")
BLOB_FIELDS = ("decision_json", "authorized_by", "consumed_by")
_SCALARS = ["name", "creation", "modified", *_TEXT, *_OPTIONAL_TEXT, *_TIMES]
_READ_ONLY = {"id", "name", "created_at", "updated_at", "active_source_key", "source_communication"}
_SAVE_ATTEMPTS = 3


class ReadDecisionStoreUnavailable(RuntimeError):
    """ERPNext 读单决定读写不通：这一轮不写，下次再来（不许退回老库）。按“外部账本暂时连不上”重试。"""

    category = "external_ledger_unavailable"
    retryable = True


class ReadDecisionDuplicate(RuntimeError):
    """决定号或有效来源键撞了：和老表唯一约束冲突同一种情况。"""


@dataclass
class DecisionRecord:
    """一张读单决定。属性名和老模型 ``BusinessAgentDecision`` 一样（``id`` 给的是决定号）；
    也能按老写法当字典取（``row["state"]``），决定账和老 SQL 行一样用。"""

    id: str
    decision_id: str
    source_key: str = ""
    source_kind: str = ""
    source_id: str | None = None
    agent_name: str = ""
    record_type: str = ""
    input_hash: str = ""
    observed_facts_hash: str = ""
    evidence_snapshot_hash: str = ""
    formal_state_version: str = ""
    policy_version: str = ""
    model: str | None = None
    action: str = ""
    decision_json: str | None = None
    state: str = "current"
    supersedes_decision_id: str | None = None
    authorized_by: str | None = None
    consumed_by: str | None = None
    expires_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    apply_started_at: datetime | None = None
    consumed_at: datetime | None = None
    invalidated_at: datetime | None = None
    source_communication: str | None = None

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key) from None

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def keys(self) -> tuple[str, ...]:
        return _RECORD_FIELDS

    @property
    def payload(self) -> dict[str, Any]:
        """决定内容（``decision_json``）解出来的字典；解不出给空字典。"""
        try:
            value = json.loads(self.decision_json or "")
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}


_RECORD_FIELDS = tuple(item.name for item in dataclass_fields(DecisionRecord))


# ---------------------------------------------------------------- 单据行 ↔ 老表那一栏一栏


def decision_values(row: Mapping[str, Any]) -> dict[str, Any]:
    """单据（或列表行）→ 老决定表那一栏一栏（没取的长 JSON 栏不出现）。"""
    values: dict[str, Any] = {"id": str(row["name"])}
    for key in _TEXT:
        values[key] = str(row.get(key) or "")
    values["decision_id"] = values["decision_id"] or str(row["name"])
    for key in _OPTIONAL_TEXT:
        values[key] = row.get(key) or None
    for key in _TIMES:
        values[key] = utc_value(row.get(key))
    for key in BLOB_FIELDS:
        if key in row or row.get("doctype") == DOCTYPE:
            values[key] = row.get(key) if row.get(key) not in ("", None) else None
    values["created_at"] = utc_value(row.get("creation"))
    values["updated_at"] = utc_value(row.get("modified"))
    return values


def _record(values: Mapping[str, Any]) -> DecisionRecord:
    return DecisionRecord(**{key: values[key] for key in _RECORD_FIELDS if key in values})


def _doc_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return site_text(value)
    return value


def _active_key(state: str, source_key: str) -> str | None:
    return source_key if state in ACTIVE_STATES else None


# ---------------------------------------------------------------- ERPNext 读写


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger():
    return _operations("ErpClient").from_settings()


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


async def _with_ledger(label: str, work: Callable[[Any], Any]) -> Any:
    try:
        erp = _ledger()
        try:
            return await work(erp)
        finally:
            await erp.close()
    except _ledger_errors() as exc:
        raise ReadDecisionStoreUnavailable(f"ERPNext 读单决定{label}：{exc}") from exc


async def _get_doc(erp: Any, decision_id: str) -> dict[str, Any] | None:
    try:
        return await erp.get(DOCTYPE, str(decision_id), live=True)
    except _operations("LedgerError") as exc:
        if getattr(exc, "status_code", None) == 404:
            return None
        raise


async def _list_rows(erp: Any, filters: list, *, fields: list[str], order_by: str,
                     limit: int | None = None) -> list[dict[str, Any]]:
    return await erp.list_pages(DOCTYPE, fields=fields,
                                filters=filters, order_by=order_by, limit=limit)


def _fields(blobs: Iterable[str]) -> list[str]:
    return [*_SCALARS, *[key for key in blobs if key in BLOB_FIELDS]]


async def get_decision(decision_id: str | None) -> DecisionRecord | None:
    """一张决定（整张单）。没有这张单返回 None。"""
    if not decision_id:
        return None
    doc = await _with_ledger("读不到", lambda erp: _get_doc(erp, str(decision_id)))
    return _record(decision_values(doc)) if doc else None


def _filters(*, decision_ids: Iterable[str] | None = None, decision_id: str | None = None,
             source_key: str | None = None, source_keys: Iterable[str] | None = None,
             source_kind: str | None = None, source_kinds: Iterable[str] | None = None,
             source_id: Any = None, source_ids: Iterable[Any] | None = None,
             agent_name: str | None = None, agent_names: Iterable[str] | None = None,
             record_type: str | None = None, record_types: Iterable[str] | None = None,
             state: str | None = None, states: Iterable[str] | None = None,
             exclude_states: Iterable[str] | None = None, action: str | None = None,
             actions: Iterable[str] | None = None, observed_facts_hash: str | None = None,
             observed_facts_hashes: Iterable[str] | None = None,
             supersedes_decision_id: str | None = None, supersedes_decision_ids: Iterable[str] | None = None,
             exclude_decision_id: str | None = None, model: str | None = None, model_prefix: str | None = None,
             input_hash: str | None = None, policy_version: str | None = None,
             created_after: datetime | None = None, created_since: datetime | None = None,
             created_before: datetime | None = None, json_contains: str | Iterable[str] | None = None,
             active: bool | None = None) -> list | None:
    """查决定的条件（老写法里的 where 都能表达）；某一项给了空集合（一定查不到）返回 None。

    ``model_prefix``：模型栏以这段开头（老写法 ``model.like('human_review:%')``）。
    ``json_contains``：决定内容里包含这段文字（老写法 ``decision_json.like('%…%')``；给几段就都要包含）。
    ``active``：只要有效的（有效来源键有值）或只要终态的。
    ``created_after`` 不含、``created_since`` 含（老写法 ``id > 某张`` 改成建单时刻晚于那张）。"""
    filters: list = []

    def members_of(values: Iterable[Any] | None, key: str) -> bool:
        if values is None:
            return True
        wanted = sorted({str(value) for value in values if value is not None and value != ""})
        if not wanted:
            return False
        filters.append([key, "in", wanted])
        return True

    if not (members_of(decision_ids, "name") and members_of(source_keys, "source_key")
            and members_of(source_kinds, "source_kind") and members_of(source_ids, "source_id")
            and members_of(agent_names, "agent_name") and members_of(record_types, "record_type")
            and members_of(states, "state") and members_of(actions, "action")
            and members_of(observed_facts_hashes, "observed_facts_hash")
            and members_of(supersedes_decision_ids, "supersedes_decision_id")):
        return None
    if exclude_states:
        filters.append(["state", "not in", sorted({str(item) for item in exclude_states})])
    for key, value in (("name", decision_id), ("source_key", source_key), ("source_kind", source_kind),
                       ("source_id", source_id), ("agent_name", agent_name), ("record_type", record_type),
                       ("state", state), ("action", action), ("observed_facts_hash", observed_facts_hash),
                       ("supersedes_decision_id", supersedes_decision_id), ("model", model),
                       ("input_hash", input_hash), ("policy_version", policy_version)):
        if value is not None:
            filters.append([key, "=", str(value)])
    if model_prefix:
        filters.append(["model", "like", f"{model_prefix}%"])
    if exclude_decision_id is not None:
        filters.append(["name", "!=", str(exclude_decision_id)])
    if created_after is not None:
        filters.append(["creation", ">", site_text(created_after)])
    if created_since is not None:
        filters.append(["creation", ">=", site_text(created_since)])
    if created_before is not None:
        filters.append(["creation", "<", site_text(created_before)])
    if json_contains:
        for token in ([json_contains] if isinstance(json_contains, str) else json_contains):
            if token:
                filters.append(["decision_json", "like", f"%{token}%"])
    if active is not None:
        filters.append(["active_source_key", "is", "set" if active else "not set"])
    return filters


async def list_decisions(*, newest_first: bool = False, limit: int | None = None,
                         blobs: Iterable[str] = BLOB_FIELDS, **conditions: Any) -> list[DecisionRecord]:
    """按条件查决定（条件见 ``_filters``），按建单时刻（再按单号）排，``newest_first`` 新的在前
    （老写法 ``order_by(id.desc())``）。``blobs`` 只取要用的长 JSON 栏（默认三栏都取）。
    什么条件都不给不许查（决定会越积越多）。"""
    filters = _filters(**conditions)
    if filters is None:
        return []
    if not filters:
        raise ValueError("list_decisions needs at least one condition")
    direction = "desc" if newest_first else "asc"
    rows = await _with_ledger("读不到", lambda erp: _list_rows(
        erp, filters, fields=_fields(blobs), order_by=f"creation {direction}, name {direction}", limit=limit))
    return [_record(decision_values(row)) for row in rows]


async def latest_decision(**conditions: Any) -> DecisionRecord | None:
    """符合条件的最新一张（老写法 ``order_by(id.desc()).limit(1)``）。"""
    found = await list_decisions(newest_first=True, limit=1, **conditions)
    return found[0] if found else None


async def get_decisions(decision_ids: Iterable[str | None], *,
                        blobs: Iterable[str] = BLOB_FIELDS) -> dict[str, DecisionRecord]:
    """按决定号批量取：{决定号: 决定}，没有的不在结果里。"""
    wanted = sorted({str(item) for item in decision_ids if item})
    if not wanted:
        return {}
    return {item.decision_id: item for item in await list_decisions(decision_ids=wanted, blobs=blobs)}


async def active_decision_for_source(source_key: str) -> DecisionRecord | None:
    """这个来源现在有效的那一张（有效来源键＝来源键，最多一张）。"""
    found = await list_decisions(active=True, source_key=str(source_key), newest_first=True, limit=1)
    return found[0] if found else None


# ---------------------------------------------------------------- 写


async def source_communication_for(source_kind: str | None, source_id: Any) -> str | None:
    """来源那条往来记录号：群消息按 ``opening:wechat_messages:<号>``、邮件按 ``opening:mail_messages:<号>`` 找，
    找不到（或读不通）留空，不挡写决定。"""
    text = str(source_id or "").strip()
    if source_kind not in {"wechat", "mail"} or not text.isdigit():
        return None
    from .review_experience_store import ReviewExperienceStoreUnavailable, _source_communications

    ref = f"{source_kind}:{int(text)}"
    try:
        return (await _source_communications([ref])).get(ref) or None
    except ReviewExperienceStoreUnavailable:
        return None


def _new_doc(values: Mapping[str, Any]) -> dict[str, Any]:
    doc = {key: _doc_value(value) for key, value in values.items()
           if key not in _READ_ONLY and value is not None}
    doc["decision_id"] = str(values["decision_id"])
    doc["active_source_key"] = _active_key(str(values.get("state") or ""), str(values.get("source_key") or ""))
    return doc


async def insert_decision(values: Mapping[str, Any], *, source_communication: str | None = None) -> DecisionRecord:
    """写一张新决定，返回读回的那张。决定号或有效来源键撞了报 ``ReadDecisionDuplicate``。"""
    doc = _new_doc(values)
    if source_communication:
        doc["source_communication"] = source_communication

    async def work(erp):
        try:
            await erp.insert(DOCTYPE, doc)
        except _operations("LedgerError") as exc:
            if "Duplicate entry" in str(exc) or "DuplicateEntryError" in str(exc) or "UniqueValidationError" in str(exc):
                raise ReadDecisionDuplicate(str(exc)) from exc
            raise
        return await _get_doc(erp, doc["decision_id"])

    saved = await _with_ledger("写不进去", work)
    if not saved:
        raise ReadDecisionStoreUnavailable(f"ERPNext 读单决定写了但读不回：{doc['decision_id']}")
    return _record(decision_values(saved))


async def save_decision_where(decision_id: str, *, when: Callable[[DecisionRecord], bool],
                              values: Mapping[str, Any] | Callable[[DecisionRecord], Mapping[str, Any]],
                              attempts: int = _SAVE_ATTEMPTS) -> DecisionRecord | None:
    """比对再写一张决定：读出整张单，``when(读出的这张)`` 为真才改，原生保存整单（核修改时间）。

    原状态对不上（``when`` 为假、单不在）返回 None；中间被别人改过（修改时间对不上）重读再核，最多
    ``attempts`` 次，还撞就返回 None。状态一改，有效来源键在同一次保存里跟着改（有效＝来源键，终态＝None）。
    ``values`` 里的 ``updated_at`` 不用给（修改时刻由 ERPNext 记）。成功返回保存后的那张。"""

    async def work(erp):
        for _attempt in range(max(1, attempts)):
            doc = await _get_doc(erp, decision_id)
            if doc is None:
                return None
            current = _record(decision_values(doc))
            if not when(current):
                return None
            changes = values(current) if callable(values) else dict(values)
            for key, value in changes.items():
                if key in _READ_ONLY:
                    continue
                doc[key] = _doc_value(value)
            doc["active_source_key"] = _active_key(str(doc.get("state") or ""), str(doc.get("source_key") or ""))
            sent_modified = doc.get("modified")
            try:
                await erp.call("frappe.client.save", doc=doc)
            except _operations("LedgerError"):
                fresh = await _get_doc(erp, decision_id)
                if fresh is not None and fresh.get("modified") != sent_modified:
                    continue  # 中间有人改过：重读再核
                raise
            saved = await _get_doc(erp, decision_id)
            return _record(decision_values(saved)) if saved else None
        return None

    return await _with_ledger("改不了", work)


# ---------------------------------------------------------------- 读单决定账的 ERPNext 版本


class ErpDecisionJournal(DecisionJournal):
    """同一套决定状态机（``DecisionJournal``：写新决定先把同来源有效的置 superseded、在 applying 就报错；
    reserve current→applying 校验命令指纹；finalize applying→consumed；invalidate；待审换掉 superseded），
    决定存在 ERPNext 读单决定单据上。

    原来“UPDATE … WHERE id、原状态（和动作）没变”的比对再写，改成读出整张单核原状态（和动作），改完原生保存整单；
    对不上照旧报原来那句冲突（``decision_*_cas_conflict``）。写入当场落 ERPNext，不等老库提交：
    决定号由决定内容算出，老库那边回滚后重跑同一张决定会认回原来那张（``persist`` 见到同号就原样返回）。
    """

    def __init__(self, *, schema_version: str, runtime_fingerprint: str):
        super().__init__(None, schema_version=schema_version, runtime_fingerprint=runtime_fingerprint)

    async def _flush(self) -> None:
        return None

    async def load(self, decision_id: str) -> DecisionRecord | None:
        return await get_decision(decision_id)

    async def _active_for_source(self, source_key: str) -> DecisionRecord | None:
        return await active_decision_for_source(source_key)

    async def _latest_parent(self, *, source_key: str, record_type: str, decision_id: str) -> DecisionRecord | None:
        return await latest_decision(source_key=source_key, record_type=record_type,
                                     exclude_decision_id=decision_id or None)

    async def _cas(self, row, values, error, *, actions: tuple[str, ...] | None = None):
        previous_state = row["state"]
        saved = await save_decision_where(
            str(row["decision_id"]),
            when=lambda current: current.state == previous_state and (actions is None or current.action in actions),
            values={key: value for key, value in values.items() if key != "updated_at"}, attempts=1)
        if saved is None:
            raise BusinessAgentDecisionV2Error(error)

    async def _insert(self, values: Mapping[str, Any]) -> None:
        communication = await source_communication_for(values.get("source_kind"), values.get("source_id"))
        await insert_decision(values, source_communication=communication)


__all__ = [
    "BLOB_FIELDS", "DOCTYPE", "DecisionRecord", "ErpDecisionJournal", "ReadDecisionDuplicate",
    "ReadDecisionStoreUnavailable", "active_decision_for_source",
    "decision_values", "get_decision", "get_decisions", "insert_decision",
    "latest_decision", "list_decisions", "save_decision_where", "source_communication_for",
]
