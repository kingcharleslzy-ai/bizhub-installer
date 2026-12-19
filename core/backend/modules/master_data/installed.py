"""本企业已装的主数据规则。

企业在自己的模块里交一份 ``MasterDataPolicy``，经运行登记表的
``master_data.policy.<模块号>`` 能力取到；最多一家提供，没人提供时用通用默认。
"""

from __future__ import annotations

from typing import Any

from .policy import DEFAULT_POLICY, MasterDataPolicy

CAPABILITY_PREFIX = "master_data.policy."
CONTRIBUTION_SYMBOL = "master_data_policy_contribution"


def assemble_master_data_policy(registry: Any) -> MasterDataPolicy:
    found: list[MasterDataPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, MasterDataPolicy):
            raise ValueError(f"master_data_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) > 1:
        raise ValueError(f"master_data_policy_provider_count:{len(found)}")
    return found[0] if found else DEFAULT_POLICY


_POLICY: MasterDataPolicy | None = None
_REGISTRY: Any = None


def installed_master_data_policy() -> MasterDataPolicy:
    global _POLICY, _REGISTRY
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    if _POLICY is None or _REGISTRY is not registry:
        _POLICY = assemble_master_data_policy(registry)
        _REGISTRY = registry
    return _POLICY


__all__ = ["CAPABILITY_PREFIX", "CONTRIBUTION_SYMBOL", "assemble_master_data_policy", "installed_master_data_policy"]
