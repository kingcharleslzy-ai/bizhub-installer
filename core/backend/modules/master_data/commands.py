"""主数据的人工处理：先预览、再写、写完读回来核对。

每种处理都分两段：``plan`` 只读现状，算出要做的几步（零步表示已经是这个样子）；
``apply`` 在同一个事务里重新算一遍，与预览一致才按步写，写完留一条处理记录并读回。

- 预览时记下当时整套主数据的状态；写的时候状态已经变了就拒收，免得一份旧请求把后来
  人工改过的东西改回去；
- 同样的处理做第二次，重新算出来零步，直接返回“零变化”，不写也不再留痕。

支持的处理：新建往来方 / 产品 / 单位，改往来方资料（改名、全称、别名、联系人、号码），
改产品 / 单位，记住一个写法，停用一个写法，补一个往来方角色。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Iterator, Mapping

from . import lookup, writes
from .contracts import digest_json, storage_timestamp
from .erpnext_commands import MANAGEMENT_REVIEW_ORIGIN, native_writer
from .matching import normalize_identity
from .name_types import scope_key, target_key
from .policy import DEFAULT_POLICY, MasterDataPolicy
from .public import MasterDataError
from .schema import STANDARD_TABLE_NAMES
from .source import master_source

CHANGE_KINDS = ("create_entity", "party_profile", "update_entity", "record_alias", "retire_alias", "ensure_role",
                "correct_alias", "set_name_value", "set_name_group", "propose_alias")
_AUDIT_TABLES = {"master_data_governance_actions"}


@dataclass(frozen=True)
class MasterDataChange:
    kind: str
    values: Mapping[str, Any]
    reviewer: str
    review_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "values": dict(self.values), "reviewer": self.reviewer, "review_note": self.review_note}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "MasterDataChange":
        if not isinstance(payload, Mapping) or set(payload) - {"kind", "values", "reviewer", "review_note"}:
            raise TypeError("master-data change fields invalid")
        if not isinstance(payload.get("values"), Mapping):
            raise TypeError("master-data change values must be an object")
        return cls(str(payload["kind"]), dict(payload["values"]), str(payload.get("reviewer") or ""),
                   str(payload.get("review_note") or ""))


@dataclass(frozen=True)
class MasterDataChangePreview:
    change: MasterDataChange
    state_token: str
    plan: Mapping[str, Any]
    preview_digest: str

    def content(self) -> dict[str, Any]:
        return {"change": self.change.to_dict(), "state_token": self.state_token, "plan": dict(self.plan)}

    def to_dict(self) -> dict[str, Any]:
        return {**self.content(), "preview_digest": self.preview_digest}

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "MasterDataChangePreview":
        return cls(MasterDataChange.from_dict(payload["change"]), str(payload["state_token"]), dict(payload["plan"]),
                   str(payload["preview_digest"]))


# 同一事务里的一批写入：受保护合计只在开头、结尾各算一次，整批前后不一致整批拒；单条写入就是批大小 1。
_PROTECTED_BATCH: ContextVar[tuple[int, Callable[[sqlite3.Connection], Any]] | None] = ContextVar(
    "master_data_protected_batch", default=None)


def _guarded_by_batch(connection: sqlite3.Connection, policy: MasterDataPolicy) -> bool:
    active = _PROTECTED_BATCH.get()
    return active is not None and active == (id(connection), policy.protected_projection)


@contextmanager
def protected_batch(connection: sqlite3.Connection, policy: MasterDataPolicy | None) -> Iterator[None]:
    """一批写入（同一事务）共用一次受保护合计比对：开头算一次、结尾再算一次，不一致整批拒（调用方事务回滚）。
    批里预览与执行的状态令牌都不含合计（同一事务、前后由这一处比对）；已在同一批里或不写（policy=None）就不套。"""

    if (policy is None or policy.protected_projection is None or _guarded_by_batch(connection, policy)
            or native_writer() is not None):
        # 全量历史站：受保护合计数的是冻结的老库单据，主档写不动它们，不用前后比。
        yield
        return
    before = policy.protected_projection(connection)
    token = _PROTECTED_BATCH.set((id(connection), policy.protected_projection))
    try:
        yield
    finally:
        _PROTECTED_BATCH.reset(token)
    if policy.protected_projection(connection) != before:
        raise MasterDataError("master_data_protected_projection_changed", "batch")


def _state_token(connection: sqlite3.Connection, policy: MasterDataPolicy) -> str:
    tables = [name for name in STANDARD_TABLE_NAMES if name not in _AUDIT_TABLES]
    payload = master_source(connection).standard_state(tables)
    if payload is None:
        # 全量历史站不为一个口令整份取主档；执行时照计划重算、和预览不一致就拒收（见 apply_change_in_transaction）。
        return digest_json({"state": "erpnext-native"})
    if policy.protected_projection is not None and not _guarded_by_batch(connection, policy):
        payload["protected_projection"] = policy.protected_projection(connection)
    return digest_json(payload)


def _text(values: Mapping[str, Any], key: str, limit: int) -> str:
    return " ".join(str(values.get(key) or "").split())[:limit]


# ---------------------------------------------------------------- planners


def _plan_create(connection: sqlite3.Connection, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    values = change.values
    domain = str(values.get("domain") or "").strip().casefold()
    name = _text(values, "canonical_name", 200)
    if domain not in {"party", "product", "unit"}:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    if not name:
        raise MasterDataError("master_data_identity_invalid", "canonical name is required")
    if domain == "party":
        roles = list(dict.fromkeys(str(item).strip() for item in values.get("roles") or [] if str(item).strip()))
        if not roles:
            raise MasterDataError("master_data_role_required", name)
        legal = _text(values, "legal_name", 240)
        existing = [(row["id"], row["canonical_name"], row["status"]) for row in master_source(connection).parties()]
        same = sorted(int(row[0]) for row in existing if row[1] == name)
        if same:
            # 已有同名、在用的往来方且角色齐全：这次新建零变化。已停用的同名往来方照旧拒收。
            have = {row[0] for row in master_source(connection).party_role_keys(same[0])}
            if set(roles) <= have and next(row[2] for row in existing if int(row[0]) == same[0]) == "active":
                return {"ops": [], "entity": {"domain": "party", "id": same[0]}}
            raise MasterDataError("master_data_catalog_conflict", f"party:{name}")
        if any(normalize_identity(row[1]) == normalize_identity(name) for row in existing):
            raise MasterDataError("master_data_catalog_conflict", f"party:{name}")
        # identity_values：调用方已经归一好的号码（只用来查是不是已有的往来方）。
        identity_values = [writes.normalize_party_identifier(item["identifier_type"], item["value"], policy)
                           for item in values.get("identifiers") or []]
        identity_values += [str(item) for item in values.get("identity_values") or [] if str(item or "").strip()]
        for wording in dict.fromkeys(item for item in (name, legal) if item):
            found = lookup.resolve(connection, "party", wording, context={"identity_values": identity_values},
                                   policy=policy)
            if found.status not in {"new", "invalid"}:
                refs = [found.entity_id] if found.entity_id is not None else list(found.candidate_ids)
                raise MasterDataError("master_data_party_exists", f"reuse party:{refs} ({found.status}/{found.method})")
        return {"ops": [{"op": "create_party", "canonical_name": name, "legal_name": legal, "roles": roles}],
                "entity": {"domain": "party", "id": None}}
    if domain == "product":
        family = _text(values, "product_family", 80)
        extensions = writes.extension_values("products", values.get("extensions"), policy)
        rows = [dict(row) for row in master_source(connection).products()]
        same = [row for row in rows if row["canonical_name"] == name]
        if same and (same[0]["product_family"], same[0]["status"]) == (family, "active") and all(
                same[0][key] == value for key, value in extensions.items()):
            return {"ops": [], "entity": {"domain": "product", "id": int(same[0]["id"])}}
        if same or any(normalize_identity(row["canonical_name"]) == normalize_identity(name) for row in rows):
            raise MasterDataError("master_data_catalog_conflict", f"product:{name}")
        return {"ops": [{"op": "create_product", "canonical_name": name, "product_family": family,
                         "extensions": extensions}], "entity": {"domain": "product", "id": None}}
    code = _text(values, "code", 40)
    dimension = _text(values, "dimension", 40)
    if not code or not dimension:
        raise MasterDataError("master_data_identity_invalid", "unit requires code and dimension")
    factor = values.get("factor_to_base")
    factor_text = None if factor in (None, "") else str(factor)
    rows = [(row["id"], row["canonical_code"], row["display_name"], row["dimension"], row["factor_to_base"], row["status"])
            for row in master_source(connection).units()]
    same = [row for row in rows if row[1] == code]
    if same and (same[0][2], same[0][3], None if same[0][4] is None else str(same[0][4]), same[0][5]) == (
            name, dimension, factor_text, "active"):
        return {"ops": [], "entity": {"domain": "unit", "id": int(same[0][0])}}
    if same or any(row[1].casefold() == code.casefold() or normalize_identity(row[2]) == normalize_identity(name)
                   for row in rows):
        raise MasterDataError("master_data_catalog_conflict", f"unit:{code}")
    return {"ops": [{"op": "create_unit", "code": code, "display_name": name, "dimension": dimension,
                     "factor_to_base": factor_text}], "entity": {"domain": "unit", "id": None}}


def _plan_party_profile(connection: sqlite3.Connection, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    values = change.values
    party_id = int(values.get("party_id") or 0)
    party = writes.require_active(connection, "party", party_id)
    role = _text(values, "business_role", 40)
    source = master_source(connection)
    if role and source.party_role(party_id, role) is None:
        raise MasterDataError("master_data_role_missing", f"party:{party_id}:{role}")
    canonical = _text(values, "canonical_name", 200)
    legal = _text(values, "legal_name", 240)
    contact = _text(values, "contact_name", 120)
    contact_role = _text(values, "contact_role", 80)
    disposition = str(values.get("previous_name_disposition") or "confirmed_alias")
    if not canonical:
        raise MasterDataError("master_data_identity_invalid", "canonical name is required")
    if disposition not in {"confirmed_alias", "rejected_erroneous_name"}:
        raise MasterDataError("master_data_previous_name_disposition_invalid", disposition)
    # Name already equal: nothing left to reject (the post-write recheck and a resend are zero steps).
    changed = canonical != party["canonical_name"]
    identifiers = []
    for item in values.get("identifiers") or []:
        identifier_type = str(item.get("identifier_type") or "").strip()
        normalized = writes.normalize_party_identifier(identifier_type, item.get("value"), policy)
        if not normalized:
            raise MasterDataError("master_data_identifier_value_invalid", identifier_type)
        identifiers.append({"identifier_type": identifier_type, "value": _text(item, "value", 80),
                            "normalized_value": normalized})
    identifiers = sorted({(i["identifier_type"], i["normalized_value"]): i for i in identifiers}.values(),
                         key=lambda item: (item["identifier_type"], item["normalized_value"]))
    requested = {item for item in (_text({"v": value}, "v", 200) for value in values.get("aliases") or []) if item}
    if changed and disposition == "confirmed_alias":
        requested.add(str(party["canonical_name"]))
    if changed and disposition == "rejected_erroneous_name" and normalize_identity(party["canonical_name"]) in {
            normalize_identity(item) for item in requested}:
        raise MasterDataError("master_data_previous_name_disposition_invalid", "a rejected old name cannot also be an alias")
    if legal and legal != canonical:
        requested.add(legal)
    wanted = {normalize_identity(item) for item in (canonical, legal) if item}
    for other in source.active_party_names():
        if int(other["id"]) == party_id:
            continue
        if wanted & {normalize_identity(item) for item in (other["canonical_name"], other["legal_name"]) if item}:
            raise MasterDataError("master_data_catalog_conflict", "requested party name is owned by another active party")
    writes.party_alias_identity(connection, party_id=party_id, raw_text=canonical, canonical_name=canonical, policy=policy)
    ops: list[dict[str, Any]] = []
    if (party["canonical_name"], party["legal_name"]) != (canonical, legal):
        ops.append({"op": "update_party_names", "party_id": party_id, "canonical_name": canonical, "legal_name": legal})
    aliases = [row for row in source.entity_aliases("party", party_id) if row["alias_status"] == "confirmed"]
    for row in aliases:
        if normalize_identity(row["alias_name"]) == normalize_identity(canonical):
            ops.append({"op": "delete_alias", "alias_id": int(row["id"])})
        elif changed and disposition == "rejected_erroneous_name" and normalize_identity(row["alias_name"]) == normalize_identity(party["canonical_name"]):
            ops.append({"op": "set_alias_status", "alias_id": int(row["id"]), "status": "deprecated"})
    for alias in sorted(requested):
        decision = writes.party_alias_identity(connection, party_id=party_id, raw_text=alias, canonical_name=canonical,
                                               policy=policy)
        if decision["action"] == "create_identity":
            ops.append({"op": "remember_confirmed_alias", "domain": "party", "raw_text": alias, "entity_id": party_id,
                        "business_role": role})
    for item in identifiers:
        owner = source.identifier_with_value(item["identifier_type"], item["normalized_value"])
        if owner is not None and int(owner["party_id"]) != party_id and owner["status"] == "active":
            raise MasterDataError("master_data_identifier_owned_by_other", item["identifier_type"])
    evidence = policy.identifier_evidence(connection, legal, identifiers, role) if identifiers else []
    for item in identifiers:
        item_evidence = next((entry for entry in evidence if entry.get("identifierType") == item["identifier_type"]
                              and entry.get("normalizedValue") == item["normalized_value"]), {})
        current = source.identifier_with_value(item["identifier_type"], item["normalized_value"])
        wanted_evidence = json.dumps(item_evidence, ensure_ascii=False, sort_keys=True)
        if current is not None and source.native and int(current["party_id"]) == party_id:
            continue  # 全量历史站号码就在这家的原生档上（显示写法、证据不另存）：办过了
        if current is None or (current["display_value"], current["status"], current["evidence_json"]) != (
                item["value"], "active", wanted_evidence):
            ops.append({"op": "upsert_identifier", "party_id": party_id, "identifier_type": item["identifier_type"],
                        "value": item["value"], "evidence": item_evidence})
    if contact:
        row = next((item for item in source.party_contacts(party_id)
                    if item["normalized_name"] == normalize_identity(contact)), None)
        if row is None or (row["contact_name"], row["contact_role"], row["status"]) != (contact, contact_role, "active"):
            ops.append({"op": "upsert_contact", "party_id": party_id, "contact_name": contact, "contact_role": contact_role})
    return {
        "ops": ops,
        "entity": {"domain": "party", "id": party_id},
        "before": {"canonical_name": party["canonical_name"], "legal_name": party["legal_name"]},
        "after": {"canonical_name": canonical, "legal_name": legal, "previous_name_disposition": disposition,
                  "business_role": role, "identifier_evidence": evidence},
    }


def _plan_update_entity(connection: sqlite3.Connection, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    values = change.values
    domain = str(values.get("domain") or "")
    entity_id = int(values.get("entity_id") or 0)
    if domain not in {"product", "unit"}:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    row = writes.require_active(connection, domain, entity_id)
    table = "products" if domain == "product" else "measurement_units"
    fields = {"product": ("canonical_name", "product_family"),
              "unit": ("display_name", "dimension", "factor_to_base")}[domain] + tuple(policy.extension_columns.get(table, ()))
    unknown = set(values) - {"domain", "entity_id", "keep_previous_name_as_alias", *fields}
    if unknown:
        raise MasterDataError("master_data_attribute_unknown", f"{domain}:{sorted(unknown)}")
    # 换算系数空着是“不换算”（None）；文字栏给了 None（统一更正入口清空一栏）就是清空成空字符串，不当成“None”这几个字。
    patch = {key: (None if values[key] in (None, "") and key == "factor_to_base" else str(values[key] or "").strip())
             for key in fields if key in values}
    current = {key: (None if row[key] is None else str(row[key])) for key in fields}
    patch = {key: value for key, value in patch.items() if value != current[key] and (value, current[key]) != ("", None)}
    name_key = fields[0]
    if not patch:
        return {"ops": [], "entity": {"domain": domain, "id": entity_id}}
    if name_key in patch:
        if not patch[name_key]:
            raise MasterDataError("master_data_identity_invalid", f"{domain} name is required")
        others = master_source(connection).products() if domain == "product" else master_source(connection).units()
        for other in others:
            if int(other["id"]) == entity_id:
                continue
            if normalize_identity(other[name_key]) == normalize_identity(patch[name_key]):
                raise MasterDataError("master_data_catalog_conflict", f"{domain}:{patch[name_key]}")
    ops: list[dict[str, Any]] = [{"op": "update_entity", "domain": domain, "entity_id": entity_id, "patch": patch}]
    if name_key in patch:
        # 改成的新名字原来记成了它的写法（比如改名再改回）：新名字已是正式名称，删掉那条写法（同往来方改名）。
        ops.extend({"op": "delete_alias", "alias_id": int(alias["id"])}
                   for alias in master_source(connection).entity_aliases(domain, entity_id)
                   if alias["alias_status"] == "confirmed"
                   and normalize_identity(alias["alias_name"]) == normalize_identity(patch[name_key]))
    if name_key in patch and values.get("keep_previous_name_as_alias", True):
        ops.append({"op": "remember_confirmed_alias", "domain": domain, "raw_text": str(row[name_key]),
                    "entity_id": entity_id, "business_role": ""})
    return {"ops": ops, "entity": {"domain": domain, "id": entity_id}, "before": current,
            "after": {**current, **patch}}


def _plan_alias(connection: sqlite3.Connection, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    values = change.values
    domain = str(values.get("domain") or "").strip().casefold()
    if domain not in writes.alias_entity_types(policy):
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    entity_id = (target_key(values.get("entity_id"), policy.name_types[domain]) if domain in policy.name_types
                 else int(values.get("entity_id") or 0))
    raw_text = _text(values, "alias_name", 240)
    scope = scope_key(values.get("source_scope"), policy.name_types[domain]) if domain in policy.name_types else _text(values, "source_scope", 160)
    target_column = "entity_id" if isinstance(entity_id, int) else "entity_key"
    if change.kind == "retire_alias":
        normalized = policy.normalize_alias(domain, raw_text)
        rows = [row for row in master_source(connection).aliases_named(domain, normalized)
                if row[target_column] == entity_id and (domain not in policy.name_types or row["source_scope"] == scope)]
        if not rows:
            raise MasterDataError("master_data_alias_missing", f"{domain}:{entity_id}:{raw_text}")
        return {"ops": [{"op": "set_alias_status", "alias_id": int(row["id"]), "status": "deprecated"}
                        for row in rows if row["alias_status"] != "deprecated"],
                "entity": {"domain": domain, "id": entity_id}}
    decision = writes.remember_decision(connection, domain=domain, raw_text=raw_text, entity_id=entity_id, policy=policy, source_scope=scope)
    ops = [] if decision == "noop" else [{
        "op": "remember_confirmed_alias", "domain": domain, "raw_text": raw_text, "entity_id": entity_id,
        "business_role": _text(values, "business_role", 40), "source_scope": scope}]
    if ops and isinstance(values.get("evidence"), Mapping):
        # 搬移既有关系时带上原来源证据；不改变确认语义。
        ops[0]["evidence"] = dict(values["evidence"])
    return {"ops": ops, "entity": {"domain": domain, "id": entity_id}}


def _plan_name_value(connection, change, policy):
    values = change.values
    domain = "name_group" if change.kind == "set_name_group" else str(values.get("domain") or "")
    declaration = policy.name_types.get(domain)
    if declaration is None or declaration.table != "master_data_name_values":
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    key = target_key(values.get("value_key"), declaration)
    name = str(values.get("canonical_name") or "").strip()
    status = values.get("status", "active")
    if not name or len(name) > 240 or status not in {"active", "deprecated"}:
        raise MasterDataError("master_data_identity_invalid", domain)
    normalized = policy.normalize_alias(domain, name)
    current = master_source(connection).name_value(domain, key)
    clash = master_source(connection).name_value_named(domain, normalized, key)
    if clash or (current and current["owner"] != declaration.owner):
        raise MasterDataError("master_data_catalog_conflict", f"{domain}:{key}")
    for alias in lookup.aliases(connection, domain, ("confirmed",)):
        if alias["normalized_alias"] == normalized and (alias["entity_id"] or alias["entity_key"]) != key:
            raise MasterDataError("master_data_alias_owned_by_other", name)
    attributes = dict(values.get("attributes") or {})
    after = {"domain": domain, "value_key": key, "canonical_name": name, "normalized_name": normalized,
             "owner": declaration.owner, "status": status,
             "attributes_json": json.dumps(attributes, ensure_ascii=False, sort_keys=True)}
    before = {key: current[key] for key in after} if current else {}
    if domain == "name_group":
        member_domain = str(values.get("member_type") or "")
        member_declaration = policy.name_types.get(member_domain)
        legacy_member = member_declaration is None and member_domain in writes.alias_entity_types(policy)
        if member_domain == domain or not (legacy_member or member_declaration and member_declaration.allow_groups):
            raise MasterDataError("master_data_group_type_invalid", member_domain)
        purpose = str(values.get("purpose") or "").strip()
        if not purpose:
            raise MasterDataError("master_data_group_purpose_required", key)
        after["attributes_json"] = json.dumps({"member_type": member_domain, "purpose": purpose}, sort_keys=True)
        members = []
        for member in values.get("members") or []:
            if legacy_member:
                if isinstance(member, bool) or not isinstance(member, int) or member <= 0:
                    raise ValueError("name identity must be a positive integer")
            else:
                member = target_key(member, member_declaration)
            writes.require_active(connection, member_domain, member, policy=policy)
            if member not in [item["id"] for item in members]:
                members.append({"domain": member_domain, "id": member})
        if not members:
            raise MasterDataError("master_data_group_members_required", key)
        after["members"] = sorted(members, key=lambda item: str(item["id"]))
        old_members = master_source(connection).ordered_name_group_members(current["name"]) if current else []
        before["members"] = sorted([{"domain": item["member_type"], "id": item["member_id"] if item["member_id"] is not None else item["member_key"]} for item in old_members], key=lambda item: str(item["id"]))
    return {"ops": [] if before == after else [{"op": "set_name_value", "values": after}],
            "entity": {"domain": domain, "id": key}, "before": before, "after": after}


def _plan_proposal(connection, change, policy):
    values = change.values
    domain = str(values.get("domain") or "")
    if domain not in policy.name_types:
        raise MasterDataError("master_data_resource_kind_invalid", domain)
    key = target_key(values.get("entity_id"), policy.name_types[domain])
    writes.require_active(connection, domain, key, policy=policy)
    raw_text = str(values.get("alias_name") or "").strip()
    source = str(values.get("source_key") or "").strip()
    if not raw_text or len(raw_text) > 240 or not source or len(source) > 240:
        raise MasterDataError("master_data_identity_invalid", domain)
    scope = scope_key(values.get("source_scope"), policy.name_types[domain])
    if len(scope) > 160:
        raise MasterDataError("master_data_scope_too_long", domain)
    normalized = policy.normalize_alias(domain, raw_text)
    existing = master_source(connection).proposal_candidate(domain, normalized, source, key, scope)
    after = {"domain": domain, "entity_id": key, "raw_text": raw_text, "normalized_text": normalized,
             "source_scope": scope, "source_key": source}
    if existing and ((existing["suggested_entity_id"] if existing["suggested_entity_id"] is not None else existing["suggested_entity_key"]) != key or existing["source_scope"] != scope):
        raise MasterDataError("master_data_candidate_conflict", source)
    return {"ops": [] if existing else [{"op": "propose_alias", "values": after}],
            "entity": {"domain": domain, "id": key}}


def _plan_alias_correction(connection: sqlite3.Connection, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    values = change.values
    alias_id = int(values.get("alias_id") or 0)
    row = master_source(connection).alias(alias_id)
    if row is None:
        raise MasterDataError("master_data_alias_missing", str(alias_id))
    domain = row["entity_type"]
    if domain not in writes.alias_entity_types(policy):
        raise MasterDataError("master_data_alias_entity_type_invalid", domain)
    before = {"entity_id": row["entity_id"] if row["entity_id"] is not None else row["entity_key"],
              "alias_status": row["alias_status"]}
    target = values.get("entity_id", before["entity_id"])
    target = target_key(target, policy.name_types[domain]) if domain in policy.name_types else int(target)
    after = {"entity_id": target,
             "alias_status": values.get("alias_status", row["alias_status"])}
    if after["alias_status"] not in {"confirmed", "ambiguous", "deprecated"}:
        raise MasterDataError("master_data_alias_status_invalid", str(after["alias_status"]))
    if after["entity_id"] != before["entity_id"] or after["alias_status"] == "confirmed":
        writes.require_active(connection, domain, after["entity_id"], policy=policy)
    if after["alias_status"] == "confirmed":
        if domain == "party" and policy.own_company_label(row["alias_name"]) is not None:
            raise MasterDataError("master_data_alias_names_own_company", row["alias_name"])
        writes.require_alias_identity(connection, domain, after["entity_id"], row["normalized_alias"],
                                      exclude_alias_id=alias_id, source_scope=row["source_scope"], policy=policy)
    ops = []
    # 先撤确认再改指，按最终状态校验。
    if after["alias_status"] != before["alias_status"] and after["alias_status"] != "confirmed":
        ops.append({"op": "set_alias_status", "alias_id": alias_id, "status": after["alias_status"]})
    if after["entity_id"] != before["entity_id"]:
        ops.append({"op": "move_alias", "alias_id": alias_id, "entity_id": after["entity_id"]})
    if after["alias_status"] != before["alias_status"] and after["alias_status"] == "confirmed":
        ops.append({"op": "set_alias_status", "alias_id": alias_id, "status": "confirmed"})
    return {"ops": ops, "entity": {"domain": domain, "id": after["entity_id"]},
            "before": before, "after": after, "label": row["alias_name"], "alias_id": alias_id}


def _plan_role(connection: sqlite3.Connection, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    party_id = int(change.values.get("party_id") or 0)
    role = _text(change.values, "role_key", 40)
    writes.require_active(connection, "party", party_id)
    if not role:
        raise MasterDataError("master_data_role_required", str(party_id))
    exists = master_source(connection).party_role(party_id, role)
    return {"ops": [] if exists else [{"op": "ensure_role", "party_id": party_id, "role_key": role}],
            "entity": {"domain": "party", "id": party_id}}


_PLANNERS: dict[str, Callable[[sqlite3.Connection, MasterDataChange, MasterDataPolicy], dict[str, Any]]] = {
    "propose_alias": _plan_proposal,
    "set_name_value": _plan_name_value,
    "set_name_group": _plan_name_value,
    "create_entity": _plan_create,
    "party_profile": _plan_party_profile,
    "update_entity": _plan_update_entity,
    "record_alias": _plan_alias,
    "retire_alias": _plan_alias,
    "correct_alias": _plan_alias_correction,
    "ensure_role": _plan_role,
}


def _plan(connection: sqlite3.Connection, change: MasterDataChange, policy: MasterDataPolicy) -> dict[str, Any]:
    planner = _PLANNERS.get(change.kind)
    if planner is None:
        raise MasterDataError("master_data_change_kind_invalid", change.kind)
    if not change.reviewer.strip():
        raise MasterDataError("master_data_reviewer_required", change.kind)
    return planner(connection, change, policy)


# ---------------------------------------------------------------- executor


def _execute(connection: sqlite3.Connection, change: MasterDataChange, plan: Mapping[str, Any],
             policy: MasterDataPolicy, action_key: str) -> dict[str, Any]:
    entity = dict(plan["entity"])
    for index, op in enumerate(plan["ops"]):
        kind = op["op"]
        if kind == "create_party":
            entity["id"] = writes.create_party(connection, canonical_name=op["canonical_name"],
                                               legal_name=op["legal_name"], roles=op["roles"])
        elif kind == "create_product":
            entity["id"] = writes.create_product(connection, canonical_name=op["canonical_name"],
                                                 product_family=op["product_family"],
                                                 extensions=op.get("extensions"), policy=policy)
        elif kind == "create_unit":
            entity["id"] = writes.create_unit(connection, code=op["code"], display_name=op["display_name"],
                                              dimension=op["dimension"], factor_to_base=op["factor_to_base"])
        elif kind == "update_party_names":
            writes.update_party_names(connection, party_id=op["party_id"], canonical_name=op["canonical_name"],
                                      legal_name=op["legal_name"])
        elif kind == "update_entity":
            writes.update_entity(connection, domain=op["domain"], entity_id=op["entity_id"], patch=op["patch"],
                                 policy=policy)
        elif kind == "delete_alias":
            writes.delete_alias(connection, op["alias_id"])
        elif kind == "set_alias_status":
            writes.set_alias_status(connection, op["alias_id"], op["status"], confirmed_by=change.reviewer, policy=policy)
        elif kind == "move_alias":
            writes.move_alias(connection, op["alias_id"], op["entity_id"])
        elif kind == "remember_confirmed_alias" and (native := native_writer()) is not None:
            # 全量历史站按计划直接记叫法（计划已按此刻的 ERPNext 核过身份；同批改名后的档按新名挂）。
            domain = op["domain"]
            native.record_alias(domain=domain, entity_id=op["entity_id"], alias_name=str(op["raw_text"])[:240],
                                normalized=policy.normalize_alias(domain, op["raw_text"]), origin=MANAGEMENT_REVIEW_ORIGIN,
                                source_scope=op.get("source_scope", "") if domain == "product" else "",
                                confirmed_at=storage_timestamp())
        elif kind == "remember_confirmed_alias":
            writes.remember_confirmed_alias(
                connection, domain=op["domain"], raw_text=op["raw_text"], entity_id=op["entity_id"],
                business_role=op.get("business_role", ""), source_scope=op.get("source_scope", ""),
                reviewer=change.reviewer, source_key=f"{action_key}:alias:{index}", review_note=change.review_note,
                policy=policy, evidence=op.get("evidence"),
            )
        elif kind == "set_name_value":
            writes.set_name_value(connection, op["values"], policy=policy)
        elif kind == "propose_alias":
            writes.propose_name_alias(connection, op["values"])
        elif kind == "upsert_identifier":
            writes.upsert_identifier(
                connection, party_id=op["party_id"], identifier_type=op["identifier_type"], value=op["value"],
                source_kind="party_profile_owner", source_ref=action_key, evidence=op["evidence"],
                confirmed_by=change.reviewer, policy=policy,
            )
        elif kind == "upsert_contact":
            writes.upsert_contact(connection, party_id=op["party_id"], contact_name=op["contact_name"],
                                  contact_role=op["contact_role"], source=action_key)
        elif kind == "ensure_role":
            writes.ensure_role(connection, party_id=op["party_id"], role_key=op["role_key"])
        else:
            raise MasterDataError("master_data_change_op_invalid", kind)
    return entity


def _readback(connection: sqlite3.Connection, change: MasterDataChange, plan: Mapping[str, Any], entity: Mapping[str, Any],
              policy: MasterDataPolicy) -> dict[str, Any]:
    """写完重新算一遍：同样的处理此刻应当是零步。

    全量历史站这一刻还没交给 ERPNext（整批一次交）：交完由写口按名回读动到的几张档逐条核，这里不重算。"""

    if native_writer() is not None:
        return {"domain": entity["domain"], "entity_id": entity.get("id"), "entity": None}
    replanned = _plan(connection, change, policy)
    if replanned["ops"]:
        raise MasterDataError("master_data_readback_drift", f"{change.kind}: {len(replanned['ops'])} step(s) still pending")
    row = writes.entity_row(connection, entity["domain"], entity["id"], policy=policy) if entity.get("id") and (
        entity["domain"] in {"party", "product", "unit"} or entity["domain"] in policy.name_types) else None
    return {"domain": entity["domain"], "entity_id": entity.get("id"), "entity": row}


def preview_change_in_transaction(
    connection: sqlite3.Connection, change: MasterDataChange, *, policy: MasterDataPolicy = DEFAULT_POLICY,
) -> MasterDataChangePreview:
    plan = _plan(connection, change, policy)
    token = _state_token(connection, policy)
    body = {"change": change.to_dict(), "state_token": token, "plan": plan}
    return MasterDataChangePreview(change, token, plan, digest_json(body))


def apply_change_in_transaction(
    connection: sqlite3.Connection, preview: MasterDataChangePreview, *, policy: MasterDataPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    if digest_json(preview.content()) != preview.preview_digest:
        raise MasterDataError("master_data_preview_content_drift", "preview digest differs")
    change = preview.change
    plan = _plan(connection, change, policy)
    if not plan["ops"]:
        entity = dict(plan["entity"])
        return {"disposition": "idempotent_noop", "kind": change.kind,
                "readback": _readback(connection, change, plan, entity, policy)}
    if _state_token(connection, policy) != preview.state_token:
        raise MasterDataError("master_data_state_generation_drift", "master data changed since preview")
    if digest_json(plan) != digest_json(dict(preview.plan)):
        raise MasterDataError("master_data_preview_content_drift", "plan differs from preview")
    action_key = f"mdg-{uuid.uuid4().hex}"
    native = native_writer()
    mark = native.checkpoint() if native is not None else 0
    with protected_batch(connection, policy):
        entity = _execute(connection, change, plan, policy, action_key)
    readback = _readback(connection, change, plan, entity, policy)
    if native is not None and not native.wrote_since(mark):
        # 全量历史站：计划里的几步在 ERPNext 上本来就是这个样子（如号码已在这家），零写入、不留处理记录。
        return {"disposition": "idempotent_noop", "kind": change.kind, "readback": readback}
    label = str(plan.get("label") or "")
    if not label and native is not None:
        label = str(plan.get("after", {}).get("canonical_name") or change.values.get("canonical_name") or "")
    if readback["entity"] and not label:
        label = str(readback["entity"].get("canonical_name") or readback["entity"].get("display_name") or "")
    audit_key = writes.record_governance_action(
        connection, domain=entity["domain"], entity_id=entity["id"], label=label,
        raw_text=str(plan.get("before", {}).get("canonical_name") or label), source_kind=_SOURCE_KIND[change.kind],
        source_field="master_data_aliases" if change.kind == "correct_alias" else change.kind,
        before={"plan_before": plan.get("before", {})},
        after={"plan_after": plan.get("after", {}), "ops": list(plan["ops"]), "action_key": action_key},
        reviewer=change.reviewer, review_note=change.review_note,
        affected_row_ids=[plan["alias_id"]] if change.kind == "correct_alias" else (),
    )
    return {"disposition": "applied", "kind": change.kind, "action_key": audit_key, "readback": readback}


_SOURCE_KIND = {
    "propose_alias": "master_data_alias_candidates",
    "set_name_value": "master_data_name_values",
    "set_name_group": "master_data_name_values",
    "create_entity": "master_data_catalog",
    "party_profile": "business_parties",
    "update_entity": "master_data_catalog",
    "record_alias": "master_data_aliases",
    "retire_alias": "master_data_aliases",
    "correct_alias": "business_edit",
    "ensure_role": "business_party_roles",
}


__all__ = [
    "CHANGE_KINDS",
    "MasterDataChange",
    "MasterDataChangePreview",
    "apply_change_in_transaction",
    "preview_change_in_transaction",
    "protected_batch",
]
