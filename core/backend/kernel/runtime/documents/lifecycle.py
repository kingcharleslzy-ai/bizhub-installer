"""单据生命周期内核：intake 校验与台账不变量检查（旧 SQLite 写入/撤单/重过账退役桩已清理）。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from .catalog import DocumentCatalog, document_catalog
from .contracts import (
    PAIRED_FLOW_KINDS,
    DocumentCommand,
    DocumentKernelError,
    DocumentOwner,
    DocumentRef,
    DocumentTypeSpec,
    LifecyclePreview,
    MoveLine,
    NormalizedDocument,
    PostedMove,
    SourceKey,
    Violation,
)
from .invariants import check_invariants
from .links import link_violations

PAGE_COMMAND_PREFIX = "page:"


# ------------------------------------------------------------------ helpers


def _owner(spec: DocumentTypeSpec) -> DocumentOwner:
    if spec.owner is None:
        raise DocumentKernelError("document_owner_not_registered", spec.doc_type)
    return spec.owner


def _confirmed_correction(cmd: DocumentCommand) -> bool:
    """人工确认的更正：页面编辑或调用方声明的人工复核/来源更正。"""

    return bool(cmd.confirmed_correction) or str(cmd.idempotency_key or "").startswith(PAGE_COMMAND_PREFIX)


def _equivalent(move: Any, equivalent: Mapping[str, str]) -> Any:
    """适配器声明的等价库位（如同属在手的几个桶）在不变量里视为同一处。"""

    return replace(
        move,
        from_location=equivalent.get(move.from_location, move.from_location),
        to_location=equivalent.get(move.to_location, move.to_location),
    )


async def _ledger_violations(
    db: AsyncSession,
    catalog: DocumentCatalog,
    spec: DocumentTypeSpec,
    planned: Sequence[MoveLine],
    *,
    exclude_document_ids: Iterable[int],
    exclude_rows: frozenset[tuple[str, int]] = frozenset(),
    document: NormalizedDocument | None = None,
    posting_time: str | None = None,
) -> list[Violation]:
    by_kind: dict[str, list[MoveLine]] = defaultdict(list)
    for line in planned:
        if line.item_kind not in spec.item_kinds:
            raise DocumentKernelError("move_item_kind_not_declared", f"{spec.doc_type}:{line.item_kind}")
        by_kind[line.item_kind].append(line)
    excluded = tuple(exclude_document_ids)
    # 更正目标旧版本的有效移动（全部声明类别，不只新版本还剩的）：任何更正都会作废重记，
    # 新版本把移动撤走（清空，如采购更正为运费）或换掉物品时，也要按旧移动涉及的物品做
    # 前后余额比较（I6 反向检查——撤走导致新的负余额即拒绝）。
    prior_by_kind: dict[str, list[PostedMove]] = {}
    for kind in sorted(spec.item_kinds):
        moves: list[PostedMove] = []
        for document_id in excluded:
            known = {move.move_id for move in moves}
            moves.extend(
                move for move in await catalog.adapter(kind).document_moves(db, int(document_id))
                if move.move_id not in known
            )
        if moves:
            prior_by_kind[kind] = moves
    violations: list[Violation] = []
    for kind in sorted(set(by_kind) | set(prior_by_kind)):
        lines = by_kind.get(kind, [])
        adapter = catalog.adapter(kind)
        if hasattr(adapter, 'canonical_lines'):
            try:
                lines = await adapter.canonical_lines(db, lines, exclude_document_ids=excluded, document=document)
            except DocumentKernelError as exc:
                violations.append(Violation(invariant='ledger_validation', code=exc.code, detail=exc.detail,
                                            mode='block', risk_code=exc.risk_code))
                continue
        existing = await adapter.load(
            db,
            {line.item_key for line in lines} | {move.item_key for move in prior_by_kind.get(kind, [])},
            exclude_document_ids=excluded, exclude_rows=exclude_rows,
        )
        paired_targets = {
            int(target)
            for line in lines
            for ref_kind in PAIRED_FLOW_KINDS
            if (target := line.refs.get(ref_kind)) is not None
        }
        for target in sorted(paired_targets - set(excluded)):
            known = {move.move_id for move in existing}
            existing.extend(
                move
                for move in await adapter.document_moves(db, target)
                if move.move_id not in known
            )
        physical_lines = lines
        equivalent = getattr(adapter, "invariant_equivalent_locations", None) or {}
        if equivalent:
            existing = [_equivalent(move, equivalent) for move in existing]
            lines = [_equivalent(line, equivalent) for line in lines]
        violations.extend(
            check_invariants(
                existing,
                lines,
                unit_tracked=adapter.unit_tracked,
                modes={**spec.invariant_modes, **({'I6': 'report'} if getattr(adapter, 'owner_checks_balance', False) else {})},
                virtual_locations=await adapter.virtual_locations(db),
                prior_moves=prior_by_kind.get(kind, []),
                posting_time=posting_time,
            )
        )
        # 原位置、原单关系已有矛盾时按原不变量阻断或转审，不能改成等待补货（转审的单不记账，也不必查此刻够不够）。
        if hasattr(adapter, 'assert_available') and not any(v.mode in {'block', 'review'} for v in violations):
            try:
                await adapter.assert_available(db, physical_lines, exclude_document_ids=excluded, document=document)
            except DocumentKernelError as exc:
                violations.append(Violation(invariant='ledger_validation', code=exc.code, detail=exc.detail,
                                            mode='block', risk_code=exc.risk_code))
    return violations


def row_refs(body: Mapping[str, Any]) -> frozenset[tuple[str, int]]:
    """版本快照里的物化行引用；Owner 可按行键组织引用，回填用引用列表。"""

    def refs(value):
        if isinstance(value, Mapping):
            for item in value.values():
                yield from refs(item)
        elif isinstance(value, (list, tuple)):
            if len(value) == 2 and isinstance(value[0], str) and type(value[1]) is int:
                yield value[0], value[1]
            else:
                for item in value:
                    yield from refs(item)

    return frozenset(refs(body.get("rows") if isinstance(body, Mapping) else None))


async def document_body(db: AsyncSession, document_id: int) -> Mapping[str, Any]:
    """旧 SQLite 单据快照表已封存停用。"""
    _ = db
    raise DocumentKernelError("document_not_found", str(document_id))


async def linked_document_refs(db: AsyncSession, document_id: int) -> list[DocumentRef]:
    """旧 SQLite 单据关联表已封存停用，返回空列表。"""
    _ = (db, document_id)
    return []


async def document_for_row(
    db: AsyncSession, doc_type: str, row: tuple[str, int], *, header_model: str | None = None
) -> int | None:
    """旧 SQLite 单据头表已封存，返回 None。"""
    _ = (db, doc_type, row, header_model)
    return None


def rows_of(rows: Iterable[Any]) -> frozenset[tuple[str, int]]:
    """ORM 行 → ``(表名, 行号)``（Owner 物化行引用用）。"""

    return frozenset(
        (str(row.__table__.name), int(row.id)) for row in rows if row is not None and getattr(row, "id", None) is not None
    )


def snapshot_moves(body: Mapping[str, Any]) -> list[MoveLine]:
    """版本快照里的移动（回填版本是旧过账口径应有的移动）。"""

    moves = []
    for item in body.get("moves") or ():
        if not isinstance(item, Mapping) or not item.get("item_kind"):
            continue
        moves.append(
            MoveLine(
                item_kind=str(item["item_kind"]),
                item_key=str(item.get("item_key") or ""),
                line_key=str(item.get("line_key") or ""),
                from_location=str(item.get("from_location") or ""),
                to_location=str(item.get("to_location") or ""),
                quantity=Decimal(str(item.get("quantity") or 0)),
                weight_g=None if item.get("weight_g") in (None, "") else Decimal(str(item["weight_g"])),
                move_date=date.fromisoformat(str(item["move_date"])) if item.get("move_date") else date.min,
                party_id=item.get("party_id"),
                refs=item.get("refs") or {},
            )
        )
    return moves


# ------------------------------------------------------------------ actions


async def intake(db: AsyncSession, cmd: DocumentCommand, *, native_ledger: bool = False) -> LifecyclePreview:
    catalog = document_catalog()
    spec = catalog.spec(cmd.doc_type)
    adapter = next((catalog.adapter(kind) for kind in spec.item_kinds
                    if hasattr(catalog.adapter(kind), 'intake_context')), None)
    if adapter is None:
        return await _intake(db, cmd, native_ledger=native_ledger)
    with adapter.intake_context(cmd):
        return await _intake(db, cmd, native_ledger=native_ledger)


async def _intake(db: AsyncSession, cmd: DocumentCommand, *, native_ledger: bool = False) -> LifecyclePreview:
    """判定 new / same_source，并给出违规与计划移动（不写库）。"""

    catalog = document_catalog()
    spec = catalog.spec(cmd.doc_type)
    if cmd.action_hint == "cancel":
        raise DocumentKernelError("cancel_requires_cancel_action", spec.doc_type)
    if cmd.target_document_id is not None:
        raise DocumentKernelError("target_document_not_active", str(cmd.target_document_id))
    if cmd.source.kind not in spec.source_kinds:
        raise DocumentKernelError("source_kind_not_allowed", f"{spec.doc_type}:{cmd.source.kind}")
    owner = _owner(spec)
    if cmd.action_hint == "new":
        authorize_new = getattr(owner, "authorize_explicit_new", None)
        if authorize_new is None or not authorize_new(cmd):
            raise DocumentKernelError("explicit_new_not_authorized", spec.doc_type)
    normalize = getattr(owner, "normalize_native", owner.normalize) if native_ledger else owner.normalize
    doc = await normalize(db, cmd.payload, cmd)
    violations: list[Violation] = []
    basis = ""
    if cmd.action_hint in ("supplement", "amend"):
        raise DocumentKernelError("target_document_missing", spec.doc_type)
    decision, target = "new", None
    if cmd.action_hint != "new" and native_ledger:
        recognize = getattr(owner, "posted_native_documents", None)
        if recognize is not None:
            try:
                if await recognize(db, doc, cmd.source):
                    decision = "same_source"
                    violations.extend(await owner.validate(db, doc, None))
            except DocumentKernelError as exc:
                violations.append(Violation(invariant="native_replay", code=exc.code, detail=exc.detail,
                                            mode="review", risk_code=exc.risk_code))
    planned: tuple[MoveLine, ...] = ()
    if decision == "new":
        violations.extend(await owner.validate(db, doc, None))
        planned = tuple(owner.moves(doc))
        if not _confirmed_correction(cmd):
            # 目录声明的前序连不上：不静默写空，转人工；人确认过的更正放行。
            violations.extend(link_violations(spec, doc.relations, planned))
        # 已被负责方挡住或待人核实的计划，不进入库存核验，避免改写原阻断原因。
        if not any(item.mode in {"block", "review"} for item in violations):
            violations.extend(
                await _ledger_violations(
                    db,
                    catalog,
                    spec,
                    planned,
                    exclude_document_ids=(),
                    exclude_rows=frozenset(cmd.ledger_exclusions),
                    document=doc,
                    posting_time=(cmd.owner_context or {}).get("stock_posting_time"),
                )
            )
    return LifecyclePreview(
        command=cmd,
        decision=decision,
        document=doc,
        target_document_id=target,
        violations=tuple(violations),
        planned_moves=planned,
        basis=basis,
    )
