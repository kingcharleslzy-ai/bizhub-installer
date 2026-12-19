"""业务会话（AsyncSession）里用通用主数据的入口：查找、认名、记住认名、预览解析、
待确认名称的确认与驳回、补角色、新建主体，以及跑通用读写的通道。

规则一律取本企业已装的那份（``installed_master_data_policy``），没有企业交规则时用通用默认。

主档在 ERPNext（全量历史站）：读的每一问经取数口按条件问 ERPNext，写收成原生动作一次交 ERPNext 再按名回读；
老库文件不打开、一行不写。没接 ERPNext 或不是全量历史站的部署读写主档一律报错停下（演示包走自己的老表读法）。
"""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, ClassVar, Mapping, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import RuntimeRegistryError, get_runtime_registry
from backend.architecture.runtime_startup import declared_profile_id
from backend.kernel.runtime.public import EditRowReader, canonical_decimal_text, is_preview_only
from . import commands, lookup, matching, resolution, writes
from .erpnext_commands import _WRITER, NativeMasterWriter, readback_targets, verify_readback
from .erpnext_source import ErpnextNativeSource, NoMasterTables
from .installed import installed_master_data_policy
from .public import MasterDataError
from .source import _ERP_SOURCE, master_source

T = TypeVar("T")


def _site_capability(symbol: str):
    """全量历史站的判站能力；没装 ERPNext 运维模块的部署（演示、通用包）回 None。"""
    if not declared_profile_id():
        return None
    try:
        return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)
    except RuntimeRegistryError as exc:
        if exc.code != "capability_unavailable":
            raise
        return None


@asynccontextmanager
async def _full_history_erp(symbol: str) -> AsyncIterator[Any]:
    """借出全量历史站的 ERPNext 客户端（``symbol`` 是读或写的判站法）；不是全量历史站一律报错停下。"""
    capability = _site_capability(symbol)
    if capability is None:
        raise MasterDataError("master_data_erpnext_required", "主档在 ERPNext：这个部署没装 ERPNext 运维模块，读写不了主档")
    async with capability() as erp:
        if erp is None:
            raise MasterDataError("master_data_erpnext_required",
                                  "主档在 ERPNext：没配 ERPNext，或库存设置“原生库存账起点”没设（不是全量历史站）")
        yield erp


async def run_standard_write(db: AsyncSession, work: Callable[[Any], T]) -> T:
    """跑一段通用主数据写入（严格判站，读不到开关就停），见 ``_write_natively``，老库一行不写。"""

    async with _full_history_erp("full_history_writer") as erp:
        return await _write_natively(db, erp, work)


async def _write_natively(db: AsyncSession, erp: Any, work: Callable[[Any], T]) -> T:
    """主档写入（拆主档桥第 2 步，所有者 11-27 批）：

    1. 工作线程里跑这段写法：查现状经取数口按条件问 ERPNext，到写的那一步交原生写口（``erpnext_commands``）收成
       原生动作；直接写 SQL 查主档、写任何表一律拒（漏改的地方大声报错，不会悄悄写错）；
    2. 没有动作就是零写入；预演（只预览）时 ERPNext 照做一遍核对、整体回滚；
    3. 否则一次交扩展包主档写口（要么全成要么全不成），再只按名回读这一批动到的那几张档，逐条核对。"""

    from backend.kernel.runtime.public import is_preview_only

    policy = installed_master_data_policy()
    source = ErpnextNativeSource(erp, policy, asyncio.get_running_loop())
    writer = NativeMasterWriter(source, policy)

    def run() -> T:
        connection = NoMasterTables()
        tokens = (_ERP_SOURCE.set(source), _WRITER.set(writer))
        try:
            return work(connection)
        finally:
            _WRITER.reset(tokens[1])
            _ERP_SOURCE.reset(tokens[0])
            connection.close()

    result = await asyncio.to_thread(run)
    if not writer.actions:
        return result
    if is_preview_only():
        await erp.apply(writer.actions, preview=True)
        return result
    response = await erp.apply(writer.actions)
    # 主档刚改过：本进程下一个业务入口重读规格、叫法等词表，不等刷新间隔。
    from backend.kernel.runtime.public import mark_published_snapshots_stale

    mark_published_snapshots_stale()
    checks = readback_targets(writer.actions, response.get("created") or {})

    async def fetch(doctype: str, name: str) -> Any:
        try:
            return await erp.get(doctype, name, live=True)
        except RuntimeError as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise

    docs = await asyncio.gather(*(fetch(doctype, name) for doctype, name in checks))
    if drift := verify_readback(checks, dict(zip(checks, docs, strict=True))):
        raise MasterDataError("master_data_erpnext_readback_drift", "、".join(drift[:10]), committed=True)
    return result


