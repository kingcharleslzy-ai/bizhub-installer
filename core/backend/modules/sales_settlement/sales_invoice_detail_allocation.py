"""开出发票有没有分到销售单（税票负责方每轮重放前先问，分过就不必再解析明细）。

按运单、日期把开票明细分到本地老出货的那套分法已退役（过渡清单第 240 行）：开票分配改看 ERPNext 增值税发票分配。
"""

from __future__ import annotations

from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession


class _InvoiceIdentity(Protocol):
    normalized_invoice_number: str
    own_company_tax_id: str


async def issued_tax_invoice_is_allocated(db: AsyncSession, *, tax_invoice: _InvoiceIdentity) -> bool:
    """这张开出发票是不是已经分到过销售单（来源每轮重放前先问，分过就不必再解析明细）。"""

    from .sales_settlement_service import _active_invoice_allocated_total

    from .sales_settlement_service import _invoice_view_for_number
    owner=await _invoice_view_for_number(db,tax_invoice.normalized_invoice_number,tax_invoice.own_company_tax_id)
    return owner is not None and await _active_invoice_allocated_total(db,owner.invoice_ref)>0


__all__ = ["issued_tax_invoice_is_allocated"]
