"""往来方、本公司的查找：通用主数据的现成读法，加上企业经参数口交来的规则。"""

from __future__ import annotations

from typing import Any

from backend.modules.master_data.public import lookup, normalize_identity, run_standard_read

from .policy import finance_evidence_policy


async def party_name_ids(db, *, party_ids=None):
    """在用往来方正式名、全称、已确认别名的严格索引：格式键 → 往来方编号集合（通用主数据同一份）。"""

    return await run_standard_read(db, lambda connection: lookup.party_name_ids(connection, party_ids=party_ids))


async def resolve(db, domain: str, text: Any, **options: Any):
    """这个写法指的是哪个正式对象：按企业交来的主数据规则查，不写库。"""

    return await finance_evidence_policy().resolve_master_data(db, domain, text, **options)


def is_own_company_identity(value: Any) -> bool:
    """Return whether a value exactly names one registered own company."""

    return finance_evidence_policy().own_company_label(str(value or "")) is not None


__all__ = ["is_own_company_identity", "normalize_identity", "party_name_ids", "resolve"]
