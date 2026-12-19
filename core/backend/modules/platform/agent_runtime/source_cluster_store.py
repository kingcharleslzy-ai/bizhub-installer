"""读单批次记在扩展包的“读单批次”单据（BizHub Read Batch）上，成员是它的子表 ``members``（消息块读单线第二轮）。

和老表 ``business_agent_source_clusters`` / ``business_agent_source_cluster_members`` 一栏对一栏，栏名照旧：
- 批次号 ``id``＝单号（自动编号，整数）；建单时刻、修改时刻＝自带的 ``creation``、``modified``；
- 成员号 ``id``＝子表行号（字符串），所在批次 ``cluster_id``＝子表的 ``parent``；
- 时刻：单据里存站点时间（北京时间），这里对外一律给世界时、不带时区（和老表一样），调用方不用改；
- 长 JSON 栏原样存字符串。

唯一：执行号是单据的唯一栏（插入撞了报重复）；成员的“同批次同来源”“同批次同序号”两组唯一在建单前核一遍（成员只在建单时一次写进去，以后只改状态）。
改单一律“读出整张单 → 核原状态 → 改 → 原生保存整单”：ERPNext 拿单上的修改时间比对，中间有人改过就拒，
这里重读再核一遍原状态，原状态变了就当“比对没对上”返回空，由调用方走原来的冲突分支。

ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用），做法和消息口同一处。
写入方只有读单批次账（``SourceJournal`` 的 ERPNext 版本，在本文件末尾）和对账收尾那一处“比对再改”。
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields as dataclass_fields
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

from .source_journal import INVENTORY_WAIT_CATEGORY, INVENTORY_WAIT_STALL, SourceClusterStateError, SourceJournal

DOCTYPE = "BizHub Read Batch"
MEMBER_DOCTYPE = "BizHub Read Batch Member"
CLUSTER_TABLE = "business_agent_source_clusters"
MEMBER_TABLE = "business_agent_source_cluster_members"

_CLUSTER_TEXT = ("execution_key", "cluster_id", "agent_name", "business_date", "status", "source_scope",
                 "runtime_version", "runtime_fingerprint", "inference_fingerprint", "visual_fingerprint",
                 "deterministic_fingerprint", "code_version", "manifest_hash")
_CLUSTER_OPTIONAL_TEXT = ("claim_token", "failure_category", "error_fingerprint", "last_error")
_CLUSTER_INT = ("claim_generation", "attempt_count", "model_call_count", "expected_source_count",
                "expected_part_count", "processed_source_count", "processed_part_count")
_CLUSTER_TIMES = ("next_retry_at", "lease_expires_at", "started_at", "completed_at")
BLOB_FIELDS = ("manifest_json", "coverage_json", "result_json")
_CLUSTER_SCALARS = ["name", "creation", "modified", "retryable", *_CLUSTER_TEXT, *_CLUSTER_OPTIONAL_TEXT,
                    *_CLUSTER_INT, *_CLUSTER_TIMES]
_MEMBER_FIELDS = ["name", "parent", "idx", "creation", "modified", "ordinal", "source_ref", "source_kind",
                  "source_id", "source_sha256", "coverage_status", "candidate_refs_json", "error_fingerprint",
                  "processed_at"]
_SAVE_ATTEMPTS = 3

# 读单批次状态只许按这张表走（所有者 12-18 第二期“状态唯一化”）。为什么放这里：批次落库只经本文件
# ``insert_cluster`` / ``save_cluster_where`` 两个函数，一处管全，不在读单算法的十几个改状态点逐个加判断。
# 比的是“这次读出来的库里状态”对“这次要写的状态”：读单一窗会把同一次提交里的几步改动合成一次落库，
# 只有落库口看到的才是真迁移。状态没变的写（续租、检查点、库存唤醒、超时接管换令牌、只改成员）不查表。
# 每一格的来处：领读单（含带可复用读单结果的零模型重领）、换版接管、替换、读完五选一、读单失败、
# 领推进、推进办完或失败、待审办结收尾、对账收尾。表外的迁移（如“已完成”退回“待读”）当错挡下。
_ALLOWED_STATUS_MOVES: dict[str, frozenset[str]] = {
    "pending": frozenset({"running", "superseded"}),
    "retry_pending": frozenset({"running", "pending", "superseded", "quarantined"}),
    "running": frozenset({"pending", "superseded", "quarantined", "retry_pending", "awaiting_owner_apply",
                          "completed_with_quarantine", "review_pending", "completed"}),
    "awaiting_owner_apply": frozenset({"promotion_running", "completed", "completed_with_quarantine"}),
    "promotion_running": frozenset({"awaiting_owner_apply", "promotion_quarantined", "retry_pending",
                                    "completed_with_quarantine", "review_pending", "completed"}),
    "review_pending": frozenset({"completed", "completed_with_quarantine", "running"}),
    "completed": frozenset({"running"}),
    "completed_with_quarantine": frozenset({"running"}),
    "quarantined": frozenset({"running"}),
    "promotion_quarantined": frozenset({"running"}),
    "superseded": frozenset({"running"}),
}


def status_move_allowed(before: str | None, after: str) -> bool:
    """新建只许“待读”；状态没变一律放行；其余查表。"""
    if before is None:
        return after == "pending"
    return before == after or after in _ALLOWED_STATUS_MOVES.get(before, frozenset())


class SourceClusterStoreUnavailable(RuntimeError):
    """ERPNext 读单批次读写不通：这一轮不领、不写，下次再来（不许退回老库）。按“外部账本暂时连不上”重试。"""

    category = "external_ledger_unavailable"
    retryable = True


class SourceClusterDuplicate(RuntimeError):
    """执行号（或成员两组唯一）撞了：和老表唯一约束冲突同一种情况。"""


@dataclass
class SourceClusterMemberRecord:
    """一个批次成员。属性名和老成员表的栏一样。"""

    id: str
    cluster_id: int
    ordinal: int
    source_ref: str
    source_kind: str
    source_id: str
    source_sha256: str = ""
    coverage_status: str = "pending"
    candidate_refs_json: str | None = None
    error_fingerprint: str | None = None
    processed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass
class SourceClusterRecord:
    """一个读单批次。属性名和老批次表的栏一样；``members`` 只在要了成员时才有。"""

    id: int
    execution_key: str = ""
    cluster_id: str = ""
    agent_name: str = ""
    business_date: str = ""
    source_scope: str = ""
    runtime_version: str = ""
    runtime_fingerprint: str = ""
    inference_fingerprint: str = ""
    visual_fingerprint: str = ""
    deterministic_fingerprint: str = ""
    code_version: str = ""
    claim_generation: int = 0
    manifest_hash: str = ""
    status: str = "pending"
    manifest_json: str | None = None
    coverage_json: str | None = None
    result_json: str | None = None
    expected_source_count: int = 0
    expected_part_count: int = 0
    processed_source_count: int = 0
    processed_part_count: int = 0
    attempt_count: int = 0
    model_call_count: int = 0
    retryable: bool = True
    failure_category: str | None = None
    error_fingerprint: str | None = None
    last_error: str | None = None
    next_retry_at: datetime | None = None
    claim_token: str | None = None
    lease_expires_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    members: list[SourceClusterMemberRecord] = field(default_factory=list)


_RECORD_FIELDS = tuple(item.name for item in dataclass_fields(SourceClusterRecord) if item.name != "members")
_MEMBER_RECORD_FIELDS = tuple(item.name for item in dataclass_fields(SourceClusterMemberRecord))


# ---------------------------------------------------------------- 时刻：单据里是站点时间，对外是世界时


def _zone() -> ZoneInfo:
    from backend.config import settings

    return ZoneInfo(settings.business_timezone)


def site_text(value: datetime | None) -> str | None:
    """世界时（不带时区）→ 单据栏里存的站点时间文字。"""
    if value is None:
        return None
    instant = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return instant.astimezone(_zone()).replace(tzinfo=None).isoformat(sep=" ")


def utc_value(value: Any) -> datetime | None:
    """单据栏里的站点时间 → 世界时（不带时区）。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        local = value
    else:
        try:
            local = datetime.fromisoformat(str(value).strip().replace("T", " "))
        except ValueError:
            return None
    if local.tzinfo is None:
        local = local.replace(tzinfo=_zone())
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _doc_value(value: Any) -> Any:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, datetime):
        return site_text(value)
    return value


