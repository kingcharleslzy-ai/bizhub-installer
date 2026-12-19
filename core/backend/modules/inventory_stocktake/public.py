"""Public policy port and activation gate for the generic inventory-stocktake module."""

from __future__ import annotations

from backend.modules.platform.agent_runtime.public import runtime_module_is_enabled as _module_is_enabled

from .policy import InventoryStocktakePolicy

MODULE_ID = "inventory_stocktake"


def module_is_enabled(*, registry=None) -> bool:
    return _module_is_enabled(MODULE_ID, registry=registry)




__all__ = [
    "InventoryStocktakePolicy",
    "stocktake_page_link",
    "module_is_enabled",
]


def __getattr__(name: str):
    raise AttributeError(name)


def stocktake_page_link(points) -> str:
    """实盘待办只携带货品、库位、批号定位，不把结存或默认实盘数塞进链接。"""
    import json
    from urllib.parse import urlencode

    targets = [{key: point.get(key) or '' for key in ('item_code', 'warehouse', 'batch_no', 'location')}
               for point in points]
    return '/inventory/stocktake?' + urlencode({'points': json.dumps(targets, ensure_ascii=False, separators=(',', ':'))})
