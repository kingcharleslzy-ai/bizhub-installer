"""主数据入口的企业参数口。

通用流程只认这里声明的口子。企业在自己的模块里交一份参数，经运行登记表的
``master_data_entry.policy.<模块号>`` 能力取到；最多一家提供，没人提供时用下面的通用默认。

口子分两类：
- 企业参数：往来方合并前必须启用的业务模块（合并本身是 ERPNext 原生合并，单据链接随之迁）。
- 企业自己的主数据种类（通用只认往来方、产品、单位）怎么新建：``stage_entity``。
- 还放在企业模块里的页面处理（往来方资料、写入请求）。它们挪进通用层后，
  就从这里删掉对应口子，改为直接引用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass(frozen=True)
class MasterDataEntryPolicy:
    # 企业参数：往来方合并前必须启用的业务模块。
    required_business_modules: tuple[str, ...] = ()
    # 还放在企业模块里的页面处理；None 表示本企业没有这项。
    preview_write_intent: Callable[..., Awaitable[Any]] | None = None
    apply_write_intent: Callable[..., Awaitable[Any]] | None = None
    # 企业自己的主数据种类的新建：(db, domain=, canonical_name=, attributes=) → (对象, 正式名)，
    # 在调用方事务里写、不提交。None 表示本企业只有通用的往来方、产品、单位。
    stage_entity: Callable[..., Awaitable[Any]] | None = None


CAPABILITY_PREFIX = "master_data_entry.policy."
CONTRIBUTION_SYMBOL = "master_data_entry_policy_contribution"
DEFAULT_POLICY = MasterDataEntryPolicy()


def assemble_master_data_entry_policy(registry: Any) -> MasterDataEntryPolicy:
    found: list[MasterDataEntryPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, MasterDataEntryPolicy):
            raise ValueError(f"master_data_entry_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) > 1:
        raise ValueError(f"master_data_entry_policy_provider_count:{len(found)}")
    return found[0] if found else DEFAULT_POLICY


_POLICY: MasterDataEntryPolicy | None = None
_REGISTRY: Any = None


def master_data_entry_policy() -> MasterDataEntryPolicy:
    global _POLICY, _REGISTRY
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    if _POLICY is None or _REGISTRY is not registry:
        _POLICY = assemble_master_data_entry_policy(registry)
        _REGISTRY = registry
    return _POLICY


__all__ = [
    "DEFAULT_POLICY",
    "MasterDataEntryPolicy",
    "assemble_master_data_entry_policy",
    "master_data_entry_policy",
]