# ---------------------------------------------------------------- 单据行 ↔ 老表那一栏一栏


def cluster_values(row: Mapping[str, Any]) -> dict[str, Any]:
    """单据（或列表行）→ 老批次表那一栏一栏（没取的长 JSON 栏不出现）。"""
    values: dict[str, Any] = {"id": int(row["name"])}
    # 普通栏每次都取（空栏可能不回）；长 JSON 栏只有整张单或点名要了才有。
    for key in _CLUSTER_TEXT:
        values[key] = str(row.get(key) or "")
    for key in _CLUSTER_OPTIONAL_TEXT:
        values[key] = row.get(key) or None
    for key in _CLUSTER_INT:
        values[key] = int(row.get(key) or 0)
    for key in _CLUSTER_TIMES:
        values[key] = utc_value(row.get(key))
    for key in BLOB_FIELDS:
        if key in row or row.get("doctype") == DOCTYPE:
            values[key] = row.get(key) if row.get(key) not in ("", None) else None
    values["retryable"] = bool(int(row.get("retryable") or 0))
    values["created_at"] = utc_value(row.get("creation"))
    values["updated_at"] = utc_value(row.get("modified"))
    return values


def member_values(row: Mapping[str, Any], cluster_id: int | None = None) -> dict[str, Any]:
    """子表行 → 老成员表那一栏一栏。"""
    return {
        "id": str(row["name"]),
        "cluster_id": int(cluster_id if cluster_id is not None else row["parent"]),
        "ordinal": int(row.get("ordinal") or 0),
        "source_ref": str(row.get("source_ref") or ""),
        "source_kind": str(row.get("source_kind") or ""),
        "source_id": str(row.get("source_id") or ""),
        "source_sha256": str(row.get("source_sha256") or ""),
        "coverage_status": str(row.get("coverage_status") or ""),
        "candidate_refs_json": row.get("candidate_refs_json") or None,
        "error_fingerprint": row.get("error_fingerprint") or None,
        "processed_at": utc_value(row.get("processed_at")),
        "created_at": utc_value(row.get("creation")),
        "updated_at": utc_value(row.get("modified")),
    }