async def merge_unit_into(db: AsyncSession, *, unit_id: int, target: str, reviewer: str, note: str) -> dict[str, Any]:
    """单位合并或挪身份：把主档单位 ``unit_id`` 所在的原生单位并进原生单位 ``target``（见 ``erpnext_unit_merge``）。

    单位就是 ERPNext 原生单位；预演（只预览）时 ERPNext 只算不存。"""

    from .erpnext_unit_merge import merge_unit

    async with _full_history_erp("full_history_writer") as erp:
        return await merge_unit(erp, unit_id=int(unit_id), target_name=target, note=f"{note}（{reviewer}）",
                                preview=is_preview_only())


_ENTITY_TABLES = {"party": "business_parties", "product": "products", "unit": "measurement_units",
                  "spec": "product_specs", "material": "material_items"}


async def entity_record(db: AsyncSession, domain: str, entity_id: int) -> Any:
    """写后从原生档回读，保留更正和单据约定的返回字段。"""

    table = _ENTITY_TABLES[domain]
    previewed = (_PREVIEWED_ROWS.get() or {}).get((table, int(entity_id)))
    if previewed is not None and is_preview_only():
        return SimpleNamespace(**dict(previewed))
    row = await run_standard_read(
        db, lambda connection: master_source(connection).standard_resource(table, int(entity_id)))
    return None if row is None else SimpleNamespace(**dict(row))


async def record_governance(db: AsyncSession, **fields: Any) -> str:
    """留一条主数据处理记录（字段见通用 ``writes.record_governance_action``）。"""

    return await run_standard_write(db, lambda connection: writes.record_governance_action(connection, **fields))


async def run_standard_read(db: AsyncSession | None, work: Callable[[Any], T]) -> T:
    """只读地跑一段通用主数据查找：每一问都经取数口直接按条件问 ERPNext（``erpnext_source``，不整份取主档拼内存库），
    这段程序要直接写 SQL 的一律拒绝、改走取数口。"""

    async with _full_history_erp("full_history_reader") as erp:
        source = ErpnextNativeSource(erp, installed_master_data_policy(), asyncio.get_running_loop())
        connection = NoMasterTables()

        def run() -> T:
            token = _ERP_SOURCE.set(source)
            try:
                return work(connection)
            finally:
                _ERP_SOURCE.reset(token)
                connection.close()

        # 通用认名规则是同步的：放到工作线程里跑，它每问一次主档都交回本事件循环去问 ERPNext（见 erpnext_source）。
        return await asyncio.to_thread(run)


def is_safe_unique_party_containment_candidate(raw_text: str, candidate: dict[str, Any]) -> bool:
    """只认有方向、有意义的往来方名称包含（规则见通用 ``lookup.safe_containment``）。"""

    return lookup.safe_containment(installed_master_data_policy(), raw_text, candidate)


async def search_master_data(
    db: AsyncSession,
    *,
    domain: str,
    raw_text: str,
    role: str = "",
    source_scope: str = "",
    identity_values: list[str] | None = None,
    limit: int = 10,
    any_scope: bool = False,
) -> dict[str, Any]:
    return await run_standard_read(
        db,
        lambda connection: lookup.search(
            connection, domain=domain, raw_text=raw_text, role=role, source_scope=source_scope,
            identity_values=identity_values, limit=limit, policy=installed_master_data_policy(), any_scope=any_scope,
        ),
    )


