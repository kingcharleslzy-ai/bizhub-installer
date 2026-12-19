"""物料单据 ``material_inventory_event`` 的 Owner（``cutover=kernel``）：物料收/领/退/转/废的唯一写入路。

一张单据的每行是一笔物料移动，落在通用库存账 ``stock_moves``（物品类别 ``material``，由台账端口写，
作废打标记）。行就是库存账的列：日期、物料（品目号）、数量、单位、从哪、到哪（库位键）；收/退/领/废的
对方是物料虚拟库位（``material_moves``）。入参仍可用登记口径（类型 + 库位号），这里换成库位键。
``materialize`` 不另写域表行；备注、来源说明留在单据表头。写前校验（单位、盘点基准、余额不为负）见
``material_inventory_event_service.check_material_move``。
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import (
    ROW_REFS_KEY,
    DocumentCommand,
    DocumentKernelError,
    MoveLine,
    RecordDocumentOwner,
    RecordShape,
)
from .policy import material_policy

from .material_moves import MATERIAL, material_move_endpoints

MATERIAL_INVENTORY_EVENT = "material_inventory_event"
FIELDS = {
    "move_date": "date",
    "spec": "text",
    "quantity": "number",
    "unit_id": "int",
    "from_location": "text",
    "to_location": "text",
}


MATERIAL_EVENT_SHAPE = RecordShape(
    doc_type=MATERIAL_INVENTORY_EVENT,
    model=None,
    table_name="stock_moves",
    fields=FIELDS,
    date_field="move_date",
)


async def _location_keys(db: AsyncSession, ids: set[int]) -> dict[int, str]:
    _ = db
    if not ids:
        return {}
    from .stock_move_ledger import MaterialLedgerAdapter
    return {
        int(row["id"]): str(row["key"])
        for _, row in await MaterialLedgerAdapter.active_material_locations()
        if int(row["id"]) in ids
    }


class MaterialInventoryEventOwner(RecordDocumentOwner):
    """payload = 登记口径（日期、类型、物料、数量、单位、库位号），或页面编辑的 ``page_lines``（库存账口径）。"""

    shape = MATERIAL_EVENT_SHAPE

    async def lines(self, db, payload, ctx):
        from_id, to_id = payload.get("from_location_id"), payload.get("to_location_id")
        ids = {int(value) for value in (from_id, to_id) if value is not None}
        keys = await _location_keys(db, ids)
        if len(keys) != len(ids):
            raise DocumentKernelError("material_location_not_formal", risk_code="master_data_ambiguous")
        from_location, to_location = material_move_endpoints(
            str(payload.get("event_type") or "").strip(),
            keys[int(from_id)] if from_id is not None else None,
            keys[int(to_id)] if to_id is not None else None,
        )
        return [{
            "move_date": payload.get("event_date"),
            "spec": str(payload.get("item_id") or ""),
            "quantity": payload.get("quantity"),
            "unit_id": payload.get("quantity_unit_id"),
            "from_location": from_location,
            "to_location": to_location,
        }]

    def header(self, payload, ctx):
        header = {"message_id": int(ctx.source.ref.split(":", 1)[0]) if ctx.source.kind == "msg" else None}
        for key in ("source_kind", "notes"):
            if payload.get(key) not in (None, ""):
                header[key] = str(payload[key])
        if payload.get("master_data_resolution_event_id") is not None:
            header["master_data_resolution_event_id"] = int(payload["master_data_resolution_event_id"])
        return header

    def moves(self, doc) -> list[MoveLine]:
        return [
            MoveLine(
                item_kind=MATERIAL,
                item_key=str(line["spec"]),
                line_key=line["line_key"],
                from_location=str(line["from_location"]),
                to_location=str(line["to_location"]),
                quantity=Decimal(line["quantity"]),
                weight_g=None,
                move_date=doc.business_date,
                refs={"unit_id": int(line["unit_id"])} if line.get("unit_id") else {},
            )
            for line in doc.lines
        ]

    async def materialize(self, db, document_id, doc, prior_rows):
        # 移动即记录（台账端口写）；备注与来源说明留在表头。
        return {"header_id": None, ROW_REFS_KEY: []}

    async def dematerialize(self, db, document_id, rows) -> None:
        return None  # 台账端口作废本单移动

    async def normalize_candidate(self, db, payload, ctx):
        from pydantic import TypeAdapter, ValidationError

        from .material_inventory_event_service import (
            MaterialInventoryEventError,
            validate_material_event_direction,
        )

        if "page_lines" not in payload:
            payload = dict(payload)
            for field in ("from_location_id", "to_location_id"):
                value = payload.get(field)
                if value is None or not str(value).strip():
                    payload[field] = None
                    continue
                # 库位号必须是整数：宽松的行归一会把坏值吞掉或截断。
                try:
                    payload[field] = TypeAdapter(int).validate_python(value)
                except ValidationError as exc:
                    raise DocumentKernelError(
                        "event_direction_invalid", field, risk_code="business_direction_conflict"
                    ) from exc
            try:
                validate_material_event_direction(
                    str(payload.get("event_type") or "").strip(),
                    from_location_id=payload["from_location_id"], to_location_id=payload["to_location_id"],
                )
            except MaterialInventoryEventError as exc:
                raise DocumentKernelError(str(exc), risk_code=exc.risk_code) from exc
            await material_policy().owner_write_date(db, payload, ctx, "event_date")
        return await super().normalize(db, payload, ctx)

    async def normalize(self, db, payload, ctx):
        from .material_inventory_event_service import MaterialInventoryEventError, check_material_move

        doc = await self.normalize_candidate(db, payload, ctx)
        try:
            for line in doc.lines:
                await check_material_move(
                    db, move_date=doc.business_date, item_id=line["spec"], quantity=line["quantity"],
                    unit_id=line["unit_id"], from_location=line["from_location"], to_location=line["to_location"],
                    check_balance=ctx.target_document_id is None,
                )
        except MaterialInventoryEventError as exc:
            raise DocumentKernelError(str(exc), risk_code=exc.risk_code) from exc
        return doc


__all__ = [
    "MATERIAL_EVENT_SHAPE",
    "MaterialInventoryEventOwner",
]