def _doc_members(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    cluster_id = int(doc["name"])
    rows = [member_values(row, cluster_id) for row in doc.get("members") or []]
    return sorted(rows, key=lambda item: item["ordinal"])


def _cluster_record(values: Mapping[str, Any], members: Iterable[Mapping[str, Any]] = ()) -> SourceClusterRecord:
    return SourceClusterRecord(**{key: values[key] for key in _RECORD_FIELDS if key in values},
                               members=[_member_record(item) for item in members])


def _member_record(values: Mapping[str, Any]) -> SourceClusterMemberRecord:
    return SourceClusterMemberRecord(**{key: values[key] for key in _MEMBER_RECORD_FIELDS if key in values})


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
        raise SourceClusterStoreUnavailable(f"ERPNext 读单批次{label}：{exc}") from exc


async def _get_doc(erp: Any, cluster_id: int) -> dict[str, Any] | None:
    try:
        return await erp.get(DOCTYPE, str(int(cluster_id)), live=True)
    except _operations("LedgerError") as exc:
        if getattr(exc, "status_code", None) == 404:
            return None
        raise


async def _list_rows(erp: Any, filters: list, *, fields: list[str], order_by: str,
                     limit: int | None = None) -> list[dict[str, Any]]:
    return await erp.list_pages(DOCTYPE, fields=fields,
                                filters=filters, order_by=order_by, limit=limit)


def _fields(blobs: Iterable[str]) -> list[str]:
    wanted = [key for key in blobs if key in BLOB_FIELDS]
    return [*_CLUSTER_SCALARS, *wanted]


async def get_cluster(cluster_id: int) -> SourceClusterRecord | None:
    """一个批次（整张单，带成员）。没有这张单返回 None。"""
    doc = await _with_ledger("读不到", lambda erp: _get_doc(erp, cluster_id))
    return _cluster_record(cluster_values(doc), _doc_members(doc)) if doc else None


def _cluster_filters(*, ids: Iterable[int] | None = None, agent_name: str | None = None,
                     agent_names: Iterable[str] | None = None, statuses: Iterable[str] | None = None,
                     exclude_statuses: Iterable[str] | None = None, business_date: str | None = None,
                     business_dates: Iterable[str] | None = None, business_date_from: str | None = None,
                     cluster_id: str | None = None, cluster_ids: Iterable[str] | None = None,
                     manifest_hash: str | None = None, execution_key: str | None = None,
                     id_above: int | None = None, exclude_id: int | None = None, has_result: bool | None = None,
                     created_since: datetime | None = None, created_before: datetime | None = None,
                     completed_since: datetime | None = None,
                     manifest_contains: str | None = None, result_contains: str | None = None) -> list | None:
    """查批次的条件；某一项给了空集合（一定查不到）返回 None。"""
    filters: list = []

    def members_of(values: Iterable[Any] | None, key: str, cast=str) -> bool:
        if values is None:
            return True
        wanted = sorted({cast(value) for value in values if value is not None and value != ""})
        if not wanted:
            return False
        filters.append([key, "in", wanted])
        return True

    if not (members_of(ids, "name", int) and members_of(agent_names, "agent_name")
            and members_of(statuses, "status") and members_of(business_dates, "business_date")
            and members_of(cluster_ids, "cluster_id")):
        return None
    if exclude_statuses:
        filters.append(["status", "not in", sorted({str(item) for item in exclude_statuses})])
    for key, value in (("agent_name", agent_name), ("business_date", business_date), ("cluster_id", cluster_id),
                       ("manifest_hash", manifest_hash), ("execution_key", execution_key)):
        if value is not None:
            filters.append([key, "=", str(value)])
    if business_date_from is not None:
        filters.append(["business_date", ">=", str(business_date_from)])
    if id_above is not None:
        filters.append(["name", ">", int(id_above)])
    if exclude_id is not None:
        filters.append(["name", "!=", int(exclude_id)])
    if has_result is not None:
        filters.append(["result_json", "is", "set" if has_result else "not set"])
    if created_since is not None:
        filters.append(["creation", ">=", site_text(created_since)])
    if created_before is not None:
        filters.append(["creation", "<", site_text(created_before)])
    if completed_since is not None:
        filters.append(["completed_at", ">=", site_text(completed_since)])
    if manifest_contains:
        filters.append(["manifest_json", "like", f"%{manifest_contains}%"])
    if result_contains:
        filters.append(["result_json", "like", f"%{result_contains}%"])
    return filters


async def list_clusters(*, newest_first: bool = False, order: str = "id", limit: int | None = None,
                        members: bool = False, blobs: Iterable[str] = (),
                        **conditions: Any) -> list[SourceClusterRecord]:
    """按条件查批次（条件见 ``_cluster_filters``）。排序 ``order``：``id``（单号）或 ``created``（建单时刻，再按单号）；
    ``blobs`` 只取要用的长 JSON 栏（默认不取）；``members`` 要不要带成员（另查一次子表）。"""
    filters = _cluster_filters(**conditions)
    if filters is None:
        return []
    direction = "desc" if newest_first else "asc"
    order_by = f"name {direction}" if order == "id" else f"creation {direction}, name {direction}"
    rows = await _with_ledger("读不到", lambda erp: _list_rows(erp, filters, fields=_fields(blobs),
                                                              order_by=order_by, limit=limit))
    values = [cluster_values(row) for row in rows]
    by_cluster: dict[int, list[dict[str, Any]]] = {}
    if members and values:
        for item in await _member_rows([["parent", "in", sorted(value["id"] for value in values)]]):
            by_cluster.setdefault(item["cluster_id"], []).append(item)
    return [_cluster_record(value, by_cluster.get(value["id"], ())) for value in values]


async def inventory_waiting_clusters(*, now_utc: datetime, members: bool = False,
                                    **conditions: Any) -> list[SourceClusterRecord]:
    """正按排定时间等库存的批次（缺货短等、到点转值班台，不是卡住），健康巡检据此不报“队列阻塞”“群消息没读完”。

    排定的重试时刻过了 ``INVENTORY_WAIT_STALL`` 还没被重领的不算：那是队伍真卡住了，巡检照常报（#4572）。"""

    def naive_utc(value: datetime) -> datetime:
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo is not None else value

    stalled_before = naive_utc(now_utc) - INVENTORY_WAIT_STALL
    rows = await list_clusters(statuses=("retry_pending", "awaiting_owner_apply"), members=members, blobs=(),
                               **conditions)
    return [row for row in rows
            if row.failure_category == INVENTORY_WAIT_CATEGORY and row.retryable
            and row.next_retry_at is not None and naive_utc(row.next_retry_at) > stalled_before]


async def get_clusters(ids: Iterable[int], *, members: bool = False,
                       blobs: Iterable[str] = BLOB_FIELDS) -> dict[int, SourceClusterRecord]:
    wanted = sorted({int(item) for item in ids})
    if not wanted:
        return {}
    return {item.id: item for item in await list_clusters(ids=wanted, members=members, blobs=blobs)}


async def _member_rows(filters: list) -> list[dict[str, Any]]:
    rows = await _with_ledger("成员读不到", lambda erp: erp.list(
        MEMBER_DOCTYPE, parent=DOCTYPE, fields=_MEMBER_FIELDS, filters=filters,
        order_by="parent asc, idx asc"))
    values = [member_values(row) for row in rows]
    return sorted(values, key=lambda item: (item["cluster_id"], item["ordinal"]))


def _member_filters(*, source_refs: Iterable[str] | None = None, cluster_ids: Iterable[int] | None = None,
                    source_kind: str | None = None, source_ids: Iterable[Any] | None = None,
                    coverage_statuses: Iterable[str] | None = None) -> list | None:
    filters: list = []
    for key, values, cast in (("source_ref", source_refs, str), ("parent", cluster_ids, lambda v: str(int(v))),
                              ("source_id", source_ids, str), ("coverage_status", coverage_statuses, str)):
        if values is None:
            continue
        wanted = sorted({cast(value) for value in values if value is not None and value != ""})
        if not wanted:
            return None
        filters.append([key, "in", wanted])
    if source_kind is not None:
        filters.append(["source_kind", "=", str(source_kind)])
    return filters


async def list_members(**conditions: Any) -> list[SourceClusterMemberRecord]:
    """按来源（``source_refs``，或 ``source_kind`` ＋ ``source_ids``）、批次号、覆盖状态查成员（按来源反查所在批次）。
    排序：批次号、序号。什么条件都不给不许查（成员表很大）。"""
    filters = _member_filters(**conditions)
    if filters is None:
        return []
    if not filters:
        raise ValueError("list_members needs at least one condition")
    return [_member_record(item) for item in await _member_rows(filters)]


async def source_history(*, agent_name: str | None = None, statuses: Iterable[str] | None = None,
                         exclude_statuses: Iterable[str] | None = None, business_date_from: str | None = None,
                         blobs: Iterable[str] = (), members: bool = False,
                         **member_conditions: Any) -> list[tuple[SourceClusterMemberRecord, SourceClusterRecord]]:
    """这些来源进过的所有批次：（成员, 所在批次），按来源、批次建单时刻新的在前、单号大的在前排（老表里
    “成员 join 批次 order by source_ref, created_at desc, id desc”那一种）。批次条件只筛批次。"""
    found = await list_members(**member_conditions)
    if not found:
        return []
    clusters = {item.id: item for item in await list_clusters(
        ids={member.cluster_id for member in found}, agent_name=agent_name, statuses=statuses,
        exclude_statuses=exclude_statuses, business_date_from=business_date_from, blobs=blobs, members=members)}
    pairs = [(member, clusters[member.cluster_id]) for member in found if member.cluster_id in clusters]
    pairs.sort(key=lambda pair: (pair[1].created_at or datetime.min, pair[1].id), reverse=True)
    pairs.sort(key=lambda pair: pair[0].source_ref)
    return pairs


async def latest_cluster_for_source(source_ref: str, *, agent_name: str | None = None,
                                    statuses: Iterable[str] | None = None,
                                    blobs: Iterable[str] = BLOB_FIELDS) -> SourceClusterRecord | None:
    """这个来源最近进的那一批（单号最大的；可限定读单助手、批次状态）。"""
    found = await list_members(source_refs=[source_ref])
    ids = sorted({member.cluster_id for member in found}, reverse=True)
    if not ids:
        return None
    candidates = await list_clusters(ids=ids, agent_name=agent_name, statuses=statuses, blobs=blobs,
                                     newest_first=True, limit=1)
    return candidates[0] if candidates else None


async def insert_cluster(values: Mapping[str, Any], members: list[Mapping[str, Any]]) -> dict[str, Any]:
    """建一个批次（连同全部成员一次写进去），返回读回的整张单。执行号撞了报 ``SourceClusterDuplicate``。"""
    if not status_move_allowed(None, str(values.get("status") or "")):
        raise SourceClusterStateError(f"source_cluster_illegal_transition:new->{values.get('status')}")
    refs = [str(item["source_ref"]) for item in members]
    ordinals = [int(item["ordinal"]) for item in members]
    if len(set(refs)) != len(refs) or len(set(ordinals)) != len(ordinals):
        raise SourceClusterDuplicate("source_cluster_member_duplicate")
    doc = {key: _doc_value(value) for key, value in values.items()
           if key not in {"id", "created_at", "updated_at"} and value is not None}
    doc["members"] = [{key: _doc_value(value) for key, value in item.items()
                       if key not in {"id", "cluster_id", "created_at", "updated_at"} and value is not None}
                      for item in members]

    async def work(erp):
        try:
            return await erp.insert(DOCTYPE, doc)
        except _operations("LedgerError") as exc:
            if "Duplicate entry" in str(exc) or "DuplicateEntryError" in str(exc):
                raise SourceClusterDuplicate(str(exc)) from exc
            raise

    return await _with_ledger("写不进去", work)


async def save_cluster_where(cluster_id: int, *, when: Callable[[dict[str, Any], dict[str, dict[str, Any]]], bool],
                             values: Mapping[str, Any] | Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
                             member_values_by_id: Mapping[str, Mapping[str, Any]] | None = None,
                             attempts: int = _SAVE_ATTEMPTS) -> dict[str, Any] | None:
    """比对再写一张批次单：读出整张单，``when(批次各栏, {成员号: 成员各栏})`` 为真才改，原生保存整单。

    原状态对不上（``when`` 为假、单不在、成员不在）返回 None；中间被别人改过（修改时间对不上）重读再核，最多
    ``attempts`` 次，还撞就返回 None。``values`` 可以是按读出的各栏算出要改什么的函数（如“代次加一”）。
    成功返回保存后的整张单。"""
    member_changes = dict(member_values_by_id or {})

    async def work(erp):
        for _attempt in range(max(1, attempts)):
            doc = await _get_doc(erp, cluster_id)
            if doc is None:
                return None
            current = cluster_values(doc)
            current_members = {item["id"]: item for item in _doc_members(doc)}
            if any(member_id not in current_members for member_id in member_changes) or not when(
                    current, current_members):
                return None
            changes = values(current) if callable(values) else dict(values or {})
            # 并发落败已在上面 ``when`` 返回空、照旧走“领活丢了”重读；走到这里的才查迁移表（每次重读都再查一遍）。
            after = changes.get("status")
            if after is not None and not status_move_allowed(current["status"], str(after)):
                raise SourceClusterStateError(
                    f"source_cluster_illegal_transition:{cluster_id}:{current['status']}->{after}")
            for key, value in changes.items():
                if key in {"id", "created_at", "updated_at", "members"}:
                    continue
                doc[key] = _doc_value(value)
            for row in doc.get("members") or []:
                for key, value in (member_changes.get(str(row["name"])) or {}).items():
                    if key in {"id", "cluster_id", "created_at", "updated_at"}:
                        continue
                    row[key] = _doc_value(value)
            sent_modified = doc.get("modified")
            try:
                saved = await erp.call("frappe.client.save", doc=doc)
            except _operations("LedgerError"):
                fresh = await _get_doc(erp, cluster_id)
                if fresh is not None and fresh.get("modified") != sent_modified:
                    continue  # 中间有人改过：重读再核
                raise
            if not isinstance(saved, dict) or "name" not in saved:
                return await _get_doc(erp, cluster_id)
            return saved
        return None

    return await _with_ledger("改不了", work)


# ---------------------------------------------------------------- 读单批次账的 ERPNext 版本


_FENCE_FIELDS = ("claim_generation", "claim_token", "status")


class ErpSourceJournal(SourceJournal):
    """同一套领活、存档、覆盖算法（``SourceJournal``），批次存在 ERPNext 读单批次单据上。

    - 原来按行“UPDATE … WHERE 代次、凭据、状态没变”的比对再写，改成读出整张单核这三栏（成员核覆盖状态），
      改完原生保存整单；对不上照旧报“领活丢了”（``source_cluster_claim_lost:<批次号>``）。
    - ``deferred=True``（读单处理一窗）：改动先记着，到这一窗提交时再写 ERPNext（``push``）；
      写不成原样往上抛，下一轮按批次状态接着办。
      新建批次、批量换版本、领推进这几种本来就不和小库同一个事务，当场写。
    - 读单决定在 ERPNext 读单决定单据上（``read_decision_store``），“前一轮失败有没有解决”那两处查法从那里读。
    """

    def __init__(self, sql, *, deferred: bool = False, **kwargs):
        super().__init__(sql, **kwargs)
        self.deferred = deferred
        self._member_keys: dict[int, list[tuple[str, Any]]] = {}

    # -- 读：一律直读 ERPNext，同一会话里读到过的行沿用（和老写法一样，改了还没写回的也看得见）

    def _adopt_cluster(self, values: Mapping[str, Any]):
        return self._row(CLUSTER_TABLE, dict(values))

    def _adopt_doc(self, doc: Mapping[str, Any]):
        row = self._adopt_cluster(cluster_values(doc))
        members = [self._row(MEMBER_TABLE, item) for item in _doc_members(doc)]
        self._member_keys[int(row.id)] = [(MEMBER_TABLE, member.id) for member in members]
        return row

    def forget(self) -> None:
        self._rows.clear()
        self._member_keys.clear()

    async def _fetch(self, cluster_id: int):
        doc = await _with_ledger("读不到", lambda erp: _get_doc(erp, cluster_id))
        return self._adopt_doc(doc) if doc else None

    async def _cluster(self, row_id):
        await self.flush()
        key = (CLUSTER_TABLE, int(row_id))
        if key in self._rows and int(row_id) in self._member_keys:
            return self._rows[key]
        return await self._fetch(int(row_id))

    async def _members(self, cluster_id):
        await self.flush()
        if int(cluster_id) not in self._member_keys and await self._fetch(int(cluster_id)) is None:
            return []
        rows = [self._rows[key] for key in self._member_keys[int(cluster_id)]]
        return sorted(rows, key=lambda item: item.ordinal)

    async def _list(self, *, order_by: str = "name asc", limit: int | None = None, **conditions):
        await self.flush()
        filters = _cluster_filters(**conditions)
        if filters is None:
            return []
        rows = await _with_ledger("读不到", lambda erp: _list_rows(
            erp, filters, fields=_fields(BLOB_FIELDS), order_by=order_by, limit=limit))
        return [self._adopt_cluster(cluster_values(row)) for row in rows]

    async def _cluster_by_execution_key(self, execution_key):
        rows = await self._list(execution_key=execution_key)
        return rows[0] if rows else None

    async def _reusable_prior_clusters(self, *, agent_name, manifest_hash, exclude_id):
        return await self._list(agent_name=agent_name, manifest_hash=manifest_hash, has_result=True,
                                exclude_id=exclude_id, order_by="creation desc, name desc", limit=100)

    async def _clusters_in_status(self, statuses, *, agent_name=None):
        return await self._list(statuses=statuses, agent_name=agent_name)

    async def _promotion_candidate(self, *, agent_name, business_date, now):
        rows = await self._list(agent_name=agent_name, statuses=("awaiting_owner_apply", "promotion_running"),
                                business_date=business_date, order_by="creation asc, name asc")
        due = [row for row in rows if _promotion_due(vars(row), now)]
        return due[0] if due else None

    async def _claim_promotion(self, *, row, prior_status, token, lease, now):
        saved = await save_cluster_where(
            int(row.id), when=lambda current, _members: current["status"] == prior_status and _promotion_due(
                current, now), values={"status": "promotion_running", "claim_token": token, "lease_expires_at": lease,
                                       "started_at": now, "completed_at": None, "next_retry_at": None},
            attempts=1)
        if saved is None:
            return False
        self._rows.pop((CLUSTER_TABLE, int(row.id)), None)
        self.updated_cluster_ids.add(int(row.id))
        return True

    async def _review_pending_members(self, refs):
        found = await list_members(source_refs=refs, coverage_statuses=["review_pending"])
        return [self._row(MEMBER_TABLE, {key: getattr(item, key) for key in _MEMBER_RECORD_FIELDS}) for item in found]

    async def _update_where(self, rows, *, when, values) -> int:
        """批量改（原来一条 UPDATE … WHERE）：每张单读出来按同一个条件再核一遍，满足才改。"""
        count = 0
        for row in rows:
            saved = await save_cluster_where(int(row.id), when=lambda current, _members: when(current),
                                             values=values)
            if saved is None:
                continue
            count += 1
            self.updated_cluster_ids.add(int(row.id))
            self._rows.pop((CLUSTER_TABLE, int(row.id)), None)
            self._member_keys.pop(int(row.id), None)
        return count

    async def _supersede_same_manifest(self, *, agent_name, manifest_hash, execution_key, error, now):
        active = {"pending", "retry_pending", "running"}
        rows = await self._list(agent_name=agent_name, manifest_hash=manifest_hash, statuses=active)
        return await self._update_where(
            [row for row in rows if row.execution_key != execution_key],
            when=lambda current: (current["agent_name"] == agent_name and current["manifest_hash"] == manifest_hash
                                  and current["execution_key"] != execution_key and current["status"] in active),
            values=_superseded_values(error, now))

    async def _sweep_stale_clusters(self, *, agent_name, release, runtime, inference, visual, deterministic,
                                    error, now):
        active = {"pending", "retry_pending", "running"}
        inference = set(inference)

        def same(current):
            return (current["inference_fingerprint"] in inference and current["visual_fingerprint"] == visual
                    and current["deterministic_fingerprint"] == deterministic)

        def live(current):
            return current["agent_name"] == agent_name and current["status"] in active

        rows = await self._list(agent_name=agent_name, statuses=active)
        takeover = await self._update_where(
            [row for row in rows if row.code_version != release and same(vars(row))],
            when=lambda current: live(current) and current["code_version"] != release and same(current),
            values=lambda current: {"code_version": release, "runtime_fingerprint": runtime,
                                    "claim_generation": int(current["claim_generation"] or 0) + 1,
                                    "status": "pending", "claim_token": None, "lease_expires_at": None,
                                    "next_retry_at": None, "started_at": None})
        superseded = await self._update_where(
            [row for row in rows if not same(vars(row))],
            when=lambda current: live(current) and not same(current),
            values=_superseded_values(error, now))
        return takeover, superseded

    async def _decision_rows(self, decision_ids):
        from .read_decision_store import get_decisions

        return await get_decisions(decision_ids, blobs=())

    async def _has_resolved_successor(self, row):
        from .read_decision_store import latest_decision

        # 老写法 ``id > 那张``：按建单时刻晚于那张。
        return await latest_decision(source_key=row["source_key"], record_type=row["record_type"],
                                     created_after=row["created_at"], states=("consumed", "human_overridden"),
                                     blobs=()) is not None

    # -- 写

    async def _insert_cluster(self, *, members, **values):
        nullable = ("result_json", "failure_category", "error_fingerprint", "last_error", "next_retry_at",
                    "claim_token", "lease_expires_at", "started_at", "completed_at")
        values = {**dict.fromkeys(nullable), **values}
        try:
            doc = await insert_cluster(values, members)
        except SourceClusterDuplicate as exc:
            raise SourceClusterStateError(f"source_cluster_claim_lost:{values['execution_key']}") from exc
        if not isinstance(doc, dict) or doc.get("name") in (None, ""):
            raise SourceClusterStoreUnavailable("ERPNext 读单批次建了但读不回单号")
        if not doc.get("members"):
            doc = await _with_ledger("读不到", lambda erp: _get_doc(erp, int(doc["name"])))
        row = self._adopt_doc(doc)
        self.updated_cluster_ids.add(int(row.id))
        return row

    async def flush(self):
        if self.sql is not None:
            await self.sql.flush()
        if not self.deferred:
            await self.push()

    async def push(self) -> None:
        """把这一会话改过的批次（和成员）写回 ERPNext：每张单比对再写；原状态变了报“领活丢了”。"""
        groups: dict[int, tuple[Any, list[Any]]] = {}
        for (table, _key), row in list(self._rows.items()):
            if not _changes(row):
                continue
            if table == CLUSTER_TABLE:
                cluster_id = int(row.id)
                groups[cluster_id] = (row, groups.get(cluster_id, (None, []))[1])
            else:
                cluster_id = int(row.cluster_id)
                current, members = groups.get(cluster_id, (None, []))
                groups[cluster_id] = (current, [*members, row])
        for cluster_id, (cluster_row, member_rows) in sorted(groups.items()):
            cluster_changes = _changes(cluster_row) if cluster_row is not None else {}
            member_changes = {str(member.id): _changes(member) for member in member_rows}

            def when(current, current_members, cluster_row=cluster_row, member_rows=member_rows,
                     cluster_changes=cluster_changes):
                if cluster_changes and any(current[key] != cluster_row._original.get(key) for key in _FENCE_FIELDS):
                    return False
                return all(current_members[str(member.id)]["coverage_status"]
                           == member._original.get("coverage_status") for member in member_rows)

            saved = await save_cluster_where(cluster_id, when=when, values=cluster_changes,
                                             member_values_by_id=member_changes)
            if saved is None:
                raise SourceClusterStateError(f"source_cluster_claim_lost:{cluster_id}")
            stamp = utc_value(saved.get("modified"))
            if cluster_row is not None:
                cluster_row.updated_at = stamp
                cluster_row._original.update({key: getattr(cluster_row, key) for key in vars(cluster_row)
                                              if not key.startswith("_")})
                self.updated_cluster_ids.add(cluster_id)
            for member in member_rows:
                member.updated_at = stamp
                member._original.update({key: getattr(member, key) for key in vars(member) if not key.startswith("_")})
                self.updated_member_ids.add(member.id)


def _changes(row) -> dict[str, Any]:
    return {key: value for key, value in vars(row).items()
            if not key.startswith("_") and key not in {"id", "created_at", "updated_at"}
            and row._original.get(key) != value}


def _promotion_due(current: Mapping[str, Any], now: datetime) -> bool:
    """原来那句“下次重试时刻没到不领；推进中的租约没到期不领”。"""
    retry_at, lease = current.get("next_retry_at"), current.get("lease_expires_at")
    return ((retry_at is None or retry_at <= now)
            and (current.get("status") == "awaiting_owner_apply" or lease is None or lease <= now))


def _superseded_values(error: str, now: datetime) -> dict[str, Any]:
    return {"status": "superseded", "retryable": False, "failure_category": "superseded_by_component_fingerprint",
            "last_error": error, "claim_token": None, "lease_expires_at": None, "next_retry_at": None,
            "completed_at": now}


__all__ = [
    "BLOB_FIELDS", "DOCTYPE", "MEMBER_DOCTYPE", "ErpSourceJournal", "SourceClusterDuplicate",
    "SourceClusterMemberRecord", "SourceClusterRecord", "SourceClusterStoreUnavailable",
    "cluster_values",
    "get_cluster", "get_clusters", "insert_cluster", "latest_cluster_for_source", "list_clusters", "list_members",
    "member_values", "save_cluster_where", "site_text", "source_history", "status_move_allowed", "utc_value",
]
