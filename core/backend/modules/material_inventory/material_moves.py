"""物料移动的库位：收/退从对方虚拟库位进，领/废出到对方虚拟库位，调拨两头是实库位（``locations.key``）。

同 Odoo 的 Partner/Vendors、Virtual/Scrap 库位：虚拟库位是 ``locations`` 里物料类别、``usage=virtual`` 的行。
"""

from __future__ import annotations


MATERIAL = "material"
MATERIAL_SUPPLIER = "material_supplier"
MATERIAL_RETURNED = "material_returned"
MATERIAL_CONSUMED = "material_consumed"
MATERIAL_SCRAPPED = "material_scrapped"
# 键 → 显示名
MATERIAL_VIRTUAL_LOCATIONS = {
    MATERIAL_SUPPLIER: "物料供应商",
    MATERIAL_RETURNED: "物料退回",
    MATERIAL_CONSUMED: "物料领用",
    MATERIAL_SCRAPPED: "物料报废",
}
_MATERIAL_ORIGIN = {"receipt": MATERIAL_SUPPLIER, "return": MATERIAL_RETURNED}
_MATERIAL_SINK = {"usage": MATERIAL_CONSUMED, "scrap": MATERIAL_SCRAPPED}


def material_move_endpoints(event_type: str, from_location: str | None, to_location: str | None) -> tuple[str, str]:
    """登记口径（类型 + 实库位）→ 移动的起止库位。"""

    return (
        from_location or _MATERIAL_ORIGIN.get(event_type, MATERIAL_SUPPLIER),
        to_location or _MATERIAL_SINK.get(event_type, MATERIAL_CONSUMED),
    )


def material_event_type(from_location: str, to_location: str) -> str:
    """移动的起止库位 → 登记类型（收、退、领、废、调拨）。"""

    origin = {value: key for key, value in _MATERIAL_ORIGIN.items()}.get(from_location)
    sink = {value: key for key, value in _MATERIAL_SINK.items()}.get(to_location)
    if origin and sink:
        raise ValueError(f"material_move_unsupported:{from_location}->{to_location}")
    return origin or sink or "transfer"


__all__ = [
    "MATERIAL",
    "MATERIAL_CONSUMED",
    "MATERIAL_RETURNED",
    "MATERIAL_SCRAPPED",
    "MATERIAL_SUPPLIER",
    "MATERIAL_VIRTUAL_LOCATIONS",
    "material_event_type",
    "material_move_endpoints",
]
