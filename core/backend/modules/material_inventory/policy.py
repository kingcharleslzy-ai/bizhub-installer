"""杂项物料库存的客户规则挂钩。

通用流程只认这里声明的口子。客户在自己的模块里交一份策略进来，经运行登记表的
``material_inventory.policy.<模块号>`` 能力取到；必须恰好一家提供，否则拒绝运行。

口子分两类：
- 客户规则：物料别名从哪本主数据读、采购认领怎么随收货冲销联动、物料台账的来源说明。
- 还放在客户模块里的通用小工具（写入时间、写入日期）。它们挪进通用层后，就从这里
  删掉对应口子，改为直接引用。
"""

from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Callable


MODULE_ID = "material_inventory"
CAPABILITY_PREFIX = "material_inventory.policy."
CONTRIBUTION_SYMBOL = "material_inventory_policy_contribution"


@dataclass(frozen=True)
class MaterialInventoryPolicy:
    # 客户规则
    # (db, "material", statuses=...) → 物料别名行。
    aliases_for: Callable[..., Any]
    # 物料台账页上的来源与写入边界说明。
    materials_contract: Callable[[], dict[str, Any]]

    # 还放在客户模块里的通用小工具
    business_write_now: Callable[[], Any]
    resolve_write_time: Callable[..., Any]
    owner_write_date: Callable[..., Any]
    message_write_date: Callable[..., Any]
    # 企业实体身份和库存参数供正式端口使用。
    inventory_item: Callable[..., Any] = lambda *args, **kwargs: None
    inventory_keys: Callable[..., Any] = lambda *args, **kwargs: None
    shadow_settings: Callable[[], dict] = dict
    # 出货单据表头 → [(承运方键, 运单号)]：原生发货单的运单栏（T2）从这里取；企业没给就不写。
    delivery_waybills: Callable[..., Any] = lambda header, party_id=None: []
    # 按克记的库存来源没写克重时的企业缺省（字段缺省值规则）：(品类, 移动) → (每件克数, 备注) 或 None；企业没给就拒收。
    missing_weight: Callable[..., Any] = lambda kind, line: None


def assemble_material_policy(registry: Any) -> MaterialInventoryPolicy:
    found: list[MaterialInventoryPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, MaterialInventoryPolicy):
            raise ValueError(f"material_inventory_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) != 1:
        raise ValueError(f"material_inventory_policy_provider_count:{len(found)}")
    missing = [item.name for item in fields(MaterialInventoryPolicy) if getattr(found[0], item.name) is None]
    if missing:
        raise ValueError(f"material_inventory_policy_slot_missing:{','.join(missing)}")
    return found[0]


def material_inventory_module_is_enabled() -> bool:
    from backend.architecture.profile_registry import get_runtime_registry

    return any(item.get("module_id") == MODULE_ID for item in get_runtime_registry().payload.get("modules", []))


_POLICY: MaterialInventoryPolicy | None = None
_HOST: Any = None


def material_policy() -> MaterialInventoryPolicy:
    global _POLICY, _HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _POLICY is None or _HOST is not host:
        _POLICY = assemble_material_policy(host.registry)
        _HOST = host
    return _POLICY


__all__ = ["MaterialInventoryPolicy", "assemble_material_policy", "material_inventory_module_is_enabled", "material_policy"]
