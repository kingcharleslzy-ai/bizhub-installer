"""Sales returns counted in whole pieces, from the original delivery line to inspection and settlement."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import json
from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from . import migrated_piece_returns, return_origin
from .return_schema import FINANCIAL_ADJUSTMENT_STATUSES, INSPECTION_OUTCOMES

PENDING = "pending_inspection"
OUTCOME_KINDS = frozenset((*INSPECTION_OUTCOMES, PENDING))


class PieceReturnError(ValueError):
    def __init__(self, message: str = "", *, risk_code: str | None = None) -> None:
        super().__init__(message)
        self.risk_code = risk_code


def whole_quantity(value, *, error="slice_return_quantity_invalid"):
    from backend.kernel.runtime.public import finite_decimal, parse_quantity_num

    count = parse_quantity_num(finite_decimal(value))
    if not count:
        raise PieceReturnError(error, risk_code="numeric_closure_failed")
    return count


def adjustment_amount(status, value, money_spec):
    from backend.kernel.runtime.public import NumericRangeError, finite_decimal, quantize_decimal

    if status not in FINANCIAL_ADJUSTMENT_STATUSES:
        raise PieceReturnError("receivable_adjustment_status_invalid")
    amount = None
    if value is not None and str(value).strip():
        raw = finite_decimal(value)
        try:
            amount = quantize_decimal(raw, money_spec())
        except NumericRangeError as exc:
            raise PieceReturnError(str(exc)) from exc
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise PieceReturnError("receivable_adjustment_invalid") from exc
        if amount is None or raw < 0:
            raise PieceReturnError("receivable_adjustment_invalid")
        if status != "confirmed" and raw != 0:
            raise PieceReturnError("unconfirmed_receivable_adjustment_forbidden")
    if status == "confirmed" and amount is None:
        raise PieceReturnError("confirmed_receivable_adjustment_required")
    return amount


def normalized_outcomes(
    outcomes: Iterable[dict[str, Any]], *, returned_quantity: int
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in outcomes:
        if not isinstance(raw, Mapping):
            raise PieceReturnError("slice_return_outcome_kind_invalid")
        kind = str(raw.get("outcome_kind") or "").strip()
        if kind not in OUTCOME_KINDS:
            raise PieceReturnError("slice_return_outcome_kind_invalid")
        if kind in seen:
            raise PieceReturnError("slice_return_outcome_kind_duplicated")
        seen.add(kind)
        quantity = whole_quantity(raw.get("quantity"), error="slice_return_outcome_quantity_invalid")
        inventory_event_ref = str(raw.get("inventory_event_ref") or "").strip()
        if kind == "restocked_saleable" and not inventory_event_ref:
            raise PieceReturnError(
                "restocked_saleable_requires_inventory_owner_event"
            )
        normalized.append(
            {
                "outcome_kind": kind,
                "quantity": quantity,
                "inventory_event_ref": inventory_event_ref,
                "notes": str(raw.get("notes") or "").strip(),
            }
        )
    if not normalized or sum(item["quantity"] for item in normalized) != returned_quantity:
        raise PieceReturnError("slice_return_outcome_total_mismatch")
    if "pending_inspection" in seen and len(seen) > 1:
        raise PieceReturnError("pending_inspection_cannot_mix_with_final_outcomes")
    return normalized


async def _source_returns(ledger, existing, customer, codes):
    excluded = {doc["name"] for _, doc in existing if doc.get("is_return")}
    details = {row["name"] for dt, doc in existing if dt == "Delivery Note" and doc.get("is_return")
               for row in doc["items"]}
    if details:
        credits = await ledger.return_invoice_lines(customer=customer, item_codes=codes,
                                                   delivery_details=details, returns_only=True)
        excluded.update(row["name"] for row in credits)
    return excluded


async def available_origins(ledger, *, customer, customer_known, codes, unit, reference, return_date, needed,
                            source_label, delivery_names, tracking, date_hint, batch_no, invoice_name, label_for_origin=None, message_id=None):
    if tracking:
        matched = {row["name"] for row in await ledger.delivery_waybills([tracking])
                   if row.get("customer") == customer and not row.get("is_return")}
        if delivery_names:
            matched &= set(delivery_names)
        if not matched:
            return [], "return_origin_missing"
        delivery_names = matched
        if reference and reference["doctype"] == "Delivery Note" and reference["name"] not in matched:
            return [], "return_origin_missing"
    if not codes or not customer_known:
        return [], "return_origin_missing"
    query = dict(customer=customer, item_codes=codes, stock_unit=unit, before=return_date,
                 delivery_names=delivery_names, date_hint=date_hint, batch_no=batch_no)
    migrated = {}
    async def source_returns(label, ref, *, candidate=False):
        existing = await ledger.source_documents(label)
        if not any(dt in {"Delivery Note", "Sales Invoice"} and doc.get("is_return") for dt, doc in existing):
            match = await migrated_piece_returns.find_receipt(ledger, message_id, ref, candidate=candidate)
            if match:
                migrated_piece_returns.require(not existing)
                receipt, _ = match
                migrated[return_origin.reference_key(ref)] = receipt["name"]
                existing = [("Delivery Note", receipt)]
        return await _source_returns(ledger, existing, customer, codes)

    excluded = await source_returns(source_label, reference) if source_label else set()
    rows = await return_origin.read_origins(
        ledger, **query, needed=0 if label_for_origin else needed, reference=reference, excluded=excluded,
    )
    if label_for_origin:
        eligible = []
        for row in rows:
            if row["remaining_quantity_before"] >= needed:
                eligible.append(row)
                continue
            # Replaying a full return may leave zero available. Only disregard the
            # documents posted by this same source for this particular original line.
            if row["sold_quantity"] < needed:
                continue
            ref = row["return_origin"]
            own = await source_returns(label_for_origin(ref), ref, candidate=True)
            if own:
                eligible.extend(await return_origin.read_origins(ledger, **query, needed=needed, reference=ref, excluded=own))
        rows = eligible
    if tracking or delivery_names:
        rows = [row for row in rows if row["doctype"] == "Delivery Note" and row["name"] in delivery_names]
    if invoice_name:
        rows = [row for row in rows if any(invoice["name"] == invoice_name for invoice in row["invoice_lines"])]
        for row in rows:
            row["invoice_lines"] = [invoice for invoice in row["invoice_lines"] if invoice["name"] == invoice_name]
    for row in rows:
        receipt = migrated.get(return_origin.reference_key(row["return_origin"]))
        if receipt:
            row["migrated_return_receipt"] = receipt
    return rows, None if len(rows) == 1 else ("return_origin_ambiguous" if rows else "return_origin_missing")


def received_rows(native, *, case_kind, order_ids, start, end):
    orders = {int(value) for value in order_ids} if order_ids is not None else None
    found = []
    for case in native:
        if case.case_kind != case_kind or case.lifecycle_status == "closed" or not case.items or not case.sources:
            continue
        received = [event.event_at.date() for event in case.events if event.event_type == "received_pending_weigh"]
        if not received:
            continue
        day = received[-1]
        order_id = case.order_links[0].sales_order_id if case.order_links else None
        if (start and day < start) or (end and day > end) or (orders is not None and order_id not in orders):
            continue
        source = case.sources[0]
        facts = json.loads(source.payload_json or "{}")
        outcomes = tuple(SimpleNamespace(outcome_kind=kind, quantity=Decimal(quantity))
                         for kind, quantity in sorted((facts.get("outcomes") or {}).items()))
        found.append(return_origin.ReceivedReturn(
            case=case, sales_order_id=order_id, received_on=day, item=case.items[0], source=source, outcomes=outcomes,
        ))
    found.sort(key=lambda row: (row.received_on, row.case.id))
    return found


def present_rows(found, *, source_fields):
    output = []
    for row in found:
        case, facts = row.case, json.loads(row.source.payload_json or "{}")
        details = facts.get("outcome_details") or {}
        returned = int(row.item.claimed_quantity)

        def outcome(kind: str, quantity: int) -> SimpleNamespace:
            detail = details.get(kind) or {}
            return SimpleNamespace(outcome_kind=kind, quantity=quantity, notes=str(detail.get("notes") or ""),
                                   inventory_event_ref=str(detail.get("inventory_event_ref") or ""))

        output.append(SimpleNamespace(
            id=int(case.id), sales_order_id=row.sales_order_id, return_date=row.received_on, returned_quantity=returned,
            return_origin=facts.get("return_origin"), customer_party_id=facts.get("customer_party_id"), spec=row.item.spec,
            status="pending_inspection" if case.lifecycle_status == "received_pending_weigh" else "resolved",
            receivable_adjustment=case.financial_adjustment_amount,
            receivable_adjustment_status=case.financial_adjustment_status,
            source_kind=row.source.source_role, source_ref=str(facts.get("source_ref") or ""),
            **source_fields(row.source),
            source_document_id=facts.get("source_document_id"), notes=case.notes, confirmed_by=case.created_by,
            confirmed_at=case.created_at, created_at=case.created_at,
            outcomes=[outcome(result.outcome_kind, int(result.quantity)) for result in row.outcomes]
            or [outcome("pending_inspection", returned)],
        ))
    return output


def as_dict(row: Any, *, source_fields) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "sales_order_id": row.sales_order_id,
        "return_origin": row.return_origin,
        "return_date": row.return_date,
        "returned_quantity": int(row.returned_quantity),
        "status": row.status,
        "receivable_adjustment": row.receivable_adjustment,
        "receivable_adjustment_status": row.receivable_adjustment_status,
        "source_kind": row.source_kind,
        "source_ref": row.source_ref,
        **source_fields,
        "source_document_id": row.source_document_id,
        "notes": row.notes,
        "confirmed_by": row.confirmed_by,
        "confirmed_at": row.confirmed_at,
        "outcomes": [
            {
                "outcome_kind": item.outcome_kind,
                "quantity": int(item.quantity),
                "inventory_event_ref": item.inventory_event_ref,
                "notes": item.notes,
            }
            for item in row.outcomes
        ],
    }


def order_projection(rows, *, return_kind, serialize):
    grouped: dict[int, list[Any]] = defaultdict(list)
    for row in rows:
        if row.sales_order_id is not None:
            grouped[int(row.sales_order_id)].append(row)
    result: dict[int, dict[str, Any]] = {}
    for order_id, return_rows in grouped.items():
        confirmed_adjustment = sum(
            (
                Decimal(str(row.receivable_adjustment or 0))
                for row in return_rows
                if row.receivable_adjustment_status == "confirmed"
            ),
            Decimal("0"),
        )
        events = []
        for row in return_rows:
            event = serialize(row)
            event.update(
                {
                    "return_kind": return_kind,
                    "business_date": row.return_date,
                    "quantity": int(row.returned_quantity),
                    "weight_g": None,
                    "receivable_adjustment": (
                        row.receivable_adjustment
                        if row.receivable_adjustment_status == "confirmed"
                        else None
                    ),
                    "receivable_adjustment_pending": (
                        row.receivable_adjustment_status == "pending"
                    ),
                }
            )
            events.append(event)
        result[order_id] = {
            "return_count": len(return_rows),
            "return_quantity": sum(int(row.returned_quantity) for row in return_rows),
            "return_weight_g": None,
            "receivable_return_adjustment": confirmed_adjustment,
            "receivable_adjustment_pending_count": sum(
                row.receivable_adjustment_status == "pending" for row in return_rows
            ),
            "return_events": events,
        }
    return result


def stock_line(origin, *, batch_no, returned, outcomes, order_view):
    return {
        "sales_order_id": origin["sales_order_id"], "return_origin": origin["return_origin"],
        "return_item_code": origin["item_code"], "return_batch": batch_no or origin.get("batch_no"),
        "return_rate": (str(Decimal(str(origin["rate"])) / Decimal(str(origin["conversion_factor"])))
                        if origin.get("rate") is not None else None),
        "return_invoice_lines": origin["invoice_lines"],
        "returned_quantity": returned,
        "outcomes": [[item["outcome_kind"], int(item["quantity"])] for item in outcomes],
        "sold_quantity": origin["sold_quantity"], "remaining_quantity": origin["remaining_quantity_before"],
        "sales_document_id": None, "customer_name": origin["customer"], "order_view": order_view,
    }


def validate_document(doc, *, item_kind):
    from backend.kernel.runtime.public import Violation

    if doc.header.get("failure"):
        return [Violation(invariant="validate", code=str(doc.header["failure"]))]
    if doc.business_date is None:
        return [Violation(invariant="validate", code="return_date_missing")]
    if not doc.lines:
        code = doc.header.get("origin_error") or "return_origin_missing"
        return [Violation(invariant="I5", code=code, item_kind=item_kind,
                          risk_code="formal_relation_ambiguous")]
    line = doc.lines[0]
    if not 0 < line["returned_quantity"] <= line["remaining_quantity"]:
        return [Violation(invariant="I5", code="paired_flow_exceeds_origin", item_kind=item_kind,
                          detail=f"{line['returned_quantity']} > {line['remaining_quantity']}")]
    if not line["order_view"].get("treatment_state") and not line["sales_order_id"]:
        return [Violation(invariant="I5", code="return_origin_warehouse_unconfirmed", item_kind=item_kind)]
    return []


def write_received(connection, *, line, header, source, unit, identity, prior, received_at):
    from . import return_writes as returns

    view = line["order_view"]
    confirmed = header["receivable_adjustment_status"] == "confirmed" and header.get("receivable_adjustment")
    outcomes = {kind: Decimal(quantity) for kind, quantity in line["outcomes"] if kind != PENDING}
    actor = header.get("confirmed_by") or "document-kernel"
    return returns.write_received_return(
        connection,
        header={"customer_key": "", "customer_name": line.get("customer_name") or "",
                "product_name": str(view.get("product_name") or ""), "physical_return_mode": "required",
                # 片退货退回当天就按原桶过账（台账移动由单据内核记），库存口径一开始就是已处理。
                "inventory_resolution_status": "applied",
                "financial_adjustment_status": header["receivable_adjustment_status"],
                "financial_adjustment_amount": Decimal(str(header["receivable_adjustment"])) if confirmed else None,
                "notes": header["notes"], "created_by": actor},
        sales_order_id=line["sales_order_id"],
        source=source,
        item={"item_name": str(view.get("product_name") or ""),
              "spec": str(view.get("_formal_product_spec_name") or view.get("spec") or ""),
              "claimed_quantity": Decimal(int(line["returned_quantity"])), "claimed_unit": unit,
              "physical_return_required": True},
        received_at=received_at, outcomes=outcomes, actor=actor,
        native_identity=identity, prior_case_id=prior,
        original=line["return_origin"],
    )


def disposition_moves(quantity, outcomes, *, receipt_location, customer_location, destinations):
    """Receive all pieces first, then post the inspected quantities in their recorded order."""
    yield customer_location, receipt_location, quantity, "return"
    for outcome in outcomes or ():
        kind = str(outcome.outcome_kind or "")
        destination = destinations.get(kind)
        if destination is not None:
            yield receipt_location, destination, outcome.quantity, kind
