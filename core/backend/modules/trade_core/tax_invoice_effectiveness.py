"""Shared eligibility contract for current, effective tax-office invoices."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any


INEFFECTIVE_TAX_INVOICE_STATUS_TOKENS = ("作废", "红冲", "异常", "失控", "CHARGE_OFF")
INEFFECTIVE_TAX_INVOICE_RISK_TOKENS = ("异常", "风险", "失控")


def tax_invoice_is_effective(invoice: Any, *, direction: str | None = None) -> bool:
    """Return whether a tax-office invoice can participate in formal matching."""

    try:
        total_amount = Decimal(str(invoice.total_amount or 0))
    except (InvalidOperation, TypeError, ValueError):
        return False
    status = str(invoice.invoice_status or "").upper()
    risk = str(invoice.risk_level or "")
    return (
        (direction is None or str(invoice.direction or "") == direction)
        and str(invoice.positive_flag or "") == "positive"
        and total_amount > 0
        and not any(
            token in status for token in INEFFECTIVE_TAX_INVOICE_STATUS_TOKENS
        )
        and not any(token in risk for token in INEFFECTIVE_TAX_INVOICE_RISK_TOKENS)
    )


def tax_invoice_receivable_amount(invoice: Any, *, direction: str | None = None) -> Decimal | None:
    """有效税票的有符号应收金额；独立于仅正票可匹配的原合同。

    正式红字标记或负金额均为信用额；档案允许红标正额，故按红标归一。
    只复用现有作废/风险排除，不改变银行或业务匹配资格。
    """
    try:
        amount = Decimal(str(invoice.total_amount or 0))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite() or not amount or (direction is not None and str(invoice.direction or '') != direction):
        return None
    status, risk = str(invoice.invoice_status or '').upper(), str(invoice.risk_level or '')
    if any(token in status for token in INEFFECTIVE_TAX_INVOICE_STATUS_TOKENS) or any(token in risk for token in INEFFECTIVE_TAX_INVOICE_RISK_TOKENS):
        return None
    if str(invoice.positive_flag or '') == 'negative' or amount < 0 or '红字' in status:
        return -abs(amount)
    return amount if tax_invoice_is_effective(invoice, direction=direction) else None
