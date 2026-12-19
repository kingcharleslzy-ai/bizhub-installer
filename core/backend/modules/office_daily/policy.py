"""办公日报原图归档的企业参数口。

通用流程只认这里声明的口子。企业在自己的模块里交一份参数进来，经运行登记表的
``office_daily.policy.<模块号>`` 能力取到；最多一家提供。没人提供时归档“未启用”：
不收任何群的日报原图，也不套用别家的群名或标题。

口子分两类：
- 企业参数：哪个群发的日报原图、页面标题叫什么、从哪个月开始归档。
- 还放在客户模块里的通用小工具（写入日期）。它们挪进通用层后，就从这里删掉对应口子。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Callable


CAPABILITY_PREFIX = "office_daily.policy."
CONTRIBUTION_SYMBOL = "office_daily_policy_contribution"


@dataclass(frozen=True)
class OfficeDailyPolicy:
    # 企业参数
    group_name: str
    page_titles: tuple[str, ...]
    # 还放在客户模块里的通用小工具
    owner_write_date: Callable[..., Any]
    message_write_date: Callable[..., Any]
    archive_start: date | None = None


def assemble_office_daily_policy(registry: Any) -> OfficeDailyPolicy | None:
    found: list[OfficeDailyPolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, OfficeDailyPolicy):
            raise ValueError(f"office_daily_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) > 1:
        raise ValueError(f"office_daily_policy_provider_count:{len(found)}")
    return found[0] if found else None


_POLICY: OfficeDailyPolicy | None = None
_REGISTRY: Any = None


def office_daily_policy() -> OfficeDailyPolicy | None:
    global _POLICY, _REGISTRY
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    if _REGISTRY is not registry:
        _POLICY = assemble_office_daily_policy(registry)
        _REGISTRY = registry
    return _POLICY


__all__ = ["OfficeDailyPolicy", "assemble_office_daily_policy", "office_daily_policy"]
