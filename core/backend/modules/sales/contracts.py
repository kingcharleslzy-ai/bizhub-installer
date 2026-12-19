"""Typed sales evidence contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class InvoiceShipmentCoverage:
    """Reviewed shipment scope on an invoice header, independent of order allocation.

    Signed quantities/amounts represent reviewed corrections, never payments.
    Source metadata preserves the evidence row as received; month/basis are
    explicit reviewed facts and must not be inferred again by a reader.
    """

    coverage_id: str
    business_month: str
    attribution_basis: str
    product: str
    quantity: str
    quantity_unit: str
    amount: str
    source_ref: str
    source_metadata: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "InvoiceShipmentCoverage":
        import re
        from decimal import Decimal, InvalidOperation

        values = dict(payload)
        metadata = values.pop("source_metadata", {})
        if any(not isinstance(value, str) for value in values.values()) or not isinstance(metadata, dict) or any(
            not isinstance(key, str) or not isinstance(value, str) for key, value in metadata.items()
        ):
            raise ValueError("invoice coverage fields must be text")
        item = cls(**values, source_metadata=dict(metadata))
        if not all((item.coverage_id, item.product, item.quantity_unit, item.source_ref, item.attribution_basis)):
            raise ValueError("invoice coverage identity/source required")
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", item.business_month):
            raise ValueError("invoice coverage month invalid")
        try:
            if not Decimal(item.quantity).is_finite() or not Decimal(item.amount).is_finite():
                raise ValueError("invoice coverage measure invalid")
        except InvalidOperation as exc:
            raise ValueError("invoice coverage measure invalid") from exc
        return item

    def to_dict(self) -> dict[str, Any]:
        return {key: getattr(self, key) for key in self.__dataclass_fields__}
