"""Read services for the formal raw-material module."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .policy import material_policy


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _stocktake_out(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "period_month": row.period_month,
        "location_key": row.location_key,
        "item_id": row.item_id,
        "item_name": row.item.canonical_name if row.item else "",
        "unit": row.unit,
        "opening_qty": row.opening_qty,
        "purchase_qty": row.purchase_qty,
        "usage_qty": row.usage_qty,
        "transfer_out_qty": row.transfer_out_qty,
        "transfer_in_qty": row.transfer_in_qty,
        "closing_qty": row.closing_qty,
        "formula_diff": row.formula_diff,
        "notes": row.notes,
        "status": row.status,
        "source_record_key": row.source_record_key,
        "source_evidence_id": row.source_evidence_id,
        "import_batch_id": row.import_batch_id,
        "confirmed_at": row.confirmed_at,
        "created_at": row.created_at,
    }


def _receipt_out(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "receipt_date": row.receipt_date,
        "location_key": row.location_key,
        "item_id": row.item_id,
        "item_name": row.item.canonical_name if row.item else "",
        "unit": row.unit,
        "quantity": row.quantity,
        "supplier_name": row.supplier_name,
        "notes": row.notes,
        "status": row.status,
        "source_record_key": row.source_record_key,
        "source_evidence_id": row.source_evidence_id,
        "import_batch_id": row.import_batch_id,
        "created_at": row.created_at,
    }


async def get_material_overview(db: AsyncSession) -> dict[str, Any]:
    """旧 SQLite 原材料总览表已封存停用；返回空摘要并保留模块契约。"""
    _ = db
    return {
        "summary": {
            "item_count": 0,
            "active_item_count": 0,
            "stocktake_count": 0,
            "receipt_count": 0,
            "event_count": 0,
            "issue_count": 0,
            "latest_month": None,
            "latest_receipt_date": None,
        },
        "locations": [],
        "recent_stocktakes": [],
        "recent_receipts": [],
        "issues": [],
        "contract": material_policy().materials_contract(),
    }


async def get_material_issues(db: AsyncSession, limit: int = 100) -> list[dict[str, Any]]:
    """旧 SQLite 原材料月盘异常表已封存停用，返回空列表。"""
    _ = (db, limit)
    return []
