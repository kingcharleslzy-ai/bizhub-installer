"""主数据标准表的写入原语：只在调用方的事务里写，不提交、不留痕。

每个函数都是“同样的事做第二次零变化”：已存在且一样就返回 ``noop``。留痕（处理记录）
由上层命令统一写。客户特有的规则经 :class:`MasterDataPolicy` 进来。

查现状一律经取数口（``master_source``）；到写的那一步交原生写口（``erpnext_commands``，直接生成
ERPNext 原生动作）。老库表一行不写：不在原生写口里跑（没经 ``run_standard_write``）就报错停下。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Iterable

from .contracts import storage_timestamp
from .erpnext_commands import MANAGEMENT_REVIEW_ORIGIN, native_writer, required_writer
from .matching import normalize_identity
from .name_types import catalog_rows, scope_key, scopes_overlap, target_key
from .policy import DEFAULT_POLICY, MasterDataPolicy
from .public import MasterDataError
from .schema import ALIAS_ENTITY_TYPES
from .source import master_source

PARTY_IDENTIFIER_TYPES = ("tax_id", "unified_social_credit_code", "registration_no", "phone")
_ENTITY_TABLES = {"party": "business_parties", "product": "products", "unit": "measurement_units"}


def alias_entity_types(policy: MasterDataPolicy = DEFAULT_POLICY) -> frozenset[str]:
    return frozenset(ALIAS_ENTITY_TYPES) | policy.extra_alias_entity_types | frozenset(policy.name_types)


def entity_row(connection: sqlite3.Connection, domain: str, entity_id: int | str, *,
               policy: MasterDataPolicy = DEFAULT_POLICY) -> dict[str, Any] | None:
    if domain in policy.name_types:
        declaration = policy.name_types[domain]
        key = target_key(entity_id, declaration)
        return next((row for row in catalog_rows(connection, domain, declaration, policy.name_catalogs) if row["id"] == key), None)
    table = _ENTITY_TABLES.get(domain)
    if table is None:
        if domain in policy.extra_entity_rows:
            return policy.extra_entity_rows[domain](connection, int(entity_id))
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    return master_source(connection).entity(table, int(entity_id))


def require_active(connection: sqlite3.Connection, domain: str, entity_id: int | str, *,
                   policy: MasterDataPolicy = DEFAULT_POLICY) -> dict[str, Any]:
    row = entity_row(connection, domain, entity_id, policy=policy)
    if row is None:
        raise MasterDataError("master_data_resource_missing", f"{domain}:{entity_id}")
    if row["status"] != "active":
        raise MasterDataError("master_data_resource_inactive", f"{domain}:{entity_id}")
    return row


def normalize_party_identifier(identifier_type: str, value: object, policy: MasterDataPolicy = DEFAULT_POLICY) -> str:
    if identifier_type not in PARTY_IDENTIFIER_TYPES:
        raise MasterDataError("master_data_identifier_type_invalid", identifier_type)
    if identifier_type == "phone":
        return policy.normalize_phone(value)
    normalized = policy.normalize_identifier(value)
    return normalized if len(normalized) >= 8 else ""


def require_alias_identity(connection: sqlite3.Connection, entity_type: str, entity_id: int | str, normalized: str,
                           *, exclude_alias_id: int | None = None, source_scope: str = "",
                           policy: MasterDataPolicy = DEFAULT_POLICY) -> list[dict[str, Any]]:
    rows = master_source(connection).aliases_named(entity_type, normalized)
    declaration = policy.name_types.get(entity_type)
    if declaration:
        require_active(connection, entity_type, entity_id, policy=policy)
        scope = scope_key(source_scope, declaration)
        for other in catalog_rows(connection, entity_type, declaration, policy.name_catalogs):
            if other["status"] == "active" and other["id"] != entity_id and policy.normalize_alias(entity_type, other["canonical_name"]) == normalized:
                raise MasterDataError("master_data_alias_owned_by_other", f"{entity_type}:{normalized}")
        rows = [row for row in rows if scopes_overlap(row["source_scope"], scope)]
    others = [row for row in rows if row["id"] != exclude_alias_id and row["alias_status"] == "confirmed"
              and (row["entity_id"] if row["entity_id"] is not None else row["entity_key"]) != entity_id]
    if others:
        raise MasterDataError("master_data_alias_owned_by_other", f"{entity_type}:{normalized}")
    return rows


def record_alias(
    connection: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: int | str,
    alias_name: str,
    source_scope: str = "",
    origin: str = "",
    confidence: Any = None,
    evidence: Any = None,
    confirmed_by: str = "",
    normalized_alias: str | None = None,
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """确认一个写法指向一个主数据：新增、恢复或零变化。

    同一种主数据里一个写法最多指向一个对象：已确认指向别人就拒收（来源范围只是出处）；
    往来方的写法若是本公司名称也拒收。
    """

    entity_type = str(entity_type or "").strip().casefold()
    if entity_type not in alias_entity_types(policy):
        raise MasterDataError("master_data_alias_entity_type_invalid", entity_type)
    alias_name = str(alias_name or "").strip()[:240]
    if entity_type == "party" and policy.own_company_label(alias_name) is not None:
        raise MasterDataError("master_data_alias_names_own_company", alias_name)
    normalized = normalized_alias or policy.normalize_alias(entity_type, alias_name)
    if not normalized:
        raise MasterDataError("master_data_alias_text_required", entity_type)
    declaration = policy.name_types.get(entity_type)
    scope = scope_key(source_scope, declaration) if declaration else str(source_scope or "")[:160]
    if len(scope) > 160:
        raise MasterDataError("master_data_scope_too_long", entity_type)
    rows = require_alias_identity(connection, entity_type, entity_id, normalized, source_scope=scope, policy=policy)
    own = [row for row in rows if (row["entity_id"] if row["entity_id"] is not None else row["entity_key"]) == entity_id
           and (not declaration or row["source_scope"] == scope)]
    confirmed = next((row for row in own if row["alias_status"] == "confirmed"), None)
    if confirmed is not None:
        return {"action": "noop", "alias_id": int(confirmed["id"]), "normalized_alias": normalized}
    alias_id = required_writer().record_alias(domain=entity_type, entity_id=entity_id, alias_name=alias_name,
                                      normalized=normalized, origin=str(origin or "")[:160], source_scope=scope,
                                      confirmed_at=storage_timestamp())
    return {"action": "insert", "alias_id": alias_id, "normalized_alias": normalized}


def set_alias_status(connection: sqlite3.Connection, alias_id: int, status: str, *, confirmed_by: str = "",
                     policy: MasterDataPolicy = DEFAULT_POLICY) -> str:
    """把一条别名改成已确认 / 有歧义 / 停用；已是这个状态就零变化。"""

    if status not in {"confirmed", "ambiguous", "deprecated"}:
        raise MasterDataError("master_data_alias_status_invalid", status)
    row = master_source(connection).alias(int(alias_id))
    if row is None:
        raise MasterDataError("master_data_alias_missing", str(alias_id))
    if row["alias_status"] == status:
        return "noop"
    if status == "confirmed":
        if row["entity_type"] in policy.name_types:
            key = row["entity_id"] if row["entity_id"] is not None else row["entity_key"]
            require_alias_identity(connection, row["entity_type"], key, row["normalized_alias"],
                                   exclude_alias_id=alias_id, source_scope=row["source_scope"], policy=policy)
        if any(other["source_scope"] == row["source_scope"] and other["alias_status"] == "confirmed"
               and int(other["id"]) != int(alias_id)
               for other in master_source(connection).aliases_named(row["entity_type"], row["normalized_alias"])):
            raise MasterDataError("master_data_alias_owned_by_other", str(alias_id))
    if status == "confirmed":
        # 叫法只有“已确认”一种（有就是确认了），停用或有歧义的已经不在原生档上了。
        raise MasterDataError("master_data_alias_missing", str(alias_id))
    required_writer().remove_alias(row, note=(f"叫法“{row['alias_name']}”改成有歧义，不再认这一家" if status == "ambiguous" else ""))
    return "update"


def delete_alias(connection: sqlite3.Connection, alias_id: int) -> None:
    native = required_writer()
    row = master_source(connection).alias(int(alias_id))
    if row is not None:
        native.remove_alias(row)


def set_alias_evidence(connection: sqlite3.Connection, alias_id: int, evidence: Any) -> None:
    """只改一条别名的来源证据（如页面叫法的命中次数）；不改指向和状态。"""

    required_writer()  # 不存叫法的来源证据、命中次数（总管 11-27 定）


def move_alias(connection: sqlite3.Connection, alias_id: int, entity_id: int | str) -> None:
    """一条别名改指另一个对象（合并、目录收口时用）。"""

    native = required_writer()
    row = master_source(connection).alias(int(alias_id))
    if row is None:
        raise MasterDataError("master_data_alias_missing", str(alias_id))
    native.move_alias(row, entity_id)


def retire_alias(
    connection: sqlite3.Connection, alias_id: int, *, confirmed_by: str | None = None,
    evidence_update: dict[str, Any] | None = None,
) -> None:
    """停用一条别名；可同时记下谁、为什么停用（并进原有证据）。"""

    row = master_source(connection).alias(int(alias_id))
    if row is None:
        raise MasterDataError("master_data_alias_missing", str(alias_id))
    required_writer().remove_alias(row)


def party_wording_free(connection: sqlite3.Connection, *, party_id: int, alias_name: str,
                       policy: MasterDataPolicy = DEFAULT_POLICY) -> tuple[str, list[dict[str, Any]]]:
    """这个写法能不能当往来方 ``party_id`` 的叫法：不是本公司名、不是别家的正式名／全称（已并进本方的旧名除外）、
    不是别家已确认的叫法。返回归一写法和本方已有的同写法叫法。"""

    if policy.own_company_label(alias_name) is not None:
        raise MasterDataError("master_data_alias_names_own_company", alias_name)
    normalized = normalize_identity(alias_name)
    if not normalized:
        raise MasterDataError("master_data_alias_text_required", "party")
    for other in master_source(connection).parties():
        if int(other["id"]) == int(party_id):
            continue
        names = {normalize_identity(value) for value in (other["canonical_name"], other["legal_name"]) if str(value or "").strip()}
        if normalized not in names:
            continue
        redirect = other["status"] == "deprecated" and other["successor_party_id"] is not None and int(
            other["successor_party_id"]) == int(party_id)
        if not redirect:
            raise MasterDataError("master_data_alias_is_other_canonical", alias_name)
    rows = [row for row in master_source(connection).aliases_named("party", normalized) if row["alias_status"] == "confirmed"]
    if any(int(row["entity_id"]) != int(party_id) for row in rows):
        raise MasterDataError("master_data_alias_owned_by_other", alias_name)
    return normalized, rows


def party_alias_identity(
    connection: sqlite3.Connection,
    *,
    party_id: int,
    raw_text: str,
    canonical_name: str | None = None,
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """一个往来方写法的唯一结论：正式名与别名共用一个身份空间。

    来源范围只是出处，不能为同一个往来方再造一行；已停用且明确合并到本方的旧名可以
    转指本方，其余撞到别的往来方一律拒收。
    """

    party = require_active(connection, "party", party_id)
    alias_name = str(raw_text or "").strip()[:200]
    normalized, rows = party_wording_free(connection, party_id=party_id, alias_name=alias_name, policy=policy)
    canonical = str(canonical_name if canonical_name is not None else party["canonical_name"]).strip()
    if normalized == normalize_identity(canonical):
        return {"action": "canonical_identity_noop", "party_id": int(party_id), "normalized_alias": normalized, "alias_id": None}
    if rows:
        return {"action": "existing_identity_noop", "party_id": int(party_id), "normalized_alias": normalized,
                "alias_id": int(rows[0]["id"])}
    return {"action": "create_identity", "party_id": int(party_id), "normalized_alias": normalized, "alias_id": None}


def remember_decision(
    connection: sqlite3.Connection, *, domain: str, raw_text: str, entity_id: int | str,
    policy: MasterDataPolicy = DEFAULT_POLICY, source_scope: object = "",
) -> str:
    """只读：记住这个写法是零变化（``noop``）还是要新记（``create``）；指向别人时拒收。"""

    domain = str(domain or "").strip().casefold()
    raw_text = str(raw_text or "").strip()
    if domain not in alias_entity_types(policy):
        raise MasterDataError("master_data_alias_entity_type_invalid", domain)
    if not raw_text:
        raise MasterDataError("master_data_alias_text_required", domain)
    if domain in policy.name_types:
        normalized = policy.normalize_alias(domain, raw_text)
        scope = scope_key(source_scope, policy.name_types[domain])
        rows = require_alias_identity(connection, domain, entity_id, normalized, source_scope=scope, policy=policy)
        return "noop" if any(row["alias_status"] == "confirmed" and row["source_scope"] == scope for row in rows) else "create"
    if domain in _ENTITY_TABLES:
        require_active(connection, domain, entity_id)
    if domain == "party":
        identity = party_alias_identity(connection, party_id=entity_id, raw_text=raw_text, policy=policy)
        return "noop" if identity["action"] in {"canonical_identity_noop", "existing_identity_noop"} else "create"
    normalized = policy.normalize_alias(domain, raw_text)
    if domain != "product":
        existing = [row for row in master_source(connection).aliases_named(domain, normalized)
                    if row["alias_status"] in ("confirmed", "deprecated")]
        if existing:
            if any(int(row["entity_id"]) != int(entity_id) for row in existing):
                raise MasterDataError("master_data_alias_owned_by_other", f"{domain}:{raw_text}")
            return "noop"
        return "create"
    rows = master_source(connection).aliases_named("product", normalized)
    if any(row["alias_status"] == "confirmed" and int(row["entity_id"]) != int(entity_id) for row in rows):
        raise MasterDataError("master_data_alias_owned_by_other", f"product:{raw_text}")
    if any(row["alias_status"] == "confirmed" and int(row["entity_id"]) == int(entity_id) for row in rows):
        return "noop"
    return "create"


def remember_confirmed_alias(
    connection: sqlite3.Connection,
    *,
    domain: str,
    raw_text: str,
    entity_id: int | str,
    business_role: str,
    source_scope: str,
    reviewer: str,
    source_key: str,
    review_note: str = "",
    source_kind: str = "historical_governance",
    policy: MasterDataPolicy = DEFAULT_POLICY,
    evidence: dict[str, Any] | None = None,
) -> int | None:
    """记住一个经管理人确认的写法：留一条已确认的待确认名称记录，再把写法记成别名。

    已经是本方的正式名或别名时零变化，返回 None；指向别人时拒收。
    """

    domain = str(domain or "").strip().casefold()
    raw_text = str(raw_text or "").strip()
    if remember_decision(connection, domain=domain, raw_text=raw_text, entity_id=entity_id, policy=policy, source_scope=source_scope) == "noop":
        return None
    if domain in policy.name_types:
        source_scope = scope_key(source_scope, policy.name_types[domain])
    # 管理人确认的写法直接记成叫法，不另记一行已确认的待确认名称（叫法本身就是结果）。
    record_alias(
        connection, entity_type=domain, entity_id=entity_id, alias_name=raw_text,
        source_scope=source_scope if domain in {"party", "product"} or domain in policy.name_types else "",
        origin=MANAGEMENT_REVIEW_ORIGIN, confidence="1", confirmed_by=reviewer, policy=policy,
    )
    return None


def ensure_role(connection: sqlite3.Connection, *, party_id: int, role_key: str) -> bool:
    """往来方角色的唯一写入原语：已有返回 False，新增返回 True。"""

    role_key = str(role_key or "").strip()
    if not role_key:
        raise MasterDataError("master_data_role_required", str(party_id))
    if master_source(connection).party_role(int(party_id), role_key) is not None:
        return False
    required_writer().ensure_role(int(party_id), role_key)
    return True


def upsert_contact(
    connection: sqlite3.Connection, *, party_id: int, contact_name: str, contact_role: str = "", source: str = "",
) -> str:
    name = str(contact_name or "").strip()[:120]
    if not name:
        raise MasterDataError("master_data_contact_name_required", str(party_id))
    normalized = normalize_identity(name)
    role = str(contact_role or "").strip()[:80]
    row = next((item for item in master_source(connection).party_contacts(int(party_id))
                if item["normalized_name"] == normalized), None)
    native = required_writer()
    if row is None:
        native.insert_contact(int(party_id), name, normalized, role)
        return "insert"
    if (row["contact_name"], row["contact_role"], row["status"]) == (name, role, "active"):
        return "noop"
    native.update_contact(row, name=name, role=role, status="active")
    return "update"


_STATUSES = ("active", "deprecated")


_UNCHANGED: Any = object()


def update_contact(
    connection: sqlite3.Connection, contact_id: int, *, contact_name: Any = _UNCHANGED, contact_role: Any = _UNCHANGED,
    status: Any = _UNCHANGED,
) -> dict[str, Any]:
    """改一个联系人的姓名、职务或停用；返回改前的样子。同名联系人在同一往来方下只有一个。

    没给的栏不动；给了空值（None 或空字符串，统一更正入口清空一栏就是 None）就是清空这一栏。"""

    row = master_source(connection).contact(int(contact_id))
    if row is None:
        raise MasterDataError("master_data_contact_missing", str(contact_id))
    name = row["contact_name"] if contact_name is _UNCHANGED else str(contact_name or "").strip()[:120]
    if not name:
        raise MasterDataError("master_data_contact_name_required", str(row["party_id"]))
    role = row["contact_role"] if contact_role is _UNCHANGED else str(contact_role or "").strip()[:80]
    new_status = row["status"] if status is _UNCHANGED else str(status or "")
    if new_status not in _STATUSES:
        raise MasterDataError("master_data_status_invalid", new_status)
    normalized = normalize_identity(name)
    if normalized != row["normalized_name"] and any(
            item["normalized_name"] == normalized and int(item["id"]) != int(contact_id)
            for item in master_source(connection).party_contacts(int(row["party_id"]))):
        raise MasterDataError("master_data_contact_exists", name)
    if (name, role, new_status) != (row["contact_name"], row["contact_role"], row["status"]):
        required_writer().update_contact(row, name=name, role=role, status=new_status)
    return row


def update_identifier(
    connection: sqlite3.Connection, identifier_id: int, *, party_id: Any = None, status: Any = None,
) -> dict[str, Any]:
    """把一个号码改归另一个往来方，或停用 / 恢复它；返回改前的样子。"""

    row = master_source(connection).identifier(int(identifier_id))
    if row is None:
        raise MasterDataError("master_data_identifier_missing", str(identifier_id))
    owner = int(row["party_id"]) if party_id is None else int(party_id)
    new_status = row["status"] if status is None else str(status)
    if new_status not in _STATUSES:
        raise MasterDataError("master_data_status_invalid", new_status)
    if owner != int(row["party_id"]):
        require_active(connection, "party", owner)
    if (owner, new_status) != (int(row["party_id"]), row["status"]):
        native = required_writer()
        if row["status"] == "active":
            native.retire_identifier(row)
        if new_status == "active":
            native.upsert_identifier(owner, row["identifier_type"], row["display_value"], row["normalized_value"])
    return row


def upsert_identifier(
    connection: sqlite3.Connection,
    *,
    party_id: int,
    identifier_type: str,
    value: str,
    source_kind: str = "",
    source_ref: str = "",
    evidence: Any = None,
    confirmed_by: str = "",
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> str:
    """税号、统一信用代码、登记号、电话：一个号码只属于一个往来方。"""

    normalized = normalize_party_identifier(identifier_type, value, policy)
    if not normalized:
        raise MasterDataError("master_data_identifier_value_invalid", identifier_type)
    display = str(value or "").strip()[:80]
    row = master_source(connection).identifier_with_value(identifier_type, normalized)
    native = required_writer()
    if row is None or (int(row["party_id"]) == int(party_id) and row["status"] != "active"):
        native.upsert_identifier(int(party_id), identifier_type, display, normalized)
        return "insert"
    if int(row["party_id"]) == int(party_id):
        return "noop"  # 号码就是原生档上的那一栏／那一行：已在这家身上就是办过了（证据不另存）
    raise MasterDataError("master_data_identifier_owned_by_other", f"{identifier_type}:{row['party_id']}")


def extension_values(table: str, extensions: Any, policy: MasterDataPolicy = DEFAULT_POLICY) -> dict[str, Any]:
    """客户扩展列的取值：只收策略里为这张表声明过的列。"""

    values = dict(extensions or {})
    unknown = set(values) - set(policy.extension_columns.get(table, ()))
    if unknown:
        raise MasterDataError("master_data_attribute_unknown", f"{table}:{sorted(unknown)}")
    return values


def create_product(
    connection: sqlite3.Connection, *, canonical_name: str, product_family: str = "", extensions: Any = None,
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> int:
    extra = extension_values("products", extensions, policy)
    return required_writer().create_product(canonical_name=canonical_name, product_family=product_family, extensions=extra)


def create_unit(
    connection: sqlite3.Connection, *, code: str, display_name: str, dimension: str, factor_to_base: Any = None,
) -> int:
    return required_writer().create_unit(code=code, display_name=display_name, dimension=dimension, factor_to_base=factor_to_base)


_UPDATABLE_FIELDS = {"product": ("canonical_name", "product_family"), "unit": ("display_name", "dimension", "factor_to_base")}


def update_entity(
    connection: sqlite3.Connection, *, domain: str, entity_id: int, patch: Any, policy: MasterDataPolicy = DEFAULT_POLICY,
) -> str:
    """改产品 / 单位的资料列（含客户扩展列）；一样就零变化。"""

    fields = _UPDATABLE_FIELDS.get(domain)
    if fields is None:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    table = _ENTITY_TABLES[domain]
    values = dict(patch or {})
    extension_values(table, {key: value for key, value in values.items() if key not in fields}, policy)
    if "factor_to_base" in values and values["factor_to_base"] not in (None, ""):
        values["factor_to_base"] = str(values["factor_to_base"])
    row = entity_row(connection, domain, entity_id)
    if row is None:
        raise MasterDataError("master_data_resource_missing", f"{domain}:{entity_id}")
    changed = {key: value for key, value in values.items()
               if (None if row[key] is None else str(row[key])) != (None if value is None else str(value))}
    if not changed:
        return "noop"
    native = required_writer()
    (native.update_product if domain == "product" else native.update_unit)(int(entity_id), row, changed)
    return "update"


def deprecate_entity(connection: sqlite3.Connection, *, domain: str, entity_id: int) -> str:
    """停用一个产品 / 单位（往来方的停用走合并）。"""

    if domain not in _UPDATABLE_FIELDS:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    row = entity_row(connection, domain, entity_id)
    if row is None:
        raise MasterDataError("master_data_resource_missing", f"{domain}:{entity_id}")
    if row["status"] == "deprecated":
        return "noop"
    required_writer().deprecate(domain, int(entity_id), row)
    return "update"


def create_party(
    connection: sqlite3.Connection, *, canonical_name: str, legal_name: str = "", roles: Iterable[str] = (),
) -> int:
    return required_writer().create_party(canonical_name=canonical_name, legal_name=legal_name, roles=roles)


def update_party_names(connection: sqlite3.Connection, *, party_id: int, canonical_name: str, legal_name: str) -> str:
    row = require_active(connection, "party", party_id)
    if (row["canonical_name"], row["legal_name"]) == (canonical_name, legal_name):
        return "noop"
    required_writer().update_party_names(int(party_id), row, canonical_name=canonical_name, legal_name=legal_name)
    return "update"


def merge_party_plan(
    connection: sqlite3.Connection, *, source_party_id: int, target_party_id: int, remember_source_as_alias: bool,
) -> dict[str, Any]:
    """只读：往来方合并在主数据里要做的几件事（别名、联系人、角色、待确认名称）。"""

    source = require_active(connection, "party", source_party_id)
    target = require_active(connection, "party", target_party_id)
    if int(source["id"]) == int(target["id"]):
        raise MasterDataError("master_data_merge_same_party", str(source_party_id))
    normalized_source = normalize_identity(source["canonical_name"])
    if remember_source_as_alias and any(
        row["alias_status"] == "confirmed" and int(row["entity_id"]) not in (int(source["id"]), int(target["id"]))
        for row in master_source(connection).aliases_named("party", normalized_source)
    ):
        raise MasterDataError("master_data_alias_owned_by_other", "source name is a third party's alias")
    source_of = master_source(connection)
    target_contacts = {row["normalized_name"] for row in source_of.party_contacts(int(target["id"]))}
    contact_moves = [
        {"id": int(row["id"]), "normalized_name": row["normalized_name"],
         "action": "deprecate_duplicate" if row["normalized_name"] in target_contacts else "move"}
        for row in source_of.party_contacts(int(source["id"]))
    ]
    alias_moves = [
        {"id": int(row["id"]), "action": "deprecate" if (not remember_source_as_alias
                                                         and row["normalized_alias"] == normalized_source) else "move"}
        for row in source_of.entity_aliases("party", int(source["id"]))
    ]
    source_roles = sorted(row[0] for row in source_of.party_role_keys(int(source["id"])))
    target_roles = {row[0] for row in source_of.party_role_keys(int(target["id"]))}
    return {
        "source": {"id": int(source["id"]), "canonical_name": source["canonical_name"]},
        "target": {"id": int(target["id"]), "canonical_name": target["canonical_name"]},
        "remember_source_as_alias": bool(remember_source_as_alias),
        "alias_moves": alias_moves,
        "contact_moves": contact_moves,
        "roles_added": [role for role in source_roles if role not in target_roles],
    }


def merge_party_master_data(
    connection: sqlite3.Connection, plan: dict[str, Any], *, reviewer: str, review_note: str,
    policy: MasterDataPolicy = DEFAULT_POLICY,
) -> None:
    """按合并计划改主数据（ERPNext 原生合并）：别名、联系人改到新往来方，补角色，旧往来方停用并指向新的；
    要记住旧名时把旧正式名记成新往来方的别名。号码留在旧往来方。"""

    required_writer().merge_party(plan, reviewer=reviewer, review_note=review_note)


def record_governance_action(
    connection: sqlite3.Connection,
    *,
    domain: str,
    entity_id: int | str,
    label: str,
    raw_text: str,
    source_kind: str,
    source_field: str,
    before: Any,
    after: Any,
    reviewer: str,
    review_note: str = "",
    module_key: str = "master_data",
    affected_row_ids: Iterable[int] = (),
    action_key: str = "",
    normalized_text: str | None = None,
    canonical_ref: str = "",
    affected_rows: Any = None,
    affected_row_count: int | None = None,
) -> str:
    """一次主数据处理的留痕：改前、改后、谁、为什么。

    ``action_key`` 不给时新编一个；``affected_rows`` 可以给一份自定的受影响清单（如各单据表条数），
    这时 ``affected_row_count`` 一并给出。
    """

    action_key = action_key or f"mdg-{uuid.uuid4().hex}"
    required_writer().governance(domain=domain, entity_id=entity_id, label=label, source_kind=source_kind,
                         source_field=source_field, reviewer=reviewer, review_note=review_note)
    return action_key


def _group_state(connection, value_key: str) -> dict[str, Any] | None:
    source = master_source(connection)
    row = source.name_value("name_group", value_key)
    if row is None:
        return None
    attributes = json.loads(row["attributes_json"] or "{}")
    members = [(member["member_type"], member["member_id"] if member["member_id"] is not None else member["member_key"])
               for member in source.ordered_name_group_members(row["name"])]
    return {"status": row["status"], "member_type": attributes.get("member_type"), "purpose": attributes.get("purpose"),
            "members": members}


def set_name_value(connection, values: dict[str, Any], *, policy: MasterDataPolicy = DEFAULT_POLICY) -> None:
    """受控目录和组目录共用一份主数据物理写者。"""
    before = _group_state(connection, values["value_key"]) if "members" in values else None
    required_writer().set_name_value(values, before)  # 规格家族成员就是货品上的“规格家族”栏，不另派生老栏位


def propose_name_alias(connection, values: dict[str, Any]) -> None:
    key = values["entity_id"]
    required_writer().propose_candidate({**values, "suggested_entity_id": key if isinstance(key, int) else None,
                                 "suggested_entity_key": key if isinstance(key, str) else None})


__all__ = [
    "PARTY_IDENTIFIER_TYPES",
    "alias_entity_types",
    "create_party",
    "create_product",
    "create_unit",
    "delete_alias",
    "deprecate_entity",
    "ensure_role",
    "entity_row",
    "extension_values",
    "merge_party_master_data",
    "move_alias",
    "merge_party_plan",
    "native_writer",
    "normalize_party_identifier",
    "party_alias_identity",
    "party_wording_free",
    "record_alias",
    "record_governance_action",
    "remember_confirmed_alias",
    "remember_decision",
    "require_active",
    "require_alias_identity",
    "required_writer",
    "retire_alias",
    "set_alias_status",
    "update_contact",
    "update_entity",
    "update_identifier",
    "update_party_names",
    "upsert_contact",
    "upsert_identifier",
]
