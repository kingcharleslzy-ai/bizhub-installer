"""Shared amendment workflow for confirmed invoice and payment allocations."""

from __future__ import annotations

from .policy import settlement_policy as _policy

from backend.kernel.runtime.public import NumericRangeError, quantize_decimal

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any





MONEY_QUANT = Decimal("0.01")
def _numeric_invalid(exc: ValueError) -> ValueError:
    exc.risk_code = "numeric_closure_failed"  # 写入程序自报的审核原因：金额写错
    return exc


def parse_money(
    value: Any,
    *,
    field: str,
    error_type: type[ValueError],
    allow_zero: bool = False,
    allow_negative: bool = False,
) -> Decimal:
    try:
        parsed = quantize_decimal(value, _policy().money_spec())
    except NumericRangeError as exc:
        raise error_type(str(exc)) from exc
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise _numeric_invalid(error_type(f"{field}_invalid")) from exc
    if parsed is None:
        raise _numeric_invalid(error_type(f"{field}_invalid"))
    invalid_sign = parsed < 0 and not allow_negative
    if not parsed.is_finite() or invalid_sign or (parsed == 0 and not allow_zero):
        raise error_type(f"{field}_must_be_positive")
    return parsed


parse_sales_money = parse_money
