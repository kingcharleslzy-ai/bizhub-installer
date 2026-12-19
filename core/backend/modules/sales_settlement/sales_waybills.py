"""运单号 ↔ 销售行的共用读口（T2）：物流认销售、销售看物流的地方都只走它，不再各自查表或抠备注。

- 读出到客户的原生发货单运单栏（``lr_no``）。发货单来源键里带着那张销售单据和客户编号，
  换回这张单据里这家客户的销售行；整库搬迁补成的发货单来源键直接写着老销售行号。
  后到的运单补在原发货单上（库存模块“提交后补运单栏”）。

两种“没认上”要分开：
- 发货单还没建（销售还在值班台办）、或这个号没在任何发货单上：正常的“没有”，回空，由调用方照它自己的路走（物流先挂着等）。
- 账本连不上、读失败：抛 :class:`SalesWaybillUnavailable`，由调用方决定拦住还是降级显示。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.agent_runtime.public import FORMAL_SALES_WAYBILL_LINK_CONFIDENCES

logger = logging.getLogger(__name__)

DELIVERY_NOTE_ORIGIN = "delivery_note"
# 发货单出货日比销售单据业务日晚的余量：只用来缩小要比对的单据范围，不参与判断。
_DOCUMENT_DATE_SLACK = timedelta(days=62)


class SalesWaybillUnavailable(RuntimeError):
    """发货单运单读不到（账本连不上或返回不完整）；不能当成“这个号没有销售”。"""


@dataclass(frozen=True)
class SalesWaybill:
    waybill_no: str
    sales_order_id: int
    origin: str
    confidence: str | None = None
    source_type: str | None = None
    shipment_id: int | None = None
    delivery_note: str | None = None
    shipped_on: str | None = None
    transporter: str | None = None
    source_time: datetime | None = None   # 发货单的出货日和时刻

    @property
    def formal(self) -> bool:
        """正式认定：发货单上的运单。"""
        return self.origin == DELIVERY_NOTE_ORIGIN or (self.confidence or "") in FORMAL_SALES_WAYBILL_LINK_CONFIDENCES


def _normal(value: object) -> str:
    return str(value or "").strip().upper()


async def sales_waybills(
    db: AsyncSession,
    *,
    waybills: Iterable[str] | None = None,
    order_ids: Iterable[int] | None = None,
) -> list[SalesWaybill]:
    """按运单号或销售行找发货单上的对应关系（两个都不给回全部）；发货单读不到抛 :class:`SalesWaybillUnavailable`。"""

    wanted = None if waybills is None else {_normal(value) for value in waybills if _normal(value)}
    orders = None if order_ids is None else {int(value) for value in order_ids}
    if (wanted is not None and not wanted) or (orders is not None and not orders):
        return []
    return await _delivery_note_rows(db, wanted, orders)


async def _delivery_note_rows(db, wanted, orders) -> list[SalesWaybill]:
    from backend.modules.platform.operations.public import legacy_row_of

    _ = db
    found = []
    for note in await delivery_note_logistics_rows(wanted):
        # 整库搬迁写的发货单没有库存直写的来源标签，来源键直接写着老销售行号（同销售应收读法）。
        legacy = legacy_row_of(note.get("bizhub_source_key") or "")
        if legacy is not None and legacy[0] == "sales_orders":
            if orders is None or legacy[1] in orders:
                found.append(_waybill(note, legacy[1]))
    return found


def _waybill(note, order_id) -> SalesWaybill:
    return SalesWaybill(note["lr_no"], order_id, DELIVERY_NOTE_ORIGIN, delivery_note=note["name"],
                        shipped_on=str(note.get("lr_date") or note.get("posting_date") or "") or None,
                        transporter=note.get("transporter") or None, source_time=delivery_note_shipped_at(note))


def delivery_note_shipped_at(note) -> datetime:
    day = date.fromisoformat(str(note["posting_date"])[:10])
    try:
        moment = time.fromisoformat(str(note.get("posting_time") or "00:00:00").split(".")[0].zfill(8))
    except ValueError:
        moment = time()
    return datetime.combine(day, moment)


async def delivery_note_logistics_rows(waybills=None, **scope) -> list[dict]:
    """Read the submitted Delivery Note itself, even when it has no old sales row."""
    from backend.modules.inventory.public.erpnext import delivery_waybills
    from backend.modules.platform.operations.public import LedgerError, LedgerUnavailable

    try:
        return await delivery_waybills(waybills, **scope)
    except (LedgerUnavailable, LedgerError, OSError) as exc:
        raise SalesWaybillUnavailable(f"发货单运单读不到：{exc}") from exc


__all__ = [
    "DELIVERY_NOTE_ORIGIN",
    "SalesWaybill",
    "SalesWaybillUnavailable",
    "delivery_note_logistics_rows",
    "delivery_note_shipped_at",
    "sales_waybills",
]
