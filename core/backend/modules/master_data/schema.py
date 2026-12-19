"""主数据标准表：所有客户共用的一套表（成熟 ERP 的做法：标准表 + 客户扩展列）。

这里是标准表的唯一定义。通用小库按它建表（``generic_kernel.migrations``）；客户库里
已有的同名表必须等于“标准表 + 该客户登记的扩展”，由一致性检查逐项核对列、主键、
唯一约束、取值约束、外键和索引。客户扩展可加列、给枚举追加取值、声明通过标准表达式验证的有限收窄、加索引，
不能改标准列。

外部系统编号映射（``master_data_external_identities``）是通用可选表：只在启用了
外部导入的部署里建，指向的主数据用数字编号，库位暂用文字编号（库位第 6 步并入）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping


@dataclass(frozen=True)
class Column:
    name: str
    type: str
    nullable: bool = False
    server_default: str | None = None
    # 默认值是 SQL 字面量（如 SQLAlchemy ``server_default=text("0")``），不加引号。
    raw_default: bool = False


@dataclass(frozen=True)
class Check:
    """``column IN (...)`` 取值约束；客户扩展可追加取值。"""

    name: str
    column: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class ExpressionCheck:
    """其他取值约束（如金额不为 0、两列二选一）；客户只可声明逐值证明的有限收窄。"""

    name: str
    expression: str


@dataclass(frozen=True)
class ForeignKey:
    column: str
    ref_table: str
    ref_column: str
    ondelete: str


@dataclass(frozen=True)
class Index:
    name: str
    columns: tuple[str, ...]
    unique: bool = False
    where: str = ""


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[Column, ...]
    uniques: tuple[tuple[str | None, tuple[str, ...]], ...] = ()
    checks: tuple[Check, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    indexes: tuple[Index, ...] = ()
    primary_key: str = "id"
    expression_checks: tuple[ExpressionCheck, ...] = ()


@dataclass(frozen=True)
class TableExtension:
    """客户对标准表追加列、枚举取值、索引和外键，或对表达式声明有限收窄。"""

    table: str
    columns: tuple[Column, ...] = ()
    check_values: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    indexes: tuple[Index, ...] = ()
    foreign_keys: tuple[ForeignKey, ...] = ()
    # Finite customer restrictions must satisfy the original expression for every value.
    check_restrictions: tuple[Check, ...] = ()
    # 扩展列自己的取值约束（名字不得与标准约束重名）。
    checks: tuple[Check, ...] = ()
    expression_checks: tuple[ExpressionCheck, ...] = ()


def _c(name: str, type_: str, *, nullable: bool = False, default: str | None = None) -> Column:
    return Column(name, type_, nullable, default)


def _id() -> Column:
    return _c("id", "INTEGER")


_ACTIVE_DEPRECATED = ("active", "deprecated")

BUSINESS_PARTIES = Table(
    "business_parties",
    (
        _id(),
        _c("canonical_name", "VARCHAR(200)"),
        _c("legal_name", "VARCHAR(240)"),
        _c("status", "VARCHAR(30)"),
        _c("successor_party_id", "INTEGER", nullable=True),
        _c("created_at", "DATETIME"),
        _c("updated_at", "DATETIME"),
    ),
    uniques=(("uq_business_parties_canonical_name", ("canonical_name",)),),
    checks=(Check("ck_business_parties_status", "status", _ACTIVE_DEPRECATED),),
    foreign_keys=(ForeignKey("successor_party_id", "business_parties", "id", "RESTRICT"),),
    indexes=(Index("ix_business_parties_status_name", ("status", "canonical_name")),),
)

BUSINESS_PARTY_ROLES = Table(
    "business_party_roles",
    (
        _id(),
        _c("party_id", "INTEGER"),
        _c("role_key", "VARCHAR(40)"),
        _c("created_at", "DATETIME"),
    ),
    uniques=(("uq_business_party_roles_party_role", ("party_id", "role_key")),),
    foreign_keys=(ForeignKey("party_id", "business_parties", "id", "CASCADE"),),
    indexes=(Index("ix_business_party_roles_role_party", ("role_key", "party_id")),),
)

BUSINESS_PARTY_IDENTIFIERS = Table(
    "business_party_identifiers",
    (
        _id(),
        _c("party_id", "INTEGER"),
        _c("identifier_type", "VARCHAR(40)"),
        _c("normalized_value", "VARCHAR(80)"),
        _c("display_value", "VARCHAR(80)"),
        _c("status", "VARCHAR(30)", default="active"),
        _c("source_kind", "VARCHAR(60)"),
        _c("source_ref", "VARCHAR(240)"),
        _c("evidence_hash", "VARCHAR(64)"),
        _c("evidence_json", "TEXT"),
        _c("confirmed_by", "VARCHAR(120)"),
        _c("confirmed_at", "DATETIME", nullable=True),
        _c("created_at", "DATETIME"),
        _c("updated_at", "DATETIME"),
    ),
    uniques=(("uq_business_party_identifiers_type_value", ("identifier_type", "normalized_value")),),
    checks=(
        Check(
            "ck_business_party_identifiers_type",
            "identifier_type",
            ("tax_id", "unified_social_credit_code", "registration_no", "phone"),
        ),
        Check("ck_business_party_identifiers_status", "status", _ACTIVE_DEPRECATED),
    ),
    foreign_keys=(ForeignKey("party_id", "business_parties", "id", "CASCADE"),),
    indexes=(
        Index("ix_business_party_identifiers_party_status", ("party_id", "status")),
        Index("ix_business_party_identifiers_value_status", ("normalized_value", "status")),
    ),
)

BUSINESS_CONTACTS = Table(
    "business_contacts",
    (
        _id(),
        _c("party_id", "INTEGER"),
        _c("contact_name", "VARCHAR(120)"),
        _c("normalized_name", "VARCHAR(120)"),
        _c("contact_role", "VARCHAR(80)"),
        _c("email_domain", "VARCHAR(160)"),
        _c("source", "VARCHAR(160)"),
        _c("status", "VARCHAR(30)"),
        _c("created_at", "DATETIME"),
        _c("updated_at", "DATETIME"),
    ),
    uniques=(("uq_business_contacts_party_name", ("party_id", "normalized_name")),),
    checks=(Check("ck_business_contacts_status", "status", _ACTIVE_DEPRECATED),),
    foreign_keys=(ForeignKey("party_id", "business_parties", "id", "CASCADE"),),
    indexes=(Index("ix_business_contacts_normalized_name", ("normalized_name",)),),
)

# 产品类别（product_family）是通用列，取值由各客户配置；行业特有属性走客户扩展列。
PRODUCTS = Table(
    "products",
    (
        _id(),
        _c("canonical_name", "VARCHAR(160)"),
        _c("product_family", "VARCHAR(80)"),
        _c("status", "VARCHAR(30)"),
        _c("successor_product_id", "INTEGER", nullable=True),
        _c("created_at", "DATETIME"),
        _c("updated_at", "DATETIME"),
    ),
    uniques=(("uq_products_canonical_name", ("canonical_name",)),),
    checks=(Check("ck_products_status", "status", _ACTIVE_DEPRECATED),),
    foreign_keys=(ForeignKey("successor_product_id", "products", "id", "RESTRICT"),),
    indexes=(Index("ix_products_status_family", ("status", "product_family")),),
)

MEASUREMENT_UNITS = Table(
    "measurement_units",
    (
        _id(),
        _c("canonical_code", "VARCHAR(40)"),
        _c("display_name", "VARCHAR(60)"),
        _c("dimension", "VARCHAR(40)"),
        _c("factor_to_base", "NUMERIC", nullable=True),
        _c("status", "VARCHAR(30)"),
        _c("created_at", "DATETIME"),
        _c("updated_at", "DATETIME"),
    ),
    uniques=(("uq_measurement_units_code", ("canonical_code",)),),
    checks=(Check("ck_measurement_units_status", "status", _ACTIVE_DEPRECATED),),
    indexes=(Index("ix_measurement_units_dimension_status", ("dimension", "status")),),
)

# 别名能指向的主数据种类；客户扩展可追加（如规格、物料）。
ALIAS_ENTITY_TYPES = ("party", "product", "unit")

MASTER_DATA_ALIASES = Table(
    "master_data_aliases",
    (
        _id(),
        _c("entity_type", "VARCHAR(80)"),
        _c("entity_id", "INTEGER", nullable=True),
        _c("entity_key", "VARCHAR(240)", nullable=True),
        _c("alias_name", "VARCHAR(240)"),
        _c("normalized_alias", "VARCHAR(240)"),
        _c("source_scope", "VARCHAR(160)", default=""),
        _c("alias_status", "VARCHAR(30)"),
        _c("origin", "VARCHAR(160)"),
        _c("confidence", "NUMERIC", nullable=True),
        _c("evidence_json", "TEXT"),
        _c("confirmed_by", "VARCHAR(120)"),
        _c("confirmed_at", "DATETIME", nullable=True),
        _c("created_at", "DATETIME"),
    ),
    uniques=(
        ("uq_master_data_aliases_entity_identity", ("entity_type", "entity_id", "normalized_alias", "source_scope")),
    ),
    checks=(
        Check("ck_master_data_aliases_status", "alias_status", ("confirmed", "ambiguous", "deprecated")),
    ),
    expression_checks=(
        ExpressionCheck("ck_master_data_aliases_entity_type", "length(trim(entity_type)) > 0"),
        ExpressionCheck("ck_master_data_aliases_target", "(entity_id IS NOT NULL AND entity_id > 0 AND entity_key IS NULL) OR (entity_id IS NULL AND entity_key IS NOT NULL AND length(entity_key) > 0)"),
    ),
    indexes=(
        Index("uq_master_data_aliases_text_identity", ("entity_type", "entity_key", "normalized_alias", "source_scope"), unique=True),
        Index("ix_master_data_aliases_entity_status", ("entity_type", "entity_id", "alias_status")),
        Index(
            "uq_master_data_aliases_confirmed_wording",
            ("entity_type", "normalized_alias", "source_scope"),
            unique=True,
            where="alias_status = 'confirmed'",
        ),
    ),
)

MASTER_DATA_ALIAS_CANDIDATES = Table(
    "master_data_alias_candidates",
    (
        _id(),
        _c("domain", "VARCHAR(80)"),
        _c("raw_text", "VARCHAR(240)"),
        _c("normalized_text", "VARCHAR(240)"),
        _c("suggested_entity_type", "VARCHAR(80)"),
        _c("suggested_entity_id", "INTEGER", nullable=True),
        _c("suggested_entity_key", "VARCHAR(240)", nullable=True),
        _c("suggested_canonical_name", "VARCHAR(240)"),
        _c("business_role", "VARCHAR(40)"),
        _c("source_kind", "VARCHAR(40)"),
        _c("source_id", "INTEGER", nullable=True),
        _c("source_key", "VARCHAR(240)"),
        _c("source_scope", "VARCHAR(160)"),
        _c("agent_name", "VARCHAR(80)"),
        _c("confidence", "NUMERIC", nullable=True),
        _c("strong_anchors_json", "TEXT"),
        _c("evidence_json", "TEXT"),
        _c("status", "VARCHAR(30)"),
        _c("reviewed_by", "VARCHAR(120)"),
        _c("reviewed_at", "DATETIME", nullable=True),
        _c("review_note", "TEXT"),
        _c("created_at", "DATETIME"),
        _c("updated_at", "DATETIME"),
    ),
    checks=(
        Check(
            "ck_master_data_alias_candidates_status",
            "status",
            ("candidate", "confirmed", "rejected", "deprecated"),
        ),
    ),
    expression_checks=(
        ExpressionCheck("ck_master_data_alias_candidates_domain", "length(trim(domain)) > 0"),
        ExpressionCheck("ck_master_data_alias_candidates_target", "suggested_entity_id IS NULL OR suggested_entity_key IS NULL"),
    ),
    indexes=(
        Index("ix_master_data_alias_candidates_normalized", ("domain", "normalized_text")),
        Index("ix_master_data_alias_candidates_status_domain", ("status", "domain")),
        Index(
            "uq_master_data_alias_candidates_active_source",
            ("domain", "normalized_text", "source_key"),
            unique=True,
            where="status = 'candidate'",
        ),
    ),
)

MASTER_DATA_WRITE_INTENTS = Table(
    "master_data_write_intents",
    (
        _id(),
        _c("intent_key", "VARCHAR(80)"),
        _c("action", "VARCHAR(50)"),
        _c("domain", "VARCHAR(40)"),
        _c("raw_text", "VARCHAR(240)"),
        _c("normalized_text", "VARCHAR(240)"),
        _c("source_kind", "VARCHAR(60)"),
        _c("source_id", "INTEGER", nullable=True),
        _c("source_key", "VARCHAR(240)"),
        _c("source_hash", "VARCHAR(64)"),
        _c("payload_json", "TEXT"),
        _c("evidence_refs_json", "TEXT"),
        _c("evidence_hash", "VARCHAR(64)"),
        _c("preview_token", "VARCHAR(64)"),
        _c("selected_canonical_ref", "VARCHAR(80)"),
        _c("selected_entity_id", "INTEGER", nullable=True),
        _c("status", "VARCHAR(30)", default="previewed"),
        _c("owner", "VARCHAR(160)"),
        _c("requested_by", "VARCHAR(120)"),
        _c("applied_by", "VARCHAR(120)"),
        _c("governance_action_key", "VARCHAR(80)"),
        _c("error_text", "TEXT"),
        _c("created_at", "DATETIME"),
        _c("updated_at", "DATETIME"),
        _c("applied_at", "DATETIME", nullable=True),
    ),
    uniques=((None, ("intent_key",)),),
    checks=(
        Check(
            "ck_master_data_write_intents_action",
            "action",
            ("link_alias_to_existing", "enrich_party_profile", "create_supplier", "confirm_unit_alias"),
        ),
        Check("ck_master_data_write_intents_domain", "domain", ("party", "unit")),
        Check("ck_master_data_write_intents_status", "status", ("previewed", "applied", "rejected", "failed")),
    ),
    indexes=(
        Index("ix_master_data_write_intents_source", ("source_kind", "source_id")),
        Index("ix_master_data_write_intents_status_created", ("status", "created_at")),
    ),
)

# 主数据每次人工或规则处理的留痕：改名、改资料、合并、补角色等，记改前改后。
MASTER_DATA_GOVERNANCE_ACTIONS = Table(
    "master_data_governance_actions",
    (
        _id(),
        _c("action_key", "VARCHAR(80)"),
        _c("module_key", "VARCHAR(80)"),
        _c("source_kind", "VARCHAR(80)"),
        _c("source_field", "VARCHAR(80)"),
        _c("domain", "VARCHAR(80)"),
        _c("raw_text", "VARCHAR(240)"),
        _c("normalized_text", "VARCHAR(240)"),
        _c("selected_canonical_ref", "VARCHAR(340)"),
        _c("selected_entity_id", "INTEGER", nullable=True),
        _c("selected_entity_key", "VARCHAR(240)", nullable=True),
        _c("selected_canonical_label", "VARCHAR(240)"),
        _c("affected_row_count", "INTEGER"),
        _c("affected_row_ids_json", "TEXT"),
        _c("projection_before_json", "TEXT"),
        _c("projection_after_json", "TEXT"),
        _c("status", "VARCHAR(30)"),
        _c("reviewed_by", "VARCHAR(120)"),
        _c("review_note", "TEXT"),
        _c("reverted_at", "DATETIME", nullable=True),
        _c("created_at", "DATETIME"),
    ),
    uniques=((None, ("action_key",)),),
    checks=(
        Check("ck_master_data_governance_actions_status", "status", ("applied", "reverted")),
    ),
    expression_checks=(
        ExpressionCheck("ck_master_data_governance_actions_domain", "length(trim(domain)) > 0"),
        ExpressionCheck("ck_master_data_governance_actions_target", "(selected_entity_id IS NOT NULL AND selected_entity_key IS NULL) OR (selected_entity_id IS NULL AND selected_entity_key IS NOT NULL AND length(selected_entity_key) > 0)"),
    ),
    indexes=(
        Index("ix_master_data_governance_actions_source", ("module_key", "source_kind", "source_field")),
        Index("ix_master_data_governance_actions_target", ("domain", "selected_entity_id")),
    ),
)

# 每次把一种写法解析成主数据的记录（人工复核和 AI 提议都从这里追溯）。
MASTER_DATA_RESOLUTION_EVENTS = Table(
    "master_data_resolution_events",
    (
        _id(),
        _c("domain", "VARCHAR(40)"),
        _c("raw_text", "VARCHAR(240)"),
        _c("normalized_text", "VARCHAR(240)"),
        _c("canonical_entity_type", "VARCHAR(40)"),
        _c("canonical_entity_id", "INTEGER", nullable=True),
        _c("canonical_label", "VARCHAR(240)"),
        _c("resolution_method", "VARCHAR(60)"),
        _c("confidence", "NUMERIC", nullable=True),
        _c("evidence_refs_json", "TEXT"),
        _c("ambiguity_reasons_json", "TEXT"),
        _c("source_kind", "VARCHAR(40)"),
        _c("source_id", "INTEGER", nullable=True),
        _c("source_key", "VARCHAR(240)"),
        _c("agent_name", "VARCHAR(80)"),
        _c("decision_id", "INTEGER", nullable=True),
        _c("alias_candidate_id", "INTEGER", nullable=True),
        _c("status", "VARCHAR(30)"),
        _c("created_at", "DATETIME"),
    ),
    checks=(
        Check("ck_master_data_resolution_events_domain", "domain", ALIAS_ENTITY_TYPES),
        Check("ck_master_data_resolution_events_status", "status", ("resolved", "review", "new_entity_candidate")),
    ),
    foreign_keys=(ForeignKey("alias_candidate_id", "master_data_alias_candidates", "id", "SET NULL"),),
    indexes=(
        Index("ix_master_data_resolution_events_domain_created", ("domain", "created_at")),
        Index("ix_master_data_resolution_events_entity", ("canonical_entity_type", "canonical_entity_id")),
        Index("ix_master_data_resolution_events_source", ("source_kind", "source_id")),
    ),
)

MASTER_DATA_NAME_VALUES = Table(
    "master_data_name_values",
    (_id(), _c("domain", "VARCHAR(80)"), _c("value_key", "VARCHAR(240)"),
     _c("canonical_name", "VARCHAR(240)"), _c("normalized_name", "VARCHAR(240)"),
     _c("owner", "VARCHAR(160)"), _c("status", "VARCHAR(30)"),
     _c("attributes_json", "TEXT"), _c("created_at", "DATETIME"), _c("updated_at", "DATETIME")),
    uniques=(("uq_master_data_name_values_key", ("domain", "value_key")),
             ("uq_master_data_name_values_name", ("domain", "normalized_name"))),
    checks=(Check("ck_master_data_name_values_status", "status", _ACTIVE_DEPRECATED),),
)

MASTER_DATA_NAME_GROUP_MEMBERS = Table(
    "master_data_name_group_members",
    (_id(), _c("group_id", "INTEGER"), _c("member_type", "VARCHAR(80)"),
     _c("member_id", "INTEGER", nullable=True), _c("member_key", "VARCHAR(240)", nullable=True)),
    uniques=(("uq_master_data_group_numeric_member", ("group_id", "member_type", "member_id")),
             ("uq_master_data_group_text_member", ("group_id", "member_type", "member_key"))),
    foreign_keys=(ForeignKey("group_id", "master_data_name_values", "id", "RESTRICT"),),
    expression_checks=(ExpressionCheck("ck_master_data_group_member_target",
        "(member_id IS NOT NULL AND member_id > 0 AND member_key IS NULL) OR (member_id IS NULL AND member_key IS NOT NULL AND length(member_key) > 0)"),),
)

NAME_TABLES = (MASTER_DATA_NAME_VALUES, MASTER_DATA_NAME_GROUP_MEMBERS)

STANDARD_TABLES: tuple[Table, ...] = (
    BUSINESS_PARTIES,
    BUSINESS_PARTY_ROLES,
    BUSINESS_PARTY_IDENTIFIERS,
    BUSINESS_CONTACTS,
    MASTER_DATA_ALIASES,
    MEASUREMENT_UNITS,
    PRODUCTS,
    MASTER_DATA_ALIAS_CANDIDATES,
    MASTER_DATA_WRITE_INTENTS,
    MASTER_DATA_GOVERNANCE_ACTIONS,
    MASTER_DATA_RESOLUTION_EVENTS,
    *NAME_TABLES,
)
STANDARD_TABLE_NAMES = tuple(table.name for table in STANDARD_TABLES)

__all__ = [
    "ALIAS_ENTITY_TYPES",
    "Check",
    "Column",
    "ExpressionCheck",
    "ForeignKey",
    "Index",
    "STANDARD_TABLES",
    "STANDARD_TABLE_NAMES",
    "Table",
    "TableExtension",
]
