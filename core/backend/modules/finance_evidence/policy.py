"""财务证据（税票、银行流水）的企业参数口。

通用流程只认这里声明的口子。企业在自己的模块里交一份参数进来，经运行登记表的
``finance_evidence.policy.<模块号>`` 能力取到；最多一家提供，没人提供时用下面的通用默认
（没有本公司、没有忽略客户、没有专属对账客户、主数据按通用规则查找）。

口子分两类：
- 企业参数：本公司是谁（通用主数据的本公司口）、管理层确认不参与销售匹配的客户、
  专属对账客户的角色键、入账前必须启用的业务模块。
- 还放在客户模块里的通用小工具（按企业主数据规则认往来方、按角色取销售客户、卡片上的
  办公档案引用）。它们挪进通用层后，就从这里删掉对应口子，改为直接引用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


CAPABILITY_PREFIX = "finance_evidence.policy."
CONTRIBUTION_SYMBOL = "finance_evidence_policy_contribution"


async def _resolve_with_default_master_data(db: Any, domain: str, text: Any, **options: Any) -> Any:
    from backend.modules.master_data.public import lookup, run_standard_read

    return await run_standard_read(db, lambda connection: lookup.resolve(connection, domain, text, **options))


async def _no_party_ids(_db: Any, _role_key: str) -> set[int]:
    return set()


@dataclass(frozen=True)
class FinanceEvidencePolicy:
    # 企业参数
    # 通用主数据的本公司口（``MasterDataPolicy.own_company_label``）：返回本公司正式名表示“这是我方”。
    own_company_label: Callable[[str], str | None] = lambda _text: None
    # 管理层确认排除的开票客户：这些客户的开出发票直接闭合，不参与销售匹配。
    management_ignored_tax_invoice_customers: frozenset[str] = frozenset()
    # 专属对账客户的往来方角色键；空表示这家企业没有专属对账客户。
    dedicated_reconciliation_role: str = ""
    # 税票入账、改开票日期前必须启用的业务模块。
    required_business_modules: tuple[str, ...] = ()
    # 还放在客户模块里的通用小工具
    resolve_master_data: Callable[..., Any] = _resolve_with_default_master_data
    sales_customer_party_ids_with_role: Callable[..., Any] = _no_party_ids


DEFAULT_POLICY = FinanceEvidencePolicy()


def assemble_finance_evidence_policy(registry: Any) -> FinanceEvidencePolicy:
    found: list[FinanceEvidencePolicy] = []
    for module in registry.payload.get("modules", []):
        capability = f"{CAPABILITY_PREFIX}{module['module_id']}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, CONTRIBUTION_SYMBOL)()
        if not isinstance(contribution, FinanceEvidencePolicy):
            raise ValueError(f"finance_evidence_policy_provider_mismatch:{module['module_id']}")
        found.append(contribution)
    if len(found) > 1:
        raise ValueError(f"finance_evidence_policy_provider_count:{len(found)}")
    return found[0] if found else DEFAULT_POLICY


_POLICY: FinanceEvidencePolicy | None = None
_REGISTRY: Any = None


def finance_evidence_policy() -> FinanceEvidencePolicy:
    global _POLICY, _REGISTRY
    from backend.architecture.profile_registry import get_runtime_registry

    registry = get_runtime_registry()
    if _POLICY is None or _REGISTRY is not registry:
        _POLICY = assemble_finance_evidence_policy(registry)
        _REGISTRY = registry
    return _POLICY


__all__ = [
    "DEFAULT_POLICY",
    "FinanceEvidencePolicy",
    "assemble_finance_evidence_policy",
    "finance_evidence_policy",
]
