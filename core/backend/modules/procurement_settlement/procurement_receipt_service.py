"""Formal procurement-line to material-receipt ownership and allocation gates.

A receipt is a confirmed material move into stock from the material supplier location on the stock ledger
(``stock_moves``, item kind ``material``, item key = material item id).
"""

from __future__ import annotations

from datetime import date
import json
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.procurement.public import receipt_writes as receipts
from backend.modules.trade_core.public import reconciliation_reversal_blockers
from .erpnext_ledger import Ledger, LedgerError, migrated_purchase_record
from .ledger_documents import ledger_business_day, ledger_purchase_lines, ledger_purchase_names, resolve_ledger_purchase


MATERIAL_INVENTORY_INBOUND_EFFECT = "material_inventory_inbound"
# 物料收货 = 从物料供应商库位进库的库存账行（见 ``material_inventory.material_moves``）。
_MATERIAL = "material"
_MATERIAL_SUPPLIER = "material_supplier"


class ProcurementReceiptError(ValueError):
    """The explicit procurement/receipt relation is not formally closed."""


async def _purchase_for_receipt(db, reference):
    """Read receipt facts and normalize the claim key before any allocation."""
    from backend.modules.platform.operations.public import resolve_prior_name
    from .procurement_settlement_service import _resolve_unit_exact

    if not reference:
        raise ProcurementReceiptError("procurement_not_found")
    ledger = Ledger.open()
    try:
        legacy_id = int(reference) if str(reference).isdecimal() else None
        if legacy_id is not None:
            # 老数字标的是一条采购明细，而不是整张应付单。
            targets = await ledger.erp.lookup_legacy_reference(table="procurements", legacy_id=legacy_id)
            matches = {(row["doctype"], row["name"]) for row in targets
                       if row["doctype"] in ("Purchase Invoice", "Purchase Order") and row["docstatus"] == 1}
            if len(matches) != 1:
                raise ProcurementReceiptError("procurement_receipt_purchase_line_not_unique")
            doctype, current = matches.pop()
            doc = await ledger.erp.get(doctype, current)
        else:
            current = await resolve_prior_name(ledger.erp, "Purchase Invoice", str(reference))
            doctype, doc = await resolve_ledger_purchase(ledger, current)
        if doc is None or doc.get("is_return"):
            raise ProcurementReceiptError("procurement_not_found")
        lines = ledger_purchase_lines(doc)
        is_single_line = len(lines) == 1
        if legacy_id is not None:
            lines = [line for line in lines if line.get("bizhub_line_key") == f"procurements:{legacy_id}"]
        if len(lines) != 1:
            raise ProcurementReceiptError("procurement_receipt_purchase_line_not_unique")
        line = lines[0]
        names = set(await ledger_purchase_names(ledger.erp, doctype, doc))
        if prior := doc.get("bizhub_prior_name"):
            names.add(prior)
        if isinstance(reference, str) and not reference.isdecimal():
            names.add(reference)
        key = str(line.get("bizhub_line_key") or "")
        if key.startswith("procurements:") and key.removeprefix("procurements:").isdecimal():
            row_id = int(key.removeprefix("procurements:"))
            # 原单未声明入库存的采购不能因迁移成应付单就获得入库资格。
            old = await migrated_purchase_record(ledger.erp, row_id, doctype=doctype, names=names)
            if old is None:
                raise ProcurementReceiptError("采购来料缺少原行依据")
            if not is_single_line:
                names.clear()  # 共有单号不能用来替单内任一行认领。
            names.add(row_id)
        else:
            old = {}
        prefix, found, code = str(line.get("item_code") or "").partition("BH-M-")
        material_id = int(code) if not prefix and found and code.isdecimal() else None
        unit, _ = await _resolve_unit_exact(db, line["unit"])
        return SimpleNamespace(
            id=legacy_id if legacy_id is not None else doc["name"],
            material_item_id=material_id, quantity_unit_id=unit.id if unit else None,
            quantity=line["quantity"], business_date=ledger_business_day(doc, old.get("business_date")),
            purchase_date=date.fromisoformat(old["purchase_date"]) if old.get("purchase_date") else None,
            goods_received_date=date.fromisoformat(old["goods_received_date"]) if old.get("goods_received_date") else None,
            master_data_status=old["master_data_status"] if old else "resolved",
            inventory_effect=old["inventory_effect"] if old else MATERIAL_INVENTORY_INBOUND_EFFECT,
        ), names
    except LedgerError as exc:
        raise ProcurementReceiptError(str(exc)) from exc
    finally:
        await ledger.close()


def _claim_purchase(row):
    return row.get("procurement_document") or row.get("procurement_id")


def _purchase_reference(identity):
    return {"procurement_id": identity} if isinstance(identity, int) else {"procurement_document": identity}


async def procurement_receipt_reversal_blockers(db: AsyncSession, *, receipt_event_id: int) -> list[dict[str, Any]]:
    """旧 SQLite 采购勾稽分摊表已封存停用，返回空阻断列表。"""
    _ = (db, receipt_event_id)
    return []