async def resolve(
    db: AsyncSession,
    domain: str,
    text: Any,
    *,
    role: str | Any = None,
    context: Mapping[str, Any] | None = None,
) -> lookup.Resolution:
    """这个写法指的是哪个正式对象：唯一入口，规则见通用 ``lookup.resolve``。不写库。"""

    return await run_standard_read(
        db,
        lambda connection: lookup.resolve(
            connection, domain, text, role=role, context=context, policy=installed_master_data_policy()),
    )


async def party_roles_for_wording(db: AsyncSession, text: Any) -> frozenset[str]:
    """All roles of the one party a wording names; empty when not unique."""

    if not str(text or "").strip():
        return frozenset()
    resolution = await resolve(db, "party", text)
    return frozenset(resolution.roles) if resolution.resolved else frozenset()


async def unique_party_label_with_role(db: AsyncSession, role_key: str) -> str | None:
    """Canonical name of the single active party holding ``role_key``, if unique."""

    labels = await run_standard_read(db, lambda connection: [
        row[0] for row in master_source(connection).active_party_labels_with_role(role_key)
    ])
    return str(labels[0]) if len(set(labels)) == 1 else None


async def party_formal_names_with_role(db: AsyncSession, role_key: str) -> list[str]:
    """Canonical names of every active party holding ``role_key``.

    Read-only counterpart of :func:`unique_party_label_with_role` for callers
    that match stored formal wordings against a role's whole population;
    names come from the formal party rows only, never from the alias tables.
    """

    labels = await run_standard_read(db, lambda connection: [
        row[0] for row in master_source(connection).active_party_labels_with_role(str(role_key or "").strip())
    ])
    return sorted({str(label).strip() for label in labels if str(label).strip()})


def _camel_identity(decision: Mapping[str, Any]) -> dict[str, Any]:
    names = {"party_id": "partyId", "normalized_alias": "normalizedAlias", "alias_id": "aliasId"}
    return {names.get(key, key): value for key, value in decision.items()}


async def remember_resolutions(
    db: AsyncSession,
    entries: list[Mapping[str, Any]] | None,
    *,
    source_ref: str,
    reviewer: str = "master_data_resolver",
) -> list[dict[str, Any]]:
    """Remember near-name resolutions as confirmed party aliases.

    Call inside the transaction of the business write that used them, after
    that write succeeded.  Each wording goes through the formal party alias
    identity Owner in its own savepoint, so a collision only skips that alias.
    Evidence carries ``origin=auto_fuzzy_unique`` for bulk withdrawal.
    """

    outcomes = await run_standard_write(
        db,
        lambda connection: resolution.remember_resolutions(
            connection, entries, source_ref=source_ref, reviewer=reviewer, policy=installed_master_data_policy(),
        ),
    )
    return [_camel_identity(item) for item in outcomes]


