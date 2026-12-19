"""按量台账（``stock_moves``）的单据内核端口：通用基类与物料端口（只供内核调用）。

- :class:`StockMoveLedgerAdapter`：一个物品类别在 ``stock_moves`` 上的读取、记账、作废与回填挂单。
  数量为正整数；库位来自 ``locations``；作废只打标记。行由通用库存账落（``inventory.stock_ledger``）。
  企业自己的物品类别继承它，按需声明随行引用列、派生缓存与旧台账条目。
- :class:`MaterialLedgerAdapter`（``material``，按量、带单位）：数量可带小数并记单位。写前校验
  在物料单据 Owner，记账与作废后按月盘基准复核余额（内核 I6 不认月盘基准，对物料只宜配成
  ``report``）；作废收货先撤采购认领。库位表的写入仍由其负责方经 :mod:`.policy` 交进来。
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any, Iterable, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import PostedMove

from .material_inventory_event_service import (
    release_material_receipt_allocations,
)
from .material_moves import MATERIAL_VIRTUAL_LOCATIONS
from .erpnext_stock_adapter import ErpStockAdapter

DOCUMENT_SOURCE_MODEL = "business_document"


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value if value is not None else 0))


async def attach_moves(db: AsyncSession, model: Any, move_ids: Sequence[int], document_id: int, version: int | None) -> int:
    """旧 SQLite 库存回填挂单已封存停用，返回 0。"""
    _ = (db, model, move_ids, document_id, version)
    return 0


async def document_source_message_id(db: AsyncSession, document_id: int) -> int | None:
    """旧 SQLite 单据头表已封存停用，返回 None。"""
    _ = (db, document_id)
    return None


def stock_move_posted(row: Any, item_kind: str | None = None) -> PostedMove:
    return PostedMove(
        move_id=int(row.id),
        item_kind=item_kind or str(row.item_kind),
        item_key=str(row.spec),
        from_location=str(row.from_location),
        to_location=str(row.to_location),
        quantity=Decimal(int(row.quantity)),
        weight_g=None if row.weight_g is None else _decimal(row.weight_g),
        move_date=row.move_date,
        document_id=row.document_id,
        party_id=row.party_id,
        line_key=str(row.source_line_key or ""),
        sort_key=int(row.id),
        qty_after=None if row.qty_after_move is None else Decimal(int(row.qty_after_move)),
    )


class StockMoveLedgerAdapter(ErpStockAdapter):
    """按量台账（``stock_moves``）的一个物品类别。"""

    unit_tracked = False
    # 移动行上随单据行 refs 一并记下的引用列（企业的物品类别按需声明，如来源编号）。
    ref_columns: tuple[str, ...] = ()

    def __init__(self, item_kind: str, *, table_item_kind: str | None = None) -> None:
        self.item_kind = item_kind
        # 目录里的物品类别与表里 ``stock_moves.item_kind``/``locations.item_kind`` 的取值。
        self.table_item_kind = table_item_kind or item_kind

    def _posted(self, row: Any) -> PostedMove:
        return stock_move_posted(row, self.item_kind)

    async def virtual_locations(self, db: AsyncSession) -> frozenset[str]:
        _ = db
        return frozenset({"erpnext_opening", "erpnext_external"})

    async def attach(
        self, db: AsyncSession, move_ids: Sequence[int], *, document_id: int, version: int
    ) -> int:
        _ = (db, move_ids, document_id, version)
        return 0

    async def refresh_derived(self, db: AsyncSession, item_keys: Iterable[str]) -> None:
        """按量台账默认没有派生缓存列（有派生缓存的物品类别在子类重算）。"""

        return None


class MaterialLedgerAdapter(StockMoveLedgerAdapter):
    """物料（``stock_moves`` 的 ``material`` 类别）：数量可带小数、记单位（单据行 refs 的 ``unit_id``）。"""

    # 余额要从月盘底数起、按单位换算才对：记账和作废后由本端口复核。
    owner_checks_balance = True

    def __init__(self) -> None:
        super().__init__("material")

    def _posted(self, row: Any) -> PostedMove:
        quantity = _decimal(row.quantity)
        # 读回的数带尾零（2.5000000000），照单据行的写法给（2.5、100）。
        quantity = quantity.normalize() if quantity % 1 else quantity.quantize(Decimal(1))
        return replace(stock_move_posted(row, self.item_kind), quantity=quantity)

    async def virtual_locations(self, db: AsyncSession) -> frozenset[str]:
        return frozenset(MATERIAL_VIRTUAL_LOCATIONS) | {"erpnext_opening", "erpnext_external"}

    async def before_replace(self, db, document_id, lines):
        # 已有采购认领仍由采购 Owner 处理，直接基于原生移动判定变更。
        from collections import Counter
        def signature(move):
            return (move.item_key, move.from_location, move.to_location, Decimal(str(move.quantity)), move.refs.get('unit_id'))
        wanted = Counter(signature(line) for line in lines if line.item_kind == self.item_kind)
        current = await self.document_moves(db, document_id)
        previous = Counter(signature(move) for move in current)
        if previous != wanted:
            receipts = [move.move_id for move in current if move.from_location == 'material_supplier']
            await release_material_receipt_allocations(db, receipts, reason='原生库存整单更正或撤账', actor='document-kernel')