async def _confirmed_allocated_for_event(db: AsyncSession, event_id: int) -> Decimal:
    event = await _receipt_view(db, event_id)
    return sum((Decimal(str(row['allocated_quantity'])) for row in await _claim_rows(db)
                if row['receipt_event_id'] in {event.id, *event.aliases}), Decimal(0))


async def procurement_receipt_candidates(
    db: AsyncSession,
    *,
    procurement_id: int | str,
    limit: int = 20,
) -> dict[str, Any]:
    procurement, _ = await _purchase_for_receipt(db, procurement_id)
    reference = _purchase_reference(procurement.id)
    if procurement.material_item_id is None or procurement.quantity_unit_id is None:
        return {**reference, "items": [], "reason": "master_data_unresolved"}
    rows = [row for row in await _receipt_views(db) if row.spec == str(procurement.material_item_id)
            and row.unit_id == procurement.quantity_unit_id]
    rows.sort(key=lambda row: (row.move_date, row.id), reverse=True)
    rows = rows[:max(1, min(100, int(limit)))]
    purchase_date = procurement.goods_received_date or procurement.purchase_date or procurement.business_date
    purchase_quantity = Decimal(str(procurement.quantity or 0))
    items: list[dict[str, Any]] = []
    for event in rows:
        allocated = await _confirmed_allocated_for_event(db, int(event.id))
        remaining = max(Decimal("0"), Decimal(str(event.quantity)) - allocated)
        if remaining <= 0:
            continue
        date_distance = (
            abs((event.move_date - purchase_date).days)
            if isinstance(purchase_date, date)
            else None
        )
        items.append(
            {
                "receipt_event_id": int(event.id),
                "event_date": event.move_date,
                "event_quantity": event.quantity,
                "remaining_quantity": remaining,
                "quantity_unit_id": int(event.unit_id),
                "same_quantity": purchase_quantity > 0 and remaining == purchase_quantity,
                "date_distance_days": date_distance,
                "status": "candidate",
                "formal_link": False,
                "candidate_basis": [
                    "same_material_id",
                    "same_unit_id",
                    *( ["same_quantity"] if purchase_quantity > 0 and remaining == purchase_quantity else [] ),
                    *( ["near_date"] if date_distance is not None and date_distance <= 7 else [] ),
                ],
            }
        )
    items.sort(
        key=lambda item: (
            not bool(item["same_quantity"]),
            item["date_distance_days"] if item["date_distance_days"] is not None else 10**9,
            -int(item["receipt_event_id"]),
        )
    )
    return {
        **reference,
        "items": items,
        "notice": "名称、日期、数量和金额只生成候选；管理端明确确认前不建立正式关系。",
    }


# 新收货没有旧库存行。沿现有采购挂接单存引用，原认领规则仍由采购负责方校验。
from backend.kernel.runtime.public import RecordDocumentOwner, RecordShape, Violation

RECEIPT_ALLOCATION_DOCUMENT = 'procurement_receipt_allocation'
_RECEIPT_FIELDS = {'procurement_id': 'int', 'procurement_document': 'text',
                   'receipt_event_id': 'int', 'allocated_quantity': 'number',
                   'quantity_unit_id': 'int', 'event_date': 'date'}


async def _receipt_views(db):
    from types import SimpleNamespace
    from backend.kernel.runtime.public import document_catalog
    moves = await document_catalog().adapter('material').native_moves(db)
    result = []
    for move in moves:
        if move.from_location != _MATERIAL_SUPPLIER:
            continue
        result.append(SimpleNamespace(id=move.move_id, aliases=set(), document_id=move.document_id,
            spec=move.item_key, quantity=move.quantity, unit_id=move.refs.get('unit_id'), move_date=move.move_date,
            item_kind=_MATERIAL, from_location=_MATERIAL_SUPPLIER, is_cancelled=False))
    return result


async def _receipt_view(db, identity):
    row = next((row for row in await _receipt_views(db) if row.id == identity or identity in row.aliases), None)
    if row is None:
        raise ProcurementReceiptError('receipt_event_not_confirmed_inbound')
    return row


async def _claim_rows(db, *, include_cancelled=False):
    _ = (db, include_cancelled)
    return []


async def receipt_allocations_for_events(db, event_ids, *, include_cancelled=False):
    identities = set(map(int, event_ids))
    for event in await _receipt_views(db):
        aliases = {event.id, *event.aliases}
        if identities & aliases:
            identities.update(aliases)
    return [row for row in await _claim_rows(db, include_cancelled=include_cancelled)
            if row['receipt_event_id'] in identities]


