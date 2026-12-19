"""库存盘点的企业参数口。

通用接口和盘点卡只认这里声明的口子。企业在自己的模块里交一份参数进来，经运行登记表的
``inventory_stocktake.policy.<模块号>`` 能力取到；最多一家提供，没人提供时没有任何盘点范围。

口子：
- 盘点单簿：这家企业盘哪些范围、哪些行、每行系统数从哪本账来（通用盘点簿
  ``backend.kernel.runtime.stocktake.StocktakeSheets`` 加企业自己的范围配置）。
- 重算说明（可选）：某类盘点按后来补录的单据重算后，卡片“怎么算的”一节显示的说明行。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping

from backend.kernel.runtime.public import StocktakeSheets


CAPABILITY_PREFIX = "inventory_stocktake.policy."
CONTRIBUTION_SYMBOL = "inventory_stocktake_policy_contribution"


async def _no_recount_lines(_db: Any, _record: Mapping[str, Any], _scope: Mapping[str, Any]) -> list[str]:
    return []


@dataclass(frozen=True)
class InventoryStocktakePolicy:
    # 这家企业的盘点单簿（盘点范围配置 + 通用盘点簿）。
    sheets: Callable[[], StocktakeSheets] = lambda: StocktakeSheets(())
    # 盘点卡“怎么算的”：(db, 盘点单, 范围说明) -> 说明行；空表示这类盘点不重算。
    recount_lines: Callable[[Any, Mapping[str, Any], Mapping[str, Any]], Awaitable[list[str]]] = _no_recount_lines


DEFAULT_POLICY = InventoryStocktakePolicy()


def assemble_inventory_stocktake_policy(registry: Any) -> InventoryStocktakePolicy:
    found: list[InventoryStocktakePolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, InventoryStocktakePolicy):
            raise ValueError(f"inventory_stocktake_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) > 1:
        raise ValueError(f"inventory_stocktake_policy_provider_count:{len(found)}")
    return found[0] if found else DEFAULT_POLICY


_POLICY: InventoryStocktakePolicy | None = None
_REGISTRY: Any = None


def inventory_stocktake_policy() -> InventoryStocktakePolicy:
    global _POLICY, _REGISTRY
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    if _POLICY is None or _REGISTRY is not registry:
        _POLICY = assemble_inventory_stocktake_policy(registry)
        _REGISTRY = registry
    return _POLICY


def stocktake_sheets() -> StocktakeSheets:
    return inventory_stocktake_policy().sheets()


__all__ = [
    "DEFAULT_POLICY",
    "InventoryStocktakePolicy",
    "assemble_inventory_stocktake_policy",
    "inventory_stocktake_policy",
    "stocktake_sheets",
]