async def preview_resolution(
    db: AsyncSession,
    *,
    domain: str,
    raw_text: str,
    selected_canonical_ref: str | None,
    confidence: float | None,
    resolution_method: str,
    strong_anchors: list[dict[str, Any]],
    evidence_refs: list[str],
    ambiguity_reasons: list[str],
    source_kind: str,
    source_id: int | None,
    source_key: str,
    source_scope: str,
    business_role: str,
    agent_name: str,
    identity_values: list[str] | None = None,
    decision_id: int | None = None,
    server_verified_anchor_types: set[str] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """服务端核对 Agent 的选择并留解析记录（规则见通用 ``resolution.preview_resolution``）。"""

    result = await run_standard_write(
        db,
        lambda connection: resolution.preview_resolution(
            connection, domain=domain, raw_text=raw_text, selected_canonical_ref=selected_canonical_ref,
            confidence=confidence, resolution_method=resolution_method, strong_anchors=strong_anchors,
            evidence_refs=evidence_refs, ambiguity_reasons=ambiguity_reasons, source_kind=source_kind,
            source_id=source_id, source_key=source_key, source_scope=source_scope, business_role=business_role,
            agent_name=agent_name, identity_values=identity_values, decision_id=decision_id,
            server_verified_anchor_types=server_verified_anchor_types, policy=installed_master_data_policy(),
        ),
    )
    if commit:
        await db.commit()
    return result


def _stored_time(value: Any) -> Any:
    # 裸连接读出的时间是库里的文字；对外和按对象读出时一样给时间值。
    return datetime.fromisoformat(value) if isinstance(value, str) and value else value


def _candidate_view(payload: dict[str, Any]) -> dict[str, Any]:
    return {**payload, "reviewedAt": _stored_time(payload["reviewedAt"]), "createdAt": _stored_time(payload["createdAt"])}


def _require_candidate_status(status: str) -> None:
    if status not in resolution.ALIAS_CANDIDATE_STATUSES:
        raise ValueError("invalid alias candidate status")


async def count_alias_candidates(db: AsyncSession, *, status: str = "candidate", domain: str | None = None) -> int:
    """同一状态（默认待确认）下的待确认名称总数，不受列表条数上限影响。"""

    _require_candidate_status(status)
    return await run_standard_read(
        db, lambda connection: master_source(connection).alias_candidate_count(status, domain),
    )


async def list_alias_candidates(
    db: AsyncSession, *, status: str = "candidate", domain: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    _require_candidate_status(status)
    rows = await run_standard_read(
        db, lambda connection: resolution.list_alias_candidates(connection, status=status, domain=domain, limit=limit))
    return [_candidate_view(row) for row in rows]


async def alias_candidate_review(db: AsyncSession, ref: str) -> dict[str, Any] | None:
    """一条待确认名称现在办到哪了（更正入口按它预览、回读）：写法、种类、建议主档、办理结果（空＝还没办，
    确认／驳回），确认了的话叫法现在挂在哪一家。``ref`` 是待确认名称编号，也可以给它的待办单号。"""

    ref = str(ref or "").strip()

    def read(connection) -> dict[str, Any] | None:
        rows = master_source(connection)._candidate_rows()
        # 编号、待办单号都认；搬迁带过来的那批，老库里的待确认名称编号记在待办键的末尾（…:alias_candidate_pending:170）。
        row = next((item for item in rows if str(item["id"]) == ref or item["_todo"]["name"] == ref
                    or str(item["_todo"].get("bizhub_todo_key") or "").endswith(f":alias_candidate_pending:{ref}")),
                   None)
        if row is None:
            return None
        row = dict(row)
        todo = row.pop("_todo", None)
        if todo is not None:
            text = str(todo.get("description") or "")
            decision = ("" if todo.get("status") == "Open" else "确认" if "已确认，登记成叫法" in text
                        else "撤回" if resolution.WITHDRAWN_NOTE in text else "驳回")
        else:
            decision = {"confirmed": "确认", "rejected": "驳回", "deprecated": "撤回"}.get(row["status"], "")
        suggested = row.get("suggested_entity_id")
        target = f"{row['domain']}:{suggested}" if row.get("domain") and suggested is not None else ""
        if decision in ("确认", "撤回") and todo is not None and (
                named := re.search(r"(?:登记成叫法|不是驳回）)（([a-z_]+):(\d+)）", text)):
            row["domain"], target = named.group(1), f"{named.group(1)}:{named.group(2)}"
        elif decision == "确认" and row.get("domain"):
            found = lookup.resolve(connection, row["domain"], row["raw_text"], policy=installed_master_data_policy())
            target = f"{row['domain']}:{found.entity_id}" if found.entity_id is not None else target
        return {"candidate_id": str(row["id"]), "raw_text": row["raw_text"], "domain": row["domain"],
                "suggested": target if decision != "确认" else (f"{row['domain']}:{suggested}" if suggested else ""),
                "suggested_name": row.get("suggested_canonical_name") or "", "source_key": row.get("source_key") or "",
                "decision": decision, "target": target, "todo": (todo or {}).get("name") or ""}

    return await run_standard_read(db, read)


async def read_alias_candidate_fact(db: AsyncSession, *, ref: str) -> dict[str, Any]:
    """业务事实“一条待确认名称的详情”：值班台按待办单号或编号查写法、建议主档、来源和办到哪了。
    回的是业务事实查询口读的那几样（状态、条件、行、来源、说明）；主数据只依赖内核，不引平台的拼装。"""
    state = await alias_candidate_review(db, ref)
    return {"status": "ok" if state else "empty", "tool": "master_data_alias_candidate",
            "params": {"ref": str(ref or "").strip()}, "summary": {}, "rows": [state] if state else [],
            "sources": ["ERPNext ToDo"],
            "message": None if state else "没有这条待确认名称（待办单号、编号、老编号都没对上）"}


async def _full_site_candidate(db: AsyncSession, work: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
    """待确认名称是原生待办，按编号确认＝给建议主档记叫法＋关待办，驳回＝关待办（一个请求办完）。"""
    try:
        return _candidate_view(await run_standard_write(db, work))
    except MasterDataError as exc:
        if exc.code == "master_data_candidate_missing":
            raise LookupError("alias candidate not found") from exc
        raise ValueError(str(exc)) from exc


def _entity_ref(value: str | None) -> tuple[str, int] | None:
    """``party:21`` 这类正式对象引用 → （种类、编号）；空就是用建议主档。"""
    domain, _, raw = str(value or "").strip().partition(":")
    if not domain:
        return None
    if not raw.isdigit():
        raise ValueError("要挂的主档写成 种类:编号，如 party:21")
    return domain, int(raw)


async def confirm_alias_candidate(
    db: AsyncSession, *, candidate_id: int, reviewer: str, review_note: str = "", entity_ref: str | None = None,
) -> dict[str, Any]:
    entity = _entity_ref(entity_ref)
    return await _full_site_candidate(db, lambda connection: resolution.confirm_alias_candidate(
        connection, candidate_id=int(candidate_id), reviewer=reviewer, review_note=review_note,
        policy=installed_master_data_policy(), entity=entity))


async def withdraw_alias_candidate(
    db: AsyncSession, *, candidate_id: int, entity_ref: str, reviewer: str, review_note: str
) -> dict[str, Any]:
    """撤回一条过期的待确认名称（写法已是 ``entity_ref`` 那个主档的正式名称）。"""
    entity = _entity_ref(entity_ref)
    if entity is None:
        raise ValueError("撤回要给 target（种类:编号），写法就是它的正式名称")
    return await _full_site_candidate(db, lambda connection: resolution.withdraw_alias_candidate(
        connection, candidate_id=int(candidate_id), entity=entity, reviewer=reviewer, review_note=review_note,
        policy=installed_master_data_policy()))


async def reject_alias_candidate(
    db: AsyncSession, *, candidate_id: int, reviewer: str, review_note: str
) -> dict[str, Any]:
    return await _full_site_candidate(db, lambda connection: resolution.reject_alias_candidate(
        connection, candidate_id=int(candidate_id), reviewer=reviewer, review_note=review_note))


async def ensure_party_role(
    db: AsyncSession,
    *,
    party_id: int,
    role_key: str,
    reason: str,
    actor: str,
    governance: Mapping[str, Any] | None = None,
) -> bool:
    """The one physical writer of a ``business_party_roles`` row.

    An already-present ``(party_id, role_key)`` writes nothing and returns
    ``False``; a new role is added inside the caller's transaction and the
    call returns ``True``.  Callers keep validating ``role_key`` against
    their own reviewed role constants before calling.  Pass ``governance``
    (``module_key``/``source_kind``/``source_field`` plus
    ``projection_before``/``projection_after`` mappings) to also record the
    ``MasterDataGovernanceAction`` decision trail in the sales-policy write
    style; without it only the role row is written.
    """

    party_id = int(party_id)
    role_key = str(role_key or "").strip()
    if not role_key:
        raise ValueError("party role key is required")
    source = dict(governance or {})
    projection_before = source.pop("projection_before", {})
    projection_after = source.pop("projection_after", {})

    def work(connection) -> bool:
        if governance and writes.entity_row(connection, "party", party_id) is None:
            raise ValueError("party role target party does not exist")
        if not writes.ensure_role(connection, party_id=party_id, role_key=role_key):
            return False
        if governance:
            party = writes.entity_row(connection, "party", party_id)
            writes.record_governance_action(
                connection,
                domain="party",
                entity_id=party_id,
                label=party["canonical_name"],
                raw_text=party["canonical_name"],
                module_key=str(source.get("module_key") or "master_data"),
                source_kind=str(source.get("source_kind") or "business_party_roles"),
                source_field=str(source.get("source_field") or role_key),
                before=projection_before,
                after=projection_after,
                reviewer=str(actor or "management"),
                review_note=str(reason or ""),
            )
        return True

    return await run_standard_write(db, work)


STAGED_ENTITY_DOMAINS = frozenset({"party", "product", "unit", "material"})


def _camel(column: str) -> str:
    head, *rest = column.split("_")
    return head + "".join(part.title() for part in rest)


async def stage_entity(
    db: AsyncSession, *, domain: str, canonical_name: str, attributes: Mapping[str, Any] | None, reviewer: str,
    review_note: str = "",
) -> tuple[int, bool]:
    """在调用方的事务里新建一个往来方、产品、单位或物料，不提交。

    返回 ``(编号, 是否新建)``：同名、在用且角色（产品、单位、物料是各项属性）一致的已有主体直接返回它的
    编号，什么都不写；新建成功留一条主数据处理记录。``attributes`` 用页面的写法：往来方
    ``roles`` / ``businessRole``（都没给按客户）、``legalName``、``identifiers``（已归一的号码，只用来查重）；产品 ``productFamily``
    和已装规则声明的扩展列（列名的驼峰写法）；单位 ``canonicalCode``（没给用名称）、``dimension``、
    ``factorToBase``；物料 ``defaultUnit``、``defaultUnitId``。
    """

    domain = str(domain or "").strip().casefold()
    name = str(canonical_name or "").strip()
    attrs = dict(attributes or {})
    policy = installed_master_data_policy()
    if domain == "material":
        if not name:
            raise ValueError("canonical name is required")
        unit_id = attrs.get("defaultUnitId")
        default_unit = str(attrs.get("defaultUnit") or "").strip()

        def create_material(connection) -> tuple[int, bool, dict[str, Any] | None]:
            source = master_source(connection)
            names = source.canonical_names("material_items")
            wanted = matching.normalize_identity(name)
            if any(matching.normalize_identity(item) == wanted for item in names):
                same = min((row for row in source.materials() if row["canonical_name"] == name),
                           key=lambda row: int(row["id"]), default=None)
                if same is not None and same["is_active"] and (
                        not default_unit or same["default_unit"] == default_unit):
                    return int(same["id"]), False, None
                raise ValueError("formal master-data entity already exists")
            if unit_id is not None:
                writes.require_active(connection, "unit", int(unit_id))
            native = writes.required_writer()
            stock_uom = native.unit_name(unit_id, default_unit)
            entity_id = native.create_material(canonical_name=name, default_unit=default_unit, default_unit_id=unit_id)
            writes.record_governance_action(
                connection, domain="material", entity_id=entity_id, label=name, raw_text=name,
                source_kind="master_data_catalog", source_field="create_entity", before={},
                after={"canonical_name": name, "default_unit": stock_uom},
                reviewer=reviewer, review_note=str(review_note or ""),
            )
            group, _tree = policy.erpnext_item_group(name, stock_uom)
            return int(entity_id), True, {
                "id": int(entity_id), "canonical_name": name, "default_unit": stock_uom,
                "default_unit_id": int(unit_id) if unit_id not in (None, "") else None,
                "category": group or "", "is_active": 1,
            }

        try:
            entity_id, created, previewed = await run_standard_write(db, create_material)
        except MasterDataError as exc:
            raise ValueError(str(exc)) from exc
        if created and previewed is not None:
            remember_previewed_row("material_items", entity_id, previewed)
        return entity_id, created

    values: dict[str, Any] = {"domain": domain, "canonical_name": name}
    if domain == "party":
        values["roles"] = attrs.get("roles") or [attrs.get("businessRole") or "customer"]
        values["legal_name"] = str(attrs.get("legalName") or "").strip()
        values["identity_values"] = [
            item.get("normalizedValue") for item in attrs.get("identifiers") or [] if isinstance(item, Mapping)]
    elif domain == "product":
        values["product_family"] = str(attrs.get("productFamily") or "")
        values["extensions"] = {column: str(attrs.get(_camel(column)) or "")
                                for column in policy.extension_columns.get("products", ())}
    elif domain == "unit":
        values["code"] = str(attrs.get("canonicalCode") or name).strip()
        values["dimension"] = str(attrs.get("dimension") or "").strip()
        if attrs.get("factorToBase") is not None:
            values["factor_to_base"] = canonical_decimal_text(Decimal(str(attrs["factorToBase"])))
    change = commands.MasterDataChange("create_entity", values, reviewer=reviewer, review_note=str(review_note or ""))

    def work(connection) -> dict[str, Any]:
        preview = commands.preview_change_in_transaction(connection, change, policy=policy)
        return commands.apply_change_in_transaction(connection, preview, policy=policy)

    try:
        result = await run_standard_write(db, work)
    except MasterDataError as exc:
        raise ValueError(str(exc)) from exc
    return int(result["readback"]["entity_id"]), result["disposition"] == "applied"


# 预演新建时外部账本只算不存：负责方把“建出来会是什么样”记在这里，同一次预演里的回读认它（同销售收款的预演回读）。
_PREVIEWED_ROWS: ContextVar[dict[tuple[str, int], dict[str, Any]] | None] = ContextVar("master_data_previewed_rows", default=None)


def remember_previewed_row(table: str, row_id: int, values: Mapping[str, Any]) -> None:
    if is_preview_only():
        _PREVIEWED_ROWS.set({**(_PREVIEWED_ROWS.get() or {}), (table, int(row_id)): dict(values)})


@dataclass(frozen=True)
class SourceRowReader(EditRowReader):
    """统一更正入口读主档的一行：跟主数据负责方同一个取数口（全量历史站是 ERPNext 原生档，编号也是那边的），
    读写两头是同一份。``getter`` 空着按表读主档（往来方、产品、物料）；写法、联系人、号码给取数口按编号读的那一问。
    ``external_ledger``：这类行的负责方一次就写进 ERPNext，写后回读对不上时撤不回（统一更正入口照实说）。"""

    model: type | None = None
    getter: str = ""
    table_name: str | None = field(default=None, kw_only=True)
    header_name: str | None = field(default=None, kw_only=True)
    field_kinds: Mapping[str, str] = field(default_factory=dict, kw_only=True)
    external_ledger: ClassVar[bool] = True

    @property
    def table(self) -> str:
        return self.table_name or super().table

    @property
    def header_model(self) -> str:
        return self.header_name or super().header_model

    def field_kind(self, name: str) -> str:
        if self.model is not None:
            return super().field_kind(name)
        if name not in self.field_kinds:
            raise ValueError(f"editable_row_column_missing:{self.table}.{name}")
        return self.field_kinds[name]

    async def __call__(self, db: Any, row_id: int, *, fresh: bool = False) -> dict[str, Any] | None:
        previewed = (_PREVIEWED_ROWS.get() or {}).get((self.table, int(row_id)))
        if previewed is not None and is_preview_only():
            return dict(previewed)

        def read(connection) -> dict[str, Any] | None:
            source = master_source(connection)
            return getattr(source, self.getter)(int(row_id)) if self.getter else source.entity(self.table, int(row_id))

        values = await run_standard_read(db, read)
        if values is not None and self.read_values is not None:
            values = {**values, **await self.read_values(db, values)}
        return values


__all__ = [
    "SourceRowReader",
    "remember_previewed_row",
    "STAGED_ENTITY_DOMAINS",
    "entity_record",
    "confirm_alias_candidate",
    "count_alias_candidates",
    "alias_candidate_review",
    "ensure_party_role",
    "is_safe_unique_party_containment_candidate",
    "merge_unit_into",
    "list_alias_candidates",
    "party_formal_names_with_role",
    "party_roles_for_wording",
    "preview_resolution",
    "record_governance",
    "read_alias_candidate_fact",
    "reject_alias_candidate",
    "remember_resolutions",
    "resolve",
    "run_standard_read",
    "run_standard_write",
    "search_master_data",
    "stage_entity",
    "unique_party_label_with_role",
    "withdraw_alias_candidate",
]