async def _check_claim(db, line, *, exclude_document_id=None):
    purchase, names = await _purchase_for_receipt(db, _claim_purchase(line))
    event = await _receipt_view(db, int(line['receipt_event_id']))
    if purchase.inventory_effect != MATERIAL_INVENTORY_INBOUND_EFFECT:
        raise ProcurementReceiptError('procurement_inventory_effect_not_material_inbound')
    if purchase.master_data_status != 'resolved':
        raise ProcurementReceiptError('procurement_master_data_unresolved')
    facts = receipts.LineFacts(purchase.id, purchase.material_item_id, purchase.quantity_unit_id, purchase.quantity)
    received = receipts.ReceiptFacts(event.id, int(event.spec), event.unit_id, event.quantity)
    amount, ordered, available = receipts.validate_receipt(facts, received, line['allocated_quantity'], int(line['quantity_unit_id']))
    claims = [row for row in await _claim_rows(db) if row.get('document_id') != exclude_document_id]
    aliases = {event.id, *event.aliases}
    held = sum((Decimal(str(row['allocated_quantity'])) for row in claims
                if _claim_purchase(row) in names and row['receipt_event_id'] in aliases), Decimal(0))
    line_total = sum((Decimal(str(row['allocated_quantity'])) for row in claims if _claim_purchase(row) in names), Decimal(0))
    event_total = sum((Decimal(str(row['allocated_quantity'])) for row in claims if row['receipt_event_id'] in aliases), Decimal(0))
    receipts.validate_limits(ordered, available, held, line_total, event_total, amount)
    return event


class ProcurementReceiptAllocationOwner(RecordDocumentOwner):
    shape = RecordShape(doc_type=RECEIPT_ALLOCATION_DOCUMENT, model=None,
                        table_name="procurement_receipt_allocations",
                        fields=_RECEIPT_FIELDS, date_field='event_date')

    async def lines(self, db, payload, ctx):
        return [{key: payload.get(key) for key in self.shape.fields}]

    def header(self, payload, ctx):
        return {key: payload.get(key) for key in ('source_kind','source_ref','notes','confirmed_by','legacy_allocation_id')}

    async def validate(self, db, doc, prior):
        violations = await super().validate(db, doc, prior)
        for line in doc.lines:
            try:
                await _check_claim(db, line, exclude_document_id=prior.document_id if prior else None)
            except (ProcurementReceiptError, receipts.ReceiptWriteError) as exc:
                violations.append(Violation(invariant='receipt_allocation', code=str(exc), mode='block'))
        return violations

    async def materialize(self, db, document_id, doc, prior_rows):
        return {'legacy_rows': [], 'lines_snapshot': [dict(line) for line in doc.lines]}

    async def dematerialize(self, db, document_id, rows):
        return None


async def create_procurement_receipt_allocation(db, *, procurement_id, receipt_event_id, allocated_quantity,
        quantity_unit_id, source_kind='management_confirmed', source_ref='', notes='', confirmed_by='management', commit=True):
    from backend.kernel.runtime.public import DocumentCommand, DocumentKernelError, SourceKey, document_intake
    purchase, names = await _purchase_for_receipt(db, procurement_id)
    event = await _receipt_view(db, int(receipt_event_id))
    old = next((row for row in await _claim_rows(db, include_cancelled=True)
                if _claim_purchase(row) in names and row['receipt_event_id'] in {event.id, *event.aliases}), None)
    legacy_id = old['allocation_id'] if old and old['allocation_id'] > 0 else None
    identity = _claim_purchase(old) if old else purchase.id
    payload = dict(**_purchase_reference(identity), receipt_event_id=event.id,
        allocated_quantity=str(allocated_quantity), quantity_unit_id=quantity_unit_id, event_date=event.move_date,
        source_kind=source_kind, source_ref=source_ref, notes=notes, confirmed_by=confirmed_by, legacy_allocation_id=legacy_id)
    ref = f'legacy:{legacy_id}' if legacy_id else f'{identity}:{event.id}'
    command = DocumentCommand(doc_type=RECEIPT_ALLOCATION_DOCUMENT, source=SourceKey('alloc', ref), payload=payload,
        idempotency_key=f'receipt-allocation:{ref}:{allocated_quantity}', actor=confirmed_by, reason=notes)
    preview = await document_intake(db, command)
    errors = [v.code for v in preview.violations if v.mode != 'report']
    if errors:
        raise ProcurementReceiptError(';'.join(errors))
    _ = commit
    raise DocumentKernelError('legacy_document_store_retired', '旧 SQLite 单据表已封存停用，请走 ERPNext 原生单据路径')


async def reverse_procurement_receipt_allocation(db, *, procurement_id, allocation_id, reversed_by, notes='', commit=True):
    from backend.kernel.runtime.public import DocumentKernelError
    row = next((r for r in await _claim_rows(db, include_cancelled=True) if r['allocation_id'] == allocation_id), None)
    if row is None:
        raise ProcurementReceiptError('procurement_receipt_allocation_not_found')
    if str(_claim_purchase(row)) != str(procurement_id):
        _, names = await _purchase_for_receipt(db, procurement_id)
    else:
        names = {_claim_purchase(row)}
    if _claim_purchase(row) not in names:
        raise ProcurementReceiptError('procurement_receipt_allocation_owner_conflict')
    if row['status'] == 'reversed':
        return {'allocation_id': allocation_id, 'status': 'reversed'}
    _ = (reversed_by, notes, commit)
    raise DocumentKernelError('legacy_document_store_retired', '旧 SQLite 单据表已封存停用，请走 ERPNext 原生单据路径')
