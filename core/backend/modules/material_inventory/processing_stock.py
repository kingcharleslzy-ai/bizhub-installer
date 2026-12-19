"""Plan and post stock-based subcontracting through the existing inventory writer."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Mapping, Sequence

from backend.kernel.runtime.public import (
    DocumentKernelError, LifecyclePreview, MoveLine, document_catalog, document_intake,
)
from backend.modules.inventory.public import ProcessingMove
from backend.modules.platform.operations.public import ErpClient

from .erpnext_stock_adapter import recorded_stock_replay, stock_replay_result

_ZERO = Decimal(0)


async def post_processing_stock(
    db, command, *, item_kind, existing_document, carried_fields, provenance_fields, reject, posting_notes,
    submitted_at, dry_run, todo_action, empty_task_error,
):
    from .public import apply_inventory_stock_command

    replay = await recorded_stock_replay(
        db, command, carried_fields=carried_fields, provenance_fields=provenance_fields)
    local = None
    if replay is None:
        local = await existing_document()
        catalog = document_catalog()
        owner = catalog.spec(command.doc_type).owner
        with catalog.adapter(item_kind).intake_context(command):
            document = await owner.normalize(db, command.payload, command)
        candidate = LifecyclePreview(command=command, decision="amend" if local else "new", document=document,
            target_document_id=local.id if local else None, violations=(), planned_moves=tuple(owner.moves(document)))
        # Compare with the effective native vouchers before intake checks
        # availability. The original inputs may already have been used up.
        replay = await apply_inventory_stock_command(db, candidate, match_only=True, dry_run=True)
    if replay is not None:
        if todo_action:
            erp = ErpClient.from_settings()
            try:
                await erp.apply([todo_action], preview=dry_run)
            finally:
                await erp.close()
        return {"created": 0, "inventory_stock": stock_replay_result(replay), "decision": "same_source"}
    if local is not None:
        preview = await document_intake(db, command)
    else:
        with catalog.adapter(item_kind).intake_context(command):
            violations = await owner.validate(db, document, None)
        preview = replace(candidate, violations=tuple(violations))
    if refused := reject(preview.violations):
        return refused
    basis = posting_notes(preview.document)
    if todo_action and not preview.planned_moves:
        return empty_task_error
    result = await apply_inventory_stock_command(db, preview, basis=basis,
        submitted_at=submitted_at, dry_run=dry_run,
        todo_actions=(todo_action,) if todo_action else ())
    return {"created": len(preview.document.lines) if result["created"] else 0, "inventory_stock": result,
            "decision": "same_source" if result["unchanged"] and not result["created"] else preview.decision}


def apply_processing_moves(holdings: Mapping, moves: Sequence[ProcessingMove]) -> dict:
    found = {key: (count, weight) for key, (count, weight) in holdings.items()}
    for move in moves:
        for location, sign in ((move.from_location, -1), (move.to_location, 1)):
            count, weight = found.get((move.item_kind, move.item_key, location), (_ZERO, _ZERO))
            found[(move.item_kind, move.item_key, location)] = (count + sign * move.count, weight + sign * move.weight_g)
    return found


def valued_processing_moves(settlement, *, batch, sites, by_count, estimated, measure, day, party_id,
                            process_kind, reported_loss: Decimal | None) -> list[MoveLine]:
    """Keep every input at its existing weight and record loss on the batch repack."""
    moves = [
        MoveLine(item_kind=move.item_kind, item_key=move.item_key, line_key="", from_location=move.from_location,
                 to_location=move.to_location, quantity=measure(move.count if by_count(move.item_kind, move.item_key)
                                                                else move.weight_g),
                 weight_g=measure(move.weight_g), move_date=day or date.min, party_id=party_id)
        for move in settlement.moves
    ]
    inputs = [move for move in moves if move.to_location == sites.consumed]
    outputs = [move for move in moves if move.from_location == sites.external]
    weighed_inputs = [move for move in inputs if not estimated(move.item_kind, move.item_key)]
    available = sum((move.weight_g for move in weighed_inputs), _ZERO)
    transformed = sum((move.weight_g for move in outputs
                       if not estimated(move.item_kind, move.item_key)), _ZERO)
    loss = available - transformed
    measured_difference = sum(
        (measure(move.weight_g) * (1 if move.to_location == sites.consumed else -1)
         for move in settlement.moves if move.reweighed), _ZERO,
    )
    if loss < 0 or (outputs and not inputs):
        raise DocumentKernelError(f"{process_kind}_processing_cost_not_closed",
                                  f"外发批次 {batch} 的加工产出超过已认到的投入，请核对投入与回库明细",
                                  risk_code="numeric_closure_failed")
    if loss != measured_difference and not settlement.closed:
        raise DocumentKernelError(f"{process_kind}_processing_loss_unconfirmed",
                                  f"外发批次 {batch} 的投入、实收、留存和原报损耗无法闭合，请核对这些重量",
                                  risk_code="numeric_closure_failed")
    if not inputs and not outputs:
        return moves
    # If only existing items return, use their unchanged inward and outward rows as the repack output.
    returned = [move for move in moves if move.from_location == batch and move.to_location == sites.stock
                and (not outputs or not by_count(move.item_kind, move.item_key))]
    if not outputs and not returned:
        raise DocumentKernelError(f"{process_kind}_processing_inputs_without_outputs",
                                  f"外发批次 {batch} 只有加工消耗，没有可关联的回库成品或留存余料",
                                  risk_code="numeric_closure_failed")
    group = (*inputs, *outputs, *returned)
    refs = {"repack_group": f"{process_kind}-processing:{batch}", "repack_measures_loss": True}
    if reported_loss is not None:
        refs["bizhub_reported_loss_g"] = float(reported_loss)
    return [replace(move, refs={**move.refs, **refs}) if move in group else move for move in moves]
