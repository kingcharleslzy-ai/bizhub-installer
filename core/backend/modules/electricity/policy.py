"""电费应付的企业参数口。

通用流程只认这里声明的口子。企业在自己的模块里交一份参数进来，经运行登记表的
``electricity.policy.<模块号>`` 能力取到；最多一家提供。没人提供时电费只记读数、不开应付。

口子（都是这家企业的账务参数）：
- 起算账期：从哪个月的账单起开应付，更早的不追。
- 电费货品：应付行用的原生货品编码（非库存货品）。
- 供电单位：主档里供应方的名称，必须正好一家在用。
付款主体不在这里：按通用主数据的本公司主体登记认（``MasterDataPolicy.own_company_label``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


CAPABILITY_PREFIX = "electricity.policy."
CONTRIBUTION_SYMBOL = "electricity_policy_contribution"


@dataclass(frozen=True)
class ElectricityPolicy:
    # 起算账期“年-月”；空表示这家企业不开电费应付。
    payable_from_month: str = ""
    # 电费应付行的原生货品编码。
    payable_item: str = ""
    # 供电单位：主档里供应方的名称（supplier_name）。
    power_supplier: str = ""


DEFAULT_POLICY = ElectricityPolicy()


def assemble_electricity_policy(registry: Any) -> ElectricityPolicy:
    found: list[ElectricityPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, ElectricityPolicy):
            raise ValueError(f"electricity_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) > 1:
        raise ValueError(f"electricity_policy_provider_count:{len(found)}")
    return found[0] if found else DEFAULT_POLICY


_POLICY: ElectricityPolicy | None = None
_REGISTRY: Any = None


def electricity_policy() -> ElectricityPolicy:
    global _POLICY, _REGISTRY
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    if _POLICY is None or _REGISTRY is not registry:
        _POLICY = assemble_electricity_policy(registry)
        _REGISTRY = registry
    return _POLICY


__all__ = ["DEFAULT_POLICY", "ElectricityPolicy", "assemble_electricity_policy", "electricity_policy"]
