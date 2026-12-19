"""The only public read facade used by generic business modules."""

from __future__ import annotations

from .contracts import (
    MASTER_DATA_REF_FIELDS,
    contract_scalar_ok,
    digest_json,
    is_master_data_ref,
)
from .matching import normalize_identity
from .name_types import NAME_TYPES, NameType, scope_key
from .policy import default_normalize_name, normalize_business_identifier
from .source import master_source


class MasterDataError(RuntimeError):
    """``committed=True``：这一批已经交 ERPNext 写成了，是写后回读对不上（不是拒收，也撤不回）。"""

    def __init__(self, code: str, message: str, *, committed: bool = False):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.committed = committed


# 标准表：(表名, 显示名所在列, 该种主数据的标准字段)。
_STANDARD = {
    "party": ("business_parties", "canonical_name", ("legal_name",)),
    "product": ("products", "canonical_name", ("product_family",)),
    "unit": ("measurement_units", "display_name", ("canonical_code", "dimension", "factor_to_base")),
}


__all__ = [
    "master_source",
    "NAME_TYPES",
    "NameType",
    "scope_key",
    "read_resource_names",
    "selected_master_records",
    "native_item_names",
    "read_party",
    "MASTER_DATA_REF_FIELDS",
    "MasterDataError",
    "contract_scalar_ok",
    "is_master_data_ref",
    "digest_json",
    "default_normalize_name",
    "normalize_business_identifier",
    "normalize_identity",
]


# 客户模块调用通用主数据写入、查找、人工处理时只走这个公开入口（放在末尾：这些模块
# 导入本模块已定义好的 MasterDataError 等名称）。
from . import commands, intents, lookup, resolution, writes  # noqa: E402
from .item_identity import bulk_line_identity, classify_bulk_item

from .name_snapshots import NameAliasSnapshot, ProvidedNameAliases  # noqa: E402

__all__ += ["commands", "intents", "lookup", "resolution", "writes", "NameAliasSnapshot", "ProvidedNameAliases"]
__all__ += ["bulk_line_identity", "classify_bulk_item", "project_item_names", "project_names"]
from .document_hints import (  # noqa: E402
    CORRECTION_WORDS,
    SUPPLEMENT_WORDS,
    document_catalog_contribution,
    existing_document_prompt_rule_zh,
)

__all__ += ["CORRECTION_WORDS", "SUPPLEMENT_WORDS", "document_catalog_contribution", "existing_document_prompt_rule_zh"]


def project_item_names(connection, names, *, policy=None) -> dict[str, str]:
    """散装单据读写共用正式名称；未登记的历史原名仍交领域分类。"""
    from .policy import DEFAULT_POLICY

    return {
        name: lookup.project_name(connection, "product", name, policy=policy or DEFAULT_POLICY)
        for name in dict.fromkeys(str(value or "").strip() for value in names)
    }


def project_names(connection, domain, references, *, policy=None) -> dict[tuple, str]:
    """Batch read-only labels keyed by (formal identity, original wording)."""
    from .policy import DEFAULT_POLICY

    return {
        (entity_id, name): lookup.project_name(
            connection, domain, name, entity_id=entity_id, policy=policy or DEFAULT_POLICY,
        )
        for entity_id, name in dict.fromkeys(references)
    }


async def read_resource_names(db, *, resource_kind: str, resource_ids) -> dict[int, str]:
    """Read standard labels without loading a customer's extended ORM row（经主档取数口：正式站老库，
    全量历史站按条件问 ERPNext）。"""
    from .session_entry import run_standard_read

    if resource_kind not in _STANDARD:
        raise MasterDataError("master_data_resource_kind_invalid", resource_kind)
    ids = tuple(resource_ids)
    if not ids:
        return {}
    name, label, _ = _STANDARD[resource_kind]
    rows = await run_standard_read(db, lambda connection: master_source(connection).rows_by_ids(name, ids))
    return {int(row["id"]): row[label] for row in rows}


async def selected_master_records(
    db, doctype: str, name: str, *domains: str, product_family: str = ""
) -> dict[str, dict | list | None]:
    """读单已选定原生档时直接核定所需主档。写入前仍由负责方核状态、角色和归属。"""
    from .session_entry import run_standard_read

    return await run_standard_read(
        db,
        lambda connection: master_source(connection).selected_records(
            doctype, name, domains, product_family=product_family,
        ),
    )


async def native_item_names(db, domain: str, entity_id: int) -> list[str]:
    """一个规格、物料（统一口径编号）挂在哪几件原生货品上；按货品的老编号子表查（#4076 第 1 条）。"""
    from .session_entry import run_standard_read

    return await run_standard_read(db, lambda connection: master_source(connection).native_item_names(domain, entity_id))


async def read_party(db, *, party_id: int | None = None, canonical_name: str | None = None):
    """一个正式往来方的标准字段（编号、正式名称、法定名称、状态），按编号或正式名称精确取；没有返回空。

    只读标准列（经主档取数口按条件问 ERPNext），不加载企业扩展的整行。"""
    from types import SimpleNamespace

    from .session_entry import run_standard_read

    if (party_id is None) == (canonical_name is None):
        raise MasterDataError("master_data_party_read_requires_one_key", "party_id or canonical_name")

    def read(connection):
        source = master_source(connection)
        if party_id is None:
            # 正式显示名不一定等于档名。候选按编号升序，仍取原来的第一个，不换成模糊匹配。
            row = next((party for party in source.parties() if party["canonical_name"] == canonical_name), None)
        else:
            row = source.entity("business_parties", int(party_id))
        return None if row is None else {key: row[key] for key in ("id", "canonical_name", "legal_name", "status")}

    row = await run_standard_read(db, read)
    return None if row is None else SimpleNamespace(**row)


# 业务会话（AsyncSession）入口和本企业已装的规则：按需加载，独立通用产品不带业务会话时不受影响。
_SESSION_ENTRY_EXPORTS = frozenset({
    "SourceRowReader",
    "remember_previewed_row",
    "STAGED_ENTITY_DOMAINS",
    "entity_record",
    "alias_candidate_review",
    "confirm_alias_candidate",
    "count_alias_candidates",
    "ensure_party_role",
    "is_safe_unique_party_containment_candidate",
    "list_alias_candidates",
    "merge_unit_into",
    "party_formal_names_with_role",
    "party_roles_for_wording",
    "preview_resolution",
    "record_governance",
    "reject_alias_candidate",
    "remember_resolutions",
    "resolve",
    "run_standard_read",
    "run_standard_write",
    "search_master_data",
    "stage_entity",
    "unique_party_label_with_role",
    "withdraw_alias_candidate",
})
_INSTALLED_EXPORTS = frozenset({"assemble_master_data_policy", "installed_master_data_policy"})
_PARTY_PROFILE_EXPORTS = frozenset({
    "BUSINESS_PARTY_PROFILE_CONTRACT_VERSION",
    "apply_business_party_profile_update",
    "load_party_alias_canonical_map",
    "load_party_display_labels",
    "load_party_name_index",
    "load_party_role_scoped_name",
    "preview_business_party_profile_update",
})


def __getattr__(name: str):
    if name in _SESSION_ENTRY_EXPORTS:
        from . import session_entry

        return getattr(session_entry, name)
    if name in _INSTALLED_EXPORTS:
        from . import installed

        return getattr(installed, name)
    if name in _PARTY_PROFILE_EXPORTS:
        from . import party_profile

        return getattr(party_profile, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ += sorted(_SESSION_ENTRY_EXPORTS | _INSTALLED_EXPORTS | _PARTY_PROFILE_EXPORTS)
