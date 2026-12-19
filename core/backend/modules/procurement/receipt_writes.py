"""到货认领的货品、单位和数量校验。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.modules.trade_core.public import allocation_exceeded


class ReceiptWriteError(RuntimeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LineFacts:
    """被认领的采购明细：货品、单位、采购数量；``receivable`` 为假时拒绝（原因码由调用方给）。"""

    line_id: int
    item_id: int | None
    unit_id: int | None
    quantity: Decimal
    receivable: bool = True
    refusal: str = "procurement_not_receivable"
    # 调用方声明的超收容差：只放宽这张明细自己的上限，累计认领仍不超过 数量 + 容差。
    tolerance: Decimal = Decimal("0")


@dataclass(frozen=True)
class ReceiptFacts:
    """认领的入库流水：货品、单位、入库数量；``confirmed_inbound`` 为假时拒绝。"""

    event_id: int
    item_id: int | None
    unit_id: int | None
    quantity: Decimal
    confirmed_inbound: bool = True


def _positive(value: Any, code: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ReceiptWriteError(f"{code}_invalid") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise ReceiptWriteError(f"{code}_must_be_positive")
    return parsed


def validate_receipt(line, receipt, quantity, quantity_unit_id):
    amount = _positive(quantity, "allocated_quantity")
    if not receipt.confirmed_inbound:
        raise ReceiptWriteError("receipt_event_not_confirmed_inbound")
    if not line.receivable:
        raise ReceiptWriteError(line.refusal)
    if line.item_id is None or line.unit_id is None:
        raise ReceiptWriteError("procurement_material_or_unit_missing")
    if int(line.item_id) != int(receipt.item_id or -1):
        raise ReceiptWriteError("procurement_receipt_material_conflict")
    if int(line.unit_id) != int(quantity_unit_id) or int(receipt.unit_id or -1) != int(quantity_unit_id):
        raise ReceiptWriteError("procurement_receipt_unit_conflict")
    line_quantity = _positive(line.quantity, "procurement_quantity")
    receipt_quantity = _positive(receipt.quantity, "receipt_event_quantity")
    return amount, line_quantity, receipt_quantity


def validate_limits(line_quantity, receipt_quantity, held, line_allocated, receipt_allocated, amount, *, tolerance=Decimal('0')):
    if allocation_exceeded(line_quantity + held, line_allocated, amount, tolerance=tolerance):
        raise ReceiptWriteError('procurement_receipt_overallocated')
    if allocation_exceeded(receipt_quantity + held, receipt_allocated, amount):
        raise ReceiptWriteError('receipt_event_overallocated')


__all__ = [
    "LineFacts",
    "ReceiptFacts",
    "ReceiptWriteError",
    "validate_receipt",
    "validate_limits",
]
