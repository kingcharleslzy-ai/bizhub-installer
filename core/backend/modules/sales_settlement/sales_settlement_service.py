"""Formal sales invoice owner and unified sales settlement projection."""

from __future__ import annotations

from .policy import settlement_policy as _policy

from backend.kernel.runtime.public import DecimalSpec, quantize_decimal
from decimal import ROUND_HALF_EVEN


from decimal import Decimal, InvalidOperation
from typing import Any

from .sales_allocation_amendment_service import parse_sales_money


RATE_SPEC_EVEN = DecimalSpec("sales_settlement_service_rate_spec_even", 6, rounding=ROUND_HALF_EVEN, signed_zero=True)
MONEY_SPEC_EVEN = DecimalSpec("sales_settlement_service_money_spec_even", 2, rounding=ROUND_HALF_EVEN, signed_zero=True)
DECIMAL_4_SPEC_EVEN = DecimalSpec("sales_settlement_service_decimal_4_spec_even", 4, rounding=ROUND_HALF_EVEN, signed_zero=True)

RATE_QUANT = Decimal("0.000001")
INVOICE_MATCHING_MODE_SALES_ORDER = "sales_order"
INVOICE_MATCHING_MODE_CUSTOMER = "customer"
INVOICE_MATCHING_MODES = frozenset(
    {INVOICE_MATCHING_MODE_SALES_ORDER, INVOICE_MATCHING_MODE_CUSTOMER}
)
INVOICE_SOURCE_KINDS = frozenset(
    {"management_confirmed", "trade_ledger_agent", "review_approved", "mail_owner", "office_owner"}
)
ALLOCATION_SOURCE_KINDS = frozenset(
    {
        "management_confirmed",
        "trade_ledger_agent_explicit",
        "trade_ledger_agent_auto",
        "review_approved",
    }
)


class SalesSettlementError(ValueError):
    def __init__(self, message: str = "", *, risk_code: str | None = None) -> None:
        super().__init__(message)
        # 写入程序自报的审核原因，接住异常转成结果的地方原样带出（不再按错误字眼归类）。
        self.risk_code = risk_code


def _money(value: Any, *, field: str, allow_zero: bool = False) -> Decimal:
    return parse_sales_money(
        value,
        field=field,
        error_type=SalesSettlementError,
        allow_zero=allow_zero,
    )




def _rate(value: Any) -> Decimal:
    try:
        parsed = quantize_decimal(Decimal(str(value)), RATE_SPEC_EVEN)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise SalesSettlementError("invoice_tax_rate_invalid") from exc
    if parsed is None or not parsed.is_finite() or parsed < 0 or parsed > 1:
        raise SalesSettlementError("invoice_tax_rate_invalid")
    return parsed


def normalize_invoice_number(value: Any) -> str:
    normalized = _policy().canonical_invoice_number(value)
    if normalized is None:
        raise SalesSettlementError("invoice_number_invalid")
    return normalized


def resolve_own_company_identity(value: Any, tax_id: Any = "") -> tuple[str, str]:
    company = _policy().match_own_company(tax_id, value)
    if company is None:
        raise SalesSettlementError("invoice_issuer_is_not_own_company", risk_code="business_direction_conflict")
    return company.canonical_name, company.tax_id


async def _active_invoice_allocated_total(db, invoice_id):
    from .ledger_documents import invoice_for_ref,invoice_allocated_total
    view=await invoice_for_ref(db,str(invoice_id) if isinstance(invoice_id,str) and ":" in invoice_id else "",None if isinstance(invoice_id,str) and ":" in invoice_id else invoice_id)
    return await invoice_allocated_total(db,view.invoice_ref)


async def _invoice_view_for_number(db, number, issuer_tax_id=None):
    from .ledger_documents import snapshot_documents,invoice_document_view
    found=[]
    for head,body in await snapshot_documents(db,"sales_invoice"):
        line=body.get("document",{}).get("lines",[{}])[0]
        if line.get("normalized_invoice_number")==number:
            view=await invoice_document_view(db,head.id)
            if issuer_tax_id is None or view.issuer_tax_id==issuer_tax_id:
                found.append(view)
    if len(found)>1:
        raise SalesSettlementError("tax_invoice_sales_owner_conflict")
    return found[0] if found else None


def _invoice_state(amount: Decimal, expected: Decimal | None) -> str:
    if amount == 0:
        return "unregistered"
    if expected is None:
        return "allocated_amount_pending"
    if abs(amount - expected) <= _policy().threshold("invoice_match_tolerance"):
        return "complete"
    if amount < expected:
        return "partial"
    return "overallocated"
