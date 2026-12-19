"""通用主数据入口登记的更正数据集：物料（新建）、计量单位（改、停用、新增）、待确认名称（确认、驳回、撤回），
往来方的写法（改指、作废）、联系人、号码（改、停用）。

写法、联系人、号码这一行按负责方同一个取数口读（ERPNext 原生档，编号是那边的），
写也交同一个负责方，读写两头是同一份。

计量单位、物料品目是通用主数据（不分企业）：统一更正入口和页面都按这一份登记，
全部交通用主数据负责方（``backend.modules.master_data``）——新增走 ``stage_entity``（同名在用且属性一致的零写入，
冲突拒收），改走 ``update_entity``，停用走 ``deprecate_entity``，每次都留主数据处理记录。
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import is_preview_only
from backend.modules.master_data.public import (
    MasterDataError,
    alias_candidate_review,
    confirm_alias_candidate,
    reject_alias_candidate,
    remember_previewed_row,
    commands,
    installed_master_data_policy,
    SourceRowReader,
    master_source,
    merge_unit_into,
    normalize_identity,
    run_standard_read,
    run_standard_write,
    stage_entity,
    withdraw_alias_candidate,
    writes,
)
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec, EditDatasetContribution

_FIELDS = frozenset({"display_name", "dimension", "factor_to_base"})
_MERGE_FIELD = "merge_into"
_LABELS = {"display_name": "名称", "dimension": "量纲", "factor_to_base": "换算系数", "canonical_code": "代码",
           "status": "状态", _MERGE_FIELD: "并进单位"}


async def _edit_unit(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    unknown = set(patch) - _FIELDS - {"status", _MERGE_FIELD}
    if unknown:
        raise BusinessEditError(f"单位不能改这些字段：{sorted(unknown)}")
    if _MERGE_FIELD in patch:
        # 单位合并或挪身份：并进另一个原生单位（编号、老编号、叫法跟过去，用到它的货品和单据都改成那个单位）。
        if len(patch) != 1:
            raise BusinessEditError("单位合并要单独交，不和别的改动一起")
        try:
            await merge_unit_into(db, unit_id=int(row_id), target=str(patch[_MERGE_FIELD] or ""),
                                  reviewer=actor, note=reason)
        except MasterDataError as exc:
            raise BusinessEditError(f"单位合并被主数据拒收：{exc.message}", code=exc.code) from exc
        return
    status = patch.get("status")
    if status not in (None, "active", "deprecated"):
        raise BusinessEditError("单位状态只能是 使用中 / 停用")
    policy = installed_master_data_policy()

    def work(connection) -> None:
        row = writes.entity_row(connection, "unit", row_id)
        if row is None:
            raise BusinessEditError("单位不存在")
        values = {key: value for key, value in patch.items() if key != "status"}
        if values:
            change = commands.MasterDataChange("update_entity", {"domain": "unit", "entity_id": int(row_id), **values},
                                               actor, reason)
            commands.apply_change_in_transaction(
                connection, commands.preview_change_in_transaction(connection, change, policy=policy), policy=policy)
        if status is not None and status != row["status"]:
            if status == "active":
                raise BusinessEditError("停用的单位不能在这里恢复")
            writes.deprecate_entity(connection, domain="unit", entity_id=int(row_id))
            writes.record_governance_action(
                connection, domain="unit", entity_id=int(row_id), label=str(row.get("display_name") or ""),
                raw_text=str(row.get("display_name") or ""), source_kind="business_edit", source_field="status",
                before={"status": row["status"]}, after={"status": status}, reviewer=actor, review_note=reason,
            )

    try:
        await run_standard_write(db, work)
    except MasterDataError as exc:
        raise BusinessEditError(f"单位更正被主数据拒收：{exc.message}", code=exc.code) from exc


async def _create_unit(db: AsyncSession, values: dict[str, Any], *, reason: str, actor: str) -> int:
    """新增一个规范单位：名称、代码、量纲必填，换算系数可空（不同量纲之间不换算）。"""

    name = " ".join(str(values.get("display_name") or "").split())
    code = " ".join(str(values.get("canonical_code") or "").split())
    dimension = " ".join(str(values.get("dimension") or "").split())
    if not (name and code and dimension):
        raise BusinessEditError("新增单位要填名称、代码、量纲")
    attributes: dict[str, Any] = {"canonicalCode": code, "dimension": dimension}
    if values.get("factor_to_base") not in (None, ""):
        attributes["factorToBase"] = values["factor_to_base"]
    try:
        entity_id, _created = await stage_entity(db, domain="unit", canonical_name=name, attributes=attributes,
                                                 reviewer=actor, review_note=reason)
    except (MasterDataError, ValueError) as exc:
        raise BusinessEditError(f"新增单位被主数据拒收：{exc}") from exc
    return int(entity_id)


_MATERIAL_FIELDS = ("canonical_name", "default_unit", "category")


# 物料的已确认写法（按登记先后用“、”连起来）：只能在后面加新写法，停用写法改那条写法的状态（master_data_aliases）。
# 为什么（12-09，#3668）：读单把买来的贵金属新料写成库存货品显示名“贵金属原料（按类）”，采购物料目录只有大类名，
# 认名只认名称或已确认写法一字不差，拦成主数据不唯一；往来方、产品早有加写法，物料没有，只能去 ERPNext 页面手加。
# 写口和往来方、产品同一个：主数据 record_alias（撞了别家的写法照样拒收）。
_ALIAS_FIELD = "alias_names"
_ALIAS_SEP = "、"


def _material_alias_names(connection, entity_id: int) -> list[str]:
    return [row["alias_name"] for row in master_source(connection).entity_aliases("material", int(entity_id))
            if row["alias_status"] == "confirmed"]


async def _material_alias_values(db: AsyncSession, row: dict[str, Any]) -> dict[str, Any]:
    names = await run_standard_read(db, lambda connection: _material_alias_names(connection, int(row["id"])))
    return {_ALIAS_FIELD: _ALIAS_SEP.join(names)}


async def _edit_material(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    if set(patch) != {_ALIAS_FIELD}:
        raise BusinessEditError(f"物料这里只能加写法：patch={{\"{_ALIAS_FIELD}\": 现有写法后接“{_ALIAS_SEP}新写法”}}")
    policy = installed_master_data_policy()

    def work(connection) -> None:
        current = _material_alias_names(connection, int(row_id))
        existing = _ALIAS_SEP.join(current)
        text = str(patch[_ALIAS_FIELD] or "").strip()
        if existing and text.startswith(existing + _ALIAS_SEP):
            text = text[len(existing) + len(_ALIAS_SEP):]
        elif existing and text == existing:
            return
        elif existing:
            raise BusinessEditError("这里只能加写法：照读到的现有写法原样写在前面，后接“、新写法”；停用写法改那条写法的状态")
        for name in dict.fromkeys(item.strip() for item in text.split(_ALIAS_SEP) if item.strip()):
            if name in current:
                continue
            change = commands.MasterDataChange(
                "record_alias", {"domain": "material", "entity_id": int(row_id), "alias_name": name}, actor, reason)
            commands.apply_change_in_transaction(
                connection, commands.preview_change_in_transaction(connection, change, policy=policy), policy=policy)

    await _owner_run(db, work, what="物料写法")


async def _create_material(db: AsyncSession, values: dict[str, Any], *, reason: str, actor: str) -> int:
    """新建一个物料品目：已有一模一样、在用的同名物料认作同一个（零写入）；写法相近的已有物料由写入方拒收。"""

    name = str(values.get("canonical_name") or "").strip()
    try:
        entity_id, _created = await stage_entity(
            db, domain="material", canonical_name=name, reviewer=actor, review_note=reason,
            attributes={"defaultUnit": str(values.get("default_unit") or "").strip(),
                        "category": str(values.get("category") or "").strip()},
        )
    except (MasterDataError, ValueError) as exc:
        raise BusinessEditError(f"新建物料被拒收：{exc}", code="material_create_rejected") from exc
    return int(entity_id)


_DECISIONS = ("确认", "驳回", "撤回")
_CANDIDATE_HINT = ("行号填待确认名称编号、搬迁前的老编号或它的待办单号都行。确认：patch={\"decision\": \"确认\"}，挂建议主档；"
                   "建议主档是空的或不对时，同时给 target=\"种类:编号\"（如 party:21）挂到按证据认定的那一家。"
                   "驳回：patch={\"decision\": \"驳回\"}，以后同一写法不再提。"
                   "撤回：写法本来就是某个主档的正式名称、不用记叫法时，patch={\"decision\": \"撤回\", \"target\": \"种类:编号\"}"
                   "（那个主档），不算驳回、以后照样能再提。理由写清证据和为什么这么选。")


class _CandidateRows:
    """待确认名称一条一行（原生待办）：办理结果和叫法现在挂在哪，按主数据负责方读出的为准。"""

    table = "master_data_alias_candidates"
    header_model = None

    async def __call__(self, db: AsyncSession, ref: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        return await alias_candidate_review(db, str(ref))


async def _review_candidate(db: AsyncSession, ref: Any, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    decision = str(patch.get("decision") or "").strip()
    if decision not in _DECISIONS or set(patch) - {"decision", "target"}:
        raise BusinessEditError("待确认名称只能填 decision（确认／驳回／撤回），确认、撤回时给 target（种类:编号）")
    if decision == "驳回" and patch.get("target"):
        raise BusinessEditError("驳回不用给 target")
    if decision == "撤回" and not patch.get("target"):
        raise BusinessEditError("撤回要给 target：写法就是哪个主档的正式名称（种类:编号）")
    state = await alias_candidate_review(db, str(ref))
    if state is None:
        raise BusinessEditError("这条待确认名称不存在")
    if state["decision"] == decision and (not patch.get("target") or state["target"] == patch["target"]):
        return  # 同一份办理重交：已经是这个结果，零写入
    if state["decision"]:
        raise BusinessEditError(f"这条已经办过（{state['decision']}），要改请先重新打开那张待办")
    # 预演按“只预览”交 ERPNext 试一遍。
    try:
        if decision == "确认":
            await confirm_alias_candidate(db, candidate_id=int(state["candidate_id"]), reviewer=actor, review_note=reason,
                                          entity_ref=str(patch.get("target") or "") or None)
        elif decision == "撤回":
            await withdraw_alias_candidate(db, candidate_id=int(state["candidate_id"]), reviewer=actor, review_note=reason,
                                           entity_ref=str(patch["target"]))
        else:
            await reject_alias_candidate(db, candidate_id=int(state["candidate_id"]), reviewer=actor, review_note=reason)
    except (LookupError, ValueError, MasterDataError) as exc:
        raise BusinessEditError(f"待确认名称办理被主数据拒收：{exc}") from exc


async def _candidate_replayed(db: AsyncSession, ref: Any, patch: dict[str, Any], *, reason: str, actor: str) -> bool:
    """同一份办理重交：已经是这个结果（确认的还挂在同一家）就算办过。"""
    state = await alias_candidate_review(db, str(ref))
    return bool(state and state["decision"] == patch.get("decision")
                and (not patch.get("target") or state["target"] == patch["target"]))


async def _owner_run(db: AsyncSession, work, *, what: str) -> Any:
    try:
        return await run_standard_write(db, work)
    except MasterDataError as exc:
        raise BusinessEditError(f"{what}更正被主数据拒收：{exc.message}", code=exc.code) from exc


# 这次请求里改指过的写法：旧行号 → 现在的行号。写法的行号由“种类＋挂在哪一家＋归一写法”算出，改指另一家后跟着变；
# 写后回读和回复按写法的稳定身份（种类＋归一写法＋新的那一家）认到现在这一行（同 remember_previewed_row 的请求内记法）。
_MOVED_ALIASES: ContextVar[dict[str, str] | None] = ContextVar("master_data_moved_aliases", default=None)


async def _alias_refs(db: AsyncSession, ref: Any, values: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return (_MOVED_ALIASES.get() or {}).get(str(ref), ref), values


async def _edit_alias(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    unknown = set(patch) - {"alias_status", "entity_id"}
    if unknown:
        raise BusinessEditError(f"写法只能改状态和指向：{sorted(unknown)}")
    policy = installed_master_data_policy()

    def work(connection) -> dict[str, Any] | None:
        row = master_source(connection).alias(int(row_id))
        change = commands.MasterDataChange("correct_alias", {"alias_id": int(row_id), **patch}, actor, reason)
        commands.apply_change_in_transaction(
            connection, commands.preview_change_in_transaction(connection, change, policy=policy), policy=policy)
        return row

    row = await _owner_run(db, work, what="写法")
    if row is None or "entity_id" not in patch or is_preview_only():
        return
    target = patch["entity_id"]

    def moved(connection) -> Any:
        return next((item["id"] for item in master_source(connection).aliases_named(row["entity_type"], row["normalized_alias"])
                     if target in (item["entity_id"], item["entity_key"]) and item["source_scope"] == row["source_scope"]),
                    None)

    new_id = await run_standard_read(db, moved)
    if new_id is not None and int(new_id) != int(row_id):
        _MOVED_ALIASES.set({**(_MOVED_ALIASES.get() or {}), str(row_id): str(new_id)})


async def _void_alias(db: AsyncSession, row_id: int, *, reason: str, actor: str) -> None:
    """作废一条写法＝不再认它（从原生档撤掉那一行，处理经过记在那一家的档上）。"""
    await _edit_alias(db, row_id, {"alias_status": "deprecated"}, reason=reason, actor=actor)


async def _edit_contact(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    unknown = set(patch) - {"contact_name", "contact_role", "status"}
    if unknown:
        raise BusinessEditError(f"联系人只能改姓名、职务和状态：{sorted(unknown)}")

    def work(connection) -> None:
        before = writes.update_contact(connection, int(row_id), **patch)
        after = {**before, **patch}
        keys = ("contact_name", "contact_role", "status")
        writes.record_governance_action(
            connection, domain="party", entity_id=int(before["party_id"]), label=after["contact_name"],
            raw_text=before["contact_name"], source_kind="business_edit", source_field="business_contacts",
            before={key: before[key] for key in keys}, after={key: after[key] for key in keys}, reviewer=actor,
            review_note=reason, affected_row_ids=[int(row_id)],
        )

    await _owner_run(db, work, what="联系人")


async def _edit_identifier(db: AsyncSession, row_id: int, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    unknown = set(patch) - {"party_id", "status"}
    if unknown:
        raise BusinessEditError(f"号码只能改归属和状态：{sorted(unknown)}")

    def work(connection) -> None:
        before = writes.update_identifier(connection, int(row_id), **patch)
        after = {**before, **patch}
        writes.record_governance_action(
            connection, domain="party", entity_id=int(after["party_id"]), label=after["display_value"],
            raw_text=after["display_value"], source_kind="business_edit", source_field="business_party_identifiers",
            before={"party_id": before["party_id"], "status": before["status"]},
            after={"party_id": after["party_id"], "status": after["status"]}, reviewer=actor, review_note=reason,
            affected_row_ids=[int(row_id)],
        )

    await _owner_run(db, work, what="号码")


async def _create_contact(db: AsyncSession, values: dict[str, Any], *, reason: str, actor: str) -> int:
    """给一家往来方加一个联系人；同名的已经在了就认作已有（零写入）。"""

    party_id = int(values.get("party_id") or 0)
    name = " ".join(str(values.get("contact_name") or "").split())
    role = " ".join(str(values.get("contact_role") or "").split())
    if not (party_id and name):
        raise BusinessEditError("加联系人要填往来方编号和姓名")

    def find(connection) -> dict[str, Any] | None:
        wanted = normalize_identity(name)
        return next((row for row in master_source(connection).party_contacts(party_id)
                     if row["normalized_name"] == wanted), None)

    def work(connection) -> None:
        if writes.entity_row(connection, "party", party_id) is None:
            raise BusinessEditError("往来方不存在")
        if find(connection) is not None:
            return
        writes.upsert_contact(connection, party_id=party_id, contact_name=name, contact_role=role, source=f"business_edit:{actor}")
        writes.record_governance_action(
            connection, domain="party", entity_id=party_id, label=name, raw_text=name, source_kind="business_edit",
            source_field="business_contacts", before={}, after={"contact_name": name, "contact_role": role},
            reviewer=actor, review_note=reason,
        )

    await _owner_run(db, work, what="联系人")
    if is_preview_only():
        found = await run_standard_read(db, find)
        if found is not None:
            return int(found["id"])
        remember_previewed_row("business_contacts", -1, {"id": -1, "party_id": party_id, "contact_name": name,
                                                        "contact_role": role, "status": "active"})
        return -1
    found = await run_standard_read(db, find)
    if found is None:
        raise BusinessEditError("联系人写后回读不到")
    return int(found["id"])


_STATUS_LABELS = {"status": "状态"}
_DEPRECATE_HINT = "停用就是把 status 改成 deprecated"


def edit_datasets() -> EditDatasetContribution:
    return EditDatasetContribution(
        module_id="master_data_entry",
        specs=(
            DatasetSpec(
                key="material_items",
                rows=SourceRowReader(
                    table_name="material_items",
                    header_name="MaterialItem",
                    read_values=_material_alias_values,
                    field_kinds={
                        "id": "int", "canonical_name": "text", "default_unit": "text", "category": "text",
                        "status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="material",
                allowed_fields=frozenset({*_MATERIAL_FIELDS, _ALIAS_FIELD}),
                create_fields=frozenset(_MATERIAL_FIELDS),
                required_fields=frozenset({"canonical_name"}),
                field_kinds={"canonical_name": "text", "default_unit": "text", "category": "text", _ALIAS_FIELD: "text"},
                risk_label="新建一个物料品目，之后采购、领用里写这个名字就认得它；加写法后消息里这个写法也认成它。",
                label_zh="物料",
                field_labels_zh={"canonical_name": "名称", "default_unit": "默认单位", "category": "分类",
                                 _ALIAS_FIELD: "写法"},
                owner_create=_create_material,
                owner_edit=_edit_material,
                agent_hint="新建只在所有者明说要新建这个品目时用；名称照所有者说的写，默认单位写这种东西平常怎么数（如 支、千克）。"
                           f"加写法 patch {{\"{_ALIAS_FIELD}\": 现有写法后接“{_ALIAS_SEP}新写法”}}（没有写法就直接写新写法）",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="measurement_units",
                rows=SourceRowReader(
                    table_name="measurement_units",
                    header_name="MeasurementUnit",
                    field_kinds={
                        "id": "int", "display_name": "text", "canonical_code": "text", "dimension": "text",
                        "factor_to_base": "number", "status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="unit",
                allowed_fields=_FIELDS | {"status", "canonical_code", _MERGE_FIELD},
                field_kinds={"display_name": "text", "dimension": "text", "factor_to_base": "number", "status": "text",
                             "canonical_code": "text", _MERGE_FIELD: "text"},
                risk_label="改单位的名称或换算，按这个单位记的数量换算会跟着变；新增的单位以后读单、记账都认得出。",
                label_zh="计量单位",
                field_labels_zh=_LABELS,
                owner_edit=_edit_unit,
                owner_create=_create_unit,
                allow_manual_create=True,
                create_fields=frozenset({"display_name", "canonical_code", "dimension", "factor_to_base"}),
                create_required_fields=frozenset({"display_name", "canonical_code", "dimension"}),
                agent_hint="停用就是把 status 改成 deprecated；新增要填名称、代码、量纲（count 个数、weight 重量、length 长度、package 包装）；"
                           "单位合并或挪身份：patch={\"merge_into\": 并进的原生单位名}（单独交，编号和叫法跟过去）",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="master_data_alias_candidates",
                rows=_CandidateRows(),
                row_prefix="master_data_alias_candidates",
                ref_rows=True,
                allowed_fields=frozenset({"decision", "target"}),
                field_kinds={"decision": "text", "target": "text"},
                risk_label="确认后以后消息里这个写法都认成那一家；驳回后同一写法不再提；撤回只关这条待办（写法已是正式名称）。",
                label_zh="待确认名称",
                field_labels_zh={"decision": "办理", "target": "挂到（种类:编号）", "raw_text": "写法",
                                 "suggested": "建议主档", "suggested_name": "建议主档名"},
                owner_edit=_review_candidate,
                owner_replay=_candidate_replayed,
                agent_hint=_CANDIDATE_HINT,
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="master_data_aliases",
                rows=SourceRowReader(
                    getter="alias",
                    table_name="master_data_aliases",
                    header_name="MasterDataAlias",
                    field_kinds={
                        "id": "int", "entity_type": "text", "entity_id": "int", "alias_name": "text",
                        "alias_status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="alias",
                allowed_fields=frozenset({"alias_status", "entity_id"}),
                field_kinds={"alias_status": "text", "entity_id": "int"},
                risk_label="改写法的状态或指向，会改变以后消息里这个写法认成谁；作废后这个写法不再认这一家。",
                label_zh="主数据写法",
                field_labels_zh={"alias_status": "状态", "entity_id": "指向", "alias_name": "写法"},
                owner_edit=_edit_alias,
                owner_void=_void_alias,
                resolve_refs=_alias_refs,
                agent_hint="不再认这个写法：void=true（expected_original 带看到的 alias_status）；改指另一家：patch={\"entity_id\": 那一家的编号}",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="business_contacts",
                rows=SourceRowReader(
                    getter="contact",
                    table_name="business_contacts",
                    header_name="BusinessContact",
                    field_kinds={
                        "id": "int", "party_id": "int", "contact_name": "text", "contact_role": "text",
                        "status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="contact",
                allowed_fields=frozenset({"contact_name", "contact_role", "status"}),
                field_kinds={"contact_name": "text", "contact_role": "text", "status": "text", "party_id": "int"},
                risk_label="改往来方联系人。",
                label_zh="往来方联系人",
                field_labels_zh={"contact_name": "姓名", "contact_role": "职务", "party_id": "往来方编号", **_STATUS_LABELS},
                owner_edit=_edit_contact,
                owner_create=_create_contact,
                allow_manual_create=True,
                create_fields=frozenset({"party_id", "contact_name", "contact_role"}),
                create_required_fields=frozenset({"party_id", "contact_name"}),
                agent_hint=_DEPRECATE_HINT + "；加联系人：create=true，patch={\"party_id\": 往来方编号, \"contact_name\": 姓名, \"contact_role\": 职务（可空）}",
                write_permissions=("operations.write",),
            ),
            DatasetSpec(
                key="business_party_identifiers",
                rows=SourceRowReader(
                    getter="identifier",
                    table_name="business_party_identifiers",
                    header_name="BusinessPartyIdentifier",
                    field_kinds={
                        "id": "int", "party_id": "int", "identifier_type": "text", "display_value": "text",
                        "normalized_value": "text", "status": "text", "created_at": "datetime", "updated_at": "datetime",
                    },
                ),
                row_prefix="identifier",
                allowed_fields=frozenset({"party_id", "status"}),
                field_kinds={"party_id": "int", "status": "text"},
                risk_label="改税号、电话归哪个往来方，会改变以后按号码认出的往来方。",
                label_zh="往来方号码",
                field_labels_zh={"party_id": "归属往来方", "display_value": "号码", **_STATUS_LABELS},
                owner_edit=_edit_identifier,
                agent_hint=_DEPRECATE_HINT,
                write_permissions=("operations.write",),
            ),
        ),
    )


__all__ = ["edit_datasets"]
