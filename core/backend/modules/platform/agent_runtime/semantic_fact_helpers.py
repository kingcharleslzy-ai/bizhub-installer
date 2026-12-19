"""Shared semantic fact payload helpers used by semantic compilers and policies.

自 refactor-backlog compiler 拆分 ③ 自客户模块 semantic_normalization 同名
helper 原样下沉（函数体逐字不变，仅去前导下划线改为公开名）。平台层共享
helper：不含客户名、客户路径或客户规则；不得反向导入客户模块或总 compiler。
"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re
from typing import Any
import unicodedata

from .business_agent_registry import get_runtime_record_spec

SERVER_CONTEXT_BINDING_ORIGIN = "server_deterministic"

__all__ = [
    "BLOCK_COUNT_WITH_UNIT_RE",
    "MASTER_DATA_NAME_FIELD_DOMAINS",
    "MASTER_ID_FIELD_NAME_FIELDS",
    "PARTY_NAME_FIELD_ROLES",
    "PARTY_ROLE_BY_FIELD_TOKEN",
    "SERVER_CONTEXT_BINDING_ORIGIN",
    "TARGETED_IDENTITY_BLIND_REGION",
    "VISIBLE_NUMBER_TOKEN_RE",
    "append_semantic_root_note",
    "bind_model_formal_refs",
    "master_data_candidate_results",
    "find_semantic_fact",
    "has_image_source",
    "normalized_party_identity",
    "normalized_party_source_text",
    "normalized_source_identifier",
    "party_alias_canonical_map_from_tool_bundle",
    "party_texts_same_formal_party",
    "semantic_fact",
    "semantic_observed_value",
    "semantic_collection_values",
    "semantic_text_value",
    "set_semantic_number_fact",
    "set_semantic_text_fact",
]


# The one field-name table for master-data name fields: the trading role a
# party name field names, or "" when the field names a party without a
# trading role (logistics, money flow, issuing never make a buyer or seller).
PARTY_NAME_FIELD_ROLES: dict[str, str] = {
    **dict.fromkeys(
        ("customer_name", "customer_legal_name", "buyer_name", "buyer_legal_name"),
        "customer",
    ),
    **dict.fromkeys(
        ("supplier", "supplier_name", "supplier_legal_name", "seller_name", "seller_legal_name"),
        "supplier",
    ),
    # 外发加工单的 vendor 是加工方（与 vendor_party_id 按 processor 解析一致）。
    **dict.fromkeys(("processor_name", "vendor_name"), "processor"),
    **dict.fromkeys(
        (
            "company_name",
            "consignee_name",
            "consignor_name",
            "issuer_legal_name",
            "legal_name",
            "party_name",
            "payee_name",
            "payer_name",
            "recipient_company",
            "recipient_name",
            "shipper_name",
        ),
        "",
    ),
}
MASTER_DATA_NAME_FIELD_DOMAINS: dict[str, str] = {
    **dict.fromkeys(PARTY_NAME_FIELD_ROLES, "party"),
    **dict.fromkeys(("spec", "target_spec_text"), "spec"),
    **dict.fromkeys(("unit", "quantity_unit"), "unit"),
}
# ``customer_party_id`` / ``vendor_party_id`` -> role, from the same table.
PARTY_ROLE_BY_FIELD_TOKEN: dict[str, str] = {
    field.split("_", 1)[0]: role
    for field, role in PARTY_NAME_FIELD_ROLES.items()
    if role
}
# 正式编号字段 <- 同一行里写它名称的字段：模型选定的正式对象、人工答复补的编号都按这张表落位。
MASTER_ID_FIELD_NAME_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("party", "customer_party_id"): ("customer_name",),
    ("party", "supplier_party_id"): ("supplier_name", "supplier"),
    ("party", "processor_party_id"): ("processor_name",),
    ("party", "vendor_party_id"): ("vendor_name",),
    ("product", "product_id"): ("product_name", "item_name"),
    ("spec", "product_spec_id"): ("spec",),
    ("unit", "quantity_unit_id"): ("unit",),
    ("material", "material_item_id"): ("item_name",),
    ("platinum_event_item", "platinum_event_item_id"): ("item_code",),
}
MODEL_FORMAL_REF_RE = re.compile(r"^(?P<domain>[a-z_]+):(?P<id>\d+)$")
_FORMAL_REF_PATH_RE = re.compile(r"^(?:(?P<collection>\w+)\[(?P<index>\d+)\]\.)?(?P<field>\w+)$")


_CANDIDATE_CAPABILITIES = frozenset({
    "resolve_master_data_candidates", "find_formal_relation_candidates", "find_owner_linkage_candidates",
})


def master_data_candidate_results(trace: Any) -> list[dict[str, Any]]:
    """调用记录里服务端给模型看过的候选（主数据候选、关联候选），原样取出。"""

    found: list[dict[str, Any]] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("capability") in _CANDIDATE_CAPABILITIES and isinstance(value.get("rows"), list):
                keys = ("capability", "query_summary", "source_ref", "rows")
                if value["capability"] == "find_owner_linkage_candidates":
                    keys += ("trace_ref", "record_type")
                found.append({key: value[key] for key in keys if key in value})
                return
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(trace)
    return found


def bind_model_formal_refs(
    payload: dict[str, Any],
    formal_refs: Any,
    *,
    tool_bundle: dict[str, Any] | None,
    owner_schema: dict[str, Any],
    source_refs: Any,
    formal_context: list[dict[str, Any]] | None = None,
) -> tuple[set[str], list[dict[str, Any]]]:
    """核对模型选择的主数据编号或正式关系，再填入同一行的已登记字段。"""

    offered = {
        f"{(result.get('query_summary') or {}).get('domain')}:{row.get('entityId')}"
        for result in (tool_bundle or {}).get("results") or []
        if isinstance(result, dict) and result.get("capability") == "resolve_master_data_candidates"
        for row in result.get("rows") or []
        if isinstance(row, dict)
    } | {
        # 关联候选行里挂着的明细（如外发单的每一件）带 ``<类>_id``，同样可选。
        f"{key[:-3]}:{value}"
        for result in (tool_bundle or {}).get("results") or []
        if isinstance(result, dict) and result.get("capability") == "find_formal_relation_candidates"
        for row in result.get("rows") or [] if isinstance(row, dict)
        for nested in row.values() if isinstance(nested, list)
        for item in nested if isinstance(item, dict)
        for key, value in item.items()
        if key.endswith("_id") and isinstance(value, int) and not isinstance(value, bool)
    }
    relation_rows = [
        (item, None)
        for result in (tool_bundle or {}).get("results") or []
        if isinstance(result, dict) and result.get("capability") == "find_formal_relation_candidates"
        and result.get("source_ref") in source_refs
        for row in result.get("rows") or [] if isinstance(row, dict)
        for nested in row.values() if isinstance(nested, list)
        for item in nested if isinstance(item, dict) and item.get("formal_ref")
    ]
    relation_rows.extend(
        (item, result)
        for result in (tool_bundle or {}).get("results") or []
        if isinstance(result, dict) and result.get("capability") == "find_owner_linkage_candidates"
        and result.get("source_ref") in source_refs
        for row in result.get("rows") or []
        if isinstance(row, dict)
        for nested in (row.get("matches", {}).get("crystal") or {}).values()
        if isinstance(nested, list)
        for item in nested if isinstance(item, dict) and item.get("formal_ref")
    )
    bound: set[str] = set()
    uncertainties: list[dict[str, Any]] = []
    for path, ref in formal_refs or ():
        reference = str(ref or "").strip()
        ref_match = MODEL_FORMAL_REF_RE.fullmatch(reference)
        relation_field, separator, relation_name = reference.partition(":")
        path_match = _FORMAL_REF_PATH_RE.fullmatch(str(path or ""))
        container, properties = payload, owner_schema.get("properties") or {}
        if path_match is not None and path_match["collection"]:
            rows = payload.get(path_match["collection"])
            index = int(path_match["index"])
            container = rows[index] if isinstance(rows, list) and index < len(rows) else None
            properties = ((properties.get(path_match["collection"]) or {}).get("items") or {}).get("properties") or {}
        id_field = next((
            field for (domain, field), names in MASTER_ID_FIELD_NAME_FIELDS.items()
            if ref_match is not None and path_match is not None
            and domain == ref_match["domain"] and path_match["field"] in names and field in properties
        ), None)
        if (separator and relation_name and path_match is not None and isinstance(container, dict)
                and (properties.get(relation_field) or {}).get("x-bizhub-formal-ref") == path_match["field"]):
            source_field = path_match["field"]
            source_value = normalized_source_identifier(container.get(source_field))
            matched = next((
                (row, result) for row, result in relation_rows
                if source_value and row["formal_ref"] == reference
                and normalized_source_identifier(row.get(source_field)) == source_value
            ), None)
            if matched is not None:
                container[relation_field] = relation_name
                _, result = matched
                if result is not None and formal_context is not None and result not in formal_context:
                    formal_context.append(result)
                continue
        elif ref_match is not None and (id_field is None or not isinstance(container, dict)):
            continue  # 这一层没有登记该领域的编号字段（如采购单头的供应商）：没有要落的位置。
        if id_field is not None and f"{ref_match['domain']}:{ref_match['id']}" in offered:
            container[id_field] = int(ref_match["id"])
            bound.add(str(path))
            continue
        uncertainties.append({
            "kind": "relation_ambiguous", "field": str(path), "item_ref": None,
            "source_refs": list(source_refs or ()), "observed_value": {"formal_ref": ref},
            "detail": f"选的正式对象 {ref} 不在这条来源查到的候选里，或这一项没有对应的正式编号，请确认是哪一个。",
        })
    return bound, uncertainties


def has_image_source(source: dict[str, Any]) -> bool:
    return bool(source.get("image_local_path") or source.get("image_paths"))


def semantic_observed_value(fact: dict[str, Any] | None) -> Any:
    if not isinstance(fact, dict):
        return None
    slot = {
        "text": "text_value",
        "number": "number_value",
        "integer": "integer_value",
        "boolean": "boolean_value",
        "text_list": "text_values",
        "number_list": "number_values",
        "integer_list": "integer_values",
    }.get(str(fact.get("value_kind") or ""))
    return fact.get(slot) if slot is not None else None


def semantic_collection_values(
    candidate: dict[str, Any], collection: str, *, record_type: str | None = None,
) -> list[dict[str, Any]]:
    """Use the formal materializer's first assigned value, including nulls."""
    from .business_agent_semantic_contract import _materialize_facts, _object_collections

    spec = get_runtime_record_spec(record_type or str(candidate.get("record_type") or ""))
    if spec is None or collection not in _object_collections(spec):
        return []
    collections = _object_collections(spec)
    seen, items = set(), []
    for position, item in enumerate(candidate.get("items") or []):
        if not isinstance(item, dict):
            continue
        ref = str(item.get("item_ref") or "").strip() or f"item:{position}"
        name = str(item.get("collection") or "").strip()
        if ref in seen or name not in collections:
            continue
        seen.add(ref)
        if name == collection:
            items.append({**item, "item_ref": ref})
    facts, _, _, _ = _materialize_facts(spec=spec, root_facts=[], items=items)
    return facts[collection]


def normalized_party_identity(value: Any) -> str:
    return re.sub(
        r"[\s()（）·,，.。]+",
        "",
        unicodedata.normalize("NFKC", str(value or "")).casefold(),
    )


def normalized_party_source_text(value: Any) -> str:
    return re.sub(
        r"\s+",
        "",
        unicodedata.normalize("NFKC", str(value or "")).casefold(),
    )


def party_texts_same_formal_party(
    primary: Any,
    blind: Any,
    alias_canonical_map: dict[str, int] | None,
) -> bool | None:
    """Fold two party wordings to party ids through the confirmed wording map.

    Returns ``True`` when both wordings name one formal party (equal party
    id) and ``False`` when they name two different parties.  ``None`` means
    at least one wording is unknown to the formal tables, so the caller keeps
    its own comparison instead of guessing.
    """

    if not alias_canonical_map:
        return None
    primary_party = alias_canonical_map.get(normalized_party_source_text(primary))
    blind_party = alias_canonical_map.get(normalized_party_source_text(blind))
    if primary_party is None or blind_party is None:
        return None
    return primary_party == blind_party


def party_alias_canonical_map_from_tool_bundle(
    tool_bundle: dict[str, Any] | None,
) -> dict[str, int] | None:
    """Read the server-loaded alias fold attached to one tool bundle."""

    if not isinstance(tool_bundle, dict):
        return None
    mapping = tool_bundle.get("party_alias_canonical_map")
    return mapping if isinstance(mapping, dict) else None


def normalized_source_identifier(value: Any) -> str:
    return "".join(str(value or "").strip().upper().split()).replace("#", "")


def semantic_fact(
    field: str,
    *,
    value_kind: str,
    value: Any,
    semantic_note: str,
) -> dict[str, Any]:
    payload = {
        "field": field,
        "value_kind": value_kind,
        "text_value": None,
        "number_value": None,
        "integer_value": None,
        "boolean_value": None,
        "text_values": [],
        "number_values": [],
        "integer_values": [],
        "unit": None,
        "semantic_note": semantic_note,
    }
    slot = {
        "text": "text_value",
        "number": "number_value",
        "integer": "integer_value",
        "boolean": "boolean_value",
        "text_list": "text_values",
        "number_list": "number_values",
        "integer_list": "integer_values",
    }.get(value_kind)
    if slot is not None:
        payload[slot] = value
    return payload


def find_semantic_fact(
    facts: list[dict[str, Any]],
    field: str,
) -> dict[str, Any] | None:
    return next(
        (
            fact
            for fact in facts
            if isinstance(fact, dict) and fact.get("field") == field
        ),
        None,
    )


def set_semantic_text_fact(
    facts: list[dict[str, Any]],
    *,
    field: str,
    value: str,
    semantic_note: str,
) -> None:
    fact = find_semantic_fact(facts, field)
    if fact is None:
        facts.append(
            semantic_fact(
                field,
                value_kind="text",
                value=value,
                semantic_note=semantic_note,
            )
        )
        return
    prior_note = str(fact.get("semantic_note") or "").strip()
    fact.update(
        semantic_fact(
            field,
            value_kind="text",
            value=value,
            semantic_note=(
                f"{prior_note}; {semantic_note}"
                if prior_note
                else semantic_note
            ),
        )
    )


def append_semantic_root_note(
    candidate: dict[str, Any],
    note: str,
) -> None:
    for fact in candidate.get("facts") or []:
        if not isinstance(fact, dict) or fact.get("field") != "notes":
            continue
        if str(fact.get("value_kind") or "") not in {
            "text",
            "text_list",
            "null",
        }:
            # Do not use note appends to launder a genuinely incompatible
            # model value into a registered scalar business field.
            return
        current_values = [
            str(fact.get("text_value") or "").strip(),
            *(
                str(item or "").strip()
                for item in fact.get("text_values") or []
            ),
            str(note or "").strip(),
        ]
        fact.update(
            {
                "value_kind": "text",
                "text_value": "；".join(
                    dict.fromkeys(
                        item for item in current_values if item
                    )
                ),
                "number_value": None,
                "integer_value": None,
                "boolean_value": None,
                "text_values": [],
                "number_values": [],
                "integer_values": [],
                "unit": None,
            }
        )
        return
    candidate.setdefault("facts", []).append(
        {
            "field": "notes",
            "value_kind": "text",
            "text_value": note,
            "number_value": None,
            "integer_value": None,
            "boolean_value": None,
            "text_values": [],
            "number_values": [],
            "integer_values": [],
            "unit": None,
            "semantic_note": "preserved non-enum semantic instruction",
        }
    )


_find_semantic_fact = find_semantic_fact
_semantic_fact = semantic_fact


def _set_semantic_number_fact(
    facts: list[dict[str, Any]],
    *,
    field: str,
    value: float,
    semantic_note: str,
) -> None:
    fact = _find_semantic_fact(facts, field)
    if fact is None:
        facts.append(
            _semantic_fact(
                field,
                value_kind="number",
                value=value,
                semantic_note=semantic_note,
            )
        )
        return
    prior_note = str(fact.get("semantic_note") or "").strip()
    fact.update(
        _semantic_fact(
            field,
            value_kind="number",
            value=value,
            semantic_note=(
                f"{prior_note}; {semantic_note}"
                if prior_note
                else semantic_note
            ),
        )
    )


set_semantic_number_fact = _set_semantic_number_fact

BLOCK_COUNT_WITH_UNIT_RE = re.compile(r"(?<!\d)(\d+)\s*块(?![A-Za-z])")

TARGETED_IDENTITY_BLIND_REGION = "server_targeted_identity_blind_read"

VISIBLE_NUMBER_TOKEN_RE = re.compile(
    r"(?<![\d.])([0-9]+(?:[.,][0-9]+)?)(?![\d.])"
)


def semantic_text_value(
    facts: list[dict[str, Any]],
    field: str,
) -> str:
    value = semantic_observed_value(find_semantic_fact(facts, field))
    return str(value or "").strip()


_append_semantic_root_note = append_semantic_root_note


def _filter_candidate_item_refs(
    candidate: dict[str, Any],
    *,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    item_refs = {
        str(item.get("item_ref") or "")
        for item in items
        if str(item.get("item_ref") or "")
    }
    output = deepcopy(candidate)
    output["items"] = items
    for field in ("evidence", "uncertainties"):
        output[field] = [
            deepcopy(item)
            for item in candidate.get(field) or []
            if isinstance(item, dict)
            and (
                not str(item.get("item_ref") or "")
                or str(item.get("item_ref")) in item_refs
            )
        ]
    return output

def _normalize_semantic_metadata_evidence(
    candidate: dict[str, Any],
) -> None:
    """Keep candidate-level classification evidence in a registered fact.

    ``business_purpose`` belongs to the lightweight candidate envelope, not
    to an Owner facts schema.  Terra can still point at source text that
    explains that classification.  When the selected record type has the
    canonical root ``notes`` fact, preserve the visible text there and retarget
    the evidence path.  Record types without that explicit fact continue to
    fail closed instead of gaining an invented writer field.
    """

    spec = get_runtime_record_spec(str(candidate.get("record_type") or ""))
    root_properties = (
        spec.facts_schema.get("properties") or {}
        if spec is not None
        else {}
    )
    if "notes" not in root_properties:
        return
    for evidence in candidate.get("evidence") or []:
        if (
            not isinstance(evidence, dict)
            or evidence.get("field") != "business_purpose"
            or str(evidence.get("item_ref") or "").strip()
        ):
            continue
        visible_text = str(
            evidence.get("visible_text")
            or evidence.get("raw_text")
            or ""
        ).strip()
        if visible_text:
            _append_semantic_root_note(candidate, visible_text)
        evidence["field"] = "notes"

def _expand_composite_semantic_evidence(candidate: dict[str, Any]) -> None:
    expanded: list[dict[str, Any]] = []
    for evidence in candidate.get("evidence") or []:
        if not isinstance(evidence, dict):
            continue
        raw_field = str(evidence.get("field") or "").strip()
        fields = [
            item.strip()
            for item in re.split(r"[,，]", raw_field)
            if item.strip()
        ]
        if len(fields) <= 1 or not all(
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field)
            for field in fields
        ):
            expanded.append(deepcopy(evidence))
            continue
        for field in fields:
            item = deepcopy(evidence)
            item["field"] = field
            expanded.append(item)
    candidate["evidence"] = expanded

# 税率的正式口径：0 到 1 的小数。下面的归一化按它收，读单交命令时也照它核（同一处说法）。
TAX_RATE_FIELD = "tax_rate"
TAX_RATE_FORMAT_ZH = "税率写成 0 到 1 的小数（13% 写 0.13）"


def tax_rate_format_issues(facts: Any, path: str = "") -> list[str]:
    """交上来的 facts 里，没带单位、却不在 0 到 1 之间的税率（到归一化那一步会被拦下转人工）。"""
    found: list[str] = []
    if isinstance(facts, dict):
        for key, value in facts.items():
            where = f"{path}/{key}" if path else str(key)
            if key == TAX_RATE_FIELD and isinstance(value, (int, float)) and not isinstance(value, bool) \
                    and not Decimal("0") < Decimal(str(value)) <= Decimal("1"):
                found.append(f"字段 {where} 是 {value}：{TAX_RATE_FORMAT_ZH}")
            else:
                found.extend(tax_rate_format_issues(value, where))
    elif isinstance(facts, list):
        for index, value in enumerate(facts):
            found.extend(tax_rate_format_issues(value, f"{path}/{index}"))
    return found


def _normalize_semantic_tax_rate_units(candidate: dict[str, Any]) -> None:
    """Canonicalize semantic tax rates to the registry's fractional shape.

    The semantic ``unit`` is discarded by typed materialization, so this must
    happen before that boundary.  A value in ``(0, 1]`` is already canonical
    and is never divided again.  An explicit percent in ``(1, 100]`` is
    divided once.  The semantic contract leaves ``unit`` as source-language
    text, so the canonical symbol and the model's literal ``percent`` alias
    share this one normalizer.  Unsupported units, non-positive values,
    values above 100, and percentages above one without a percent unit fail
    closed.
    """

    fact_groups: list[tuple[str | None, list[dict[str, Any]]]] = [
        (
            None,
            [
                fact
                for fact in candidate.get("facts") or []
                if isinstance(fact, dict)
            ],
        )
    ]
    fact_groups.extend(
        (
            str(item.get("item_ref") or "").strip() or None,
            [
                fact
                for fact in item.get("facts") or []
                if isinstance(fact, dict)
            ],
        )
        for item in candidate.get("items") or []
        if isinstance(item, dict)
    )
    percent_units = {"%", "percent"}
    for item_ref, facts in fact_groups:
        fact = _find_semantic_fact(facts, "tax_rate")
        if fact is None or fact.get("value_kind") not in {"number", "integer"}:
            continue
        raw = (
            fact.get("number_value")
            if fact.get("value_kind") == "number"
            else fact.get("integer_value")
        )
        try:
            value = Decimal(str(raw))
        except (InvalidOperation, TypeError, ValueError):
            continue
        unit = unicodedata.normalize("NFKC", str(fact.get("unit") or ""))
        unit = re.sub(r"\s+", "", unit).casefold()
        unit_is_supported = unit == "" or unit in percent_units
        if unit_is_supported and Decimal("0") < value <= Decimal("1"):
            _set_semantic_number_fact(
                facts,
                field="tax_rate",
                value=float(value),
                semantic_note=(
                    f"canonical fractional tax rate retained: {value}"
                ),
            )
            continue
        if unit in percent_units and Decimal("1") < value <= Decimal("100"):
            _set_semantic_number_fact(
                facts,
                field="tax_rate",
                value=float(value / Decimal("100")),
                semantic_note=(
                    f"canonical fractional tax rate from explicit percent: {value}%"
                ),
            )
            continue

        prior_note = str(fact.get("semantic_note") or "").strip()
        detail = (
            f"税率 {value}{unit} 无法安全归一化到 "
            "0 到 1 的正式小数口径。"
        )
        fact.update(
            _semantic_fact(
                "tax_rate",
                value_kind="null",
                value=None,
                semantic_note=(
                    f"{prior_note}; blocked original tax rate: {value}{unit}"
                    if prior_note
                    else f"blocked original tax rate: {value}{unit}"
                ),
            )
        )
        uncertainty = {
            "field": "tax_rate",
            "item_ref": item_ref,
            "kind": "other",
            "detail": detail,
            "source_refs": list(candidate.get("source_refs") or []),
        }
        if not any(
            isinstance(existing, dict)
            and existing.get("field") == "tax_rate"
            and str(existing.get("item_ref") or "").strip()
            == str(item_ref or "")
            for existing in candidate.get("uncertainties") or []
        ):
            candidate.setdefault("uncertainties", []).append(uncertainty)

def _coalesce_duplicate_root_notes(candidate: dict[str, Any]) -> None:
    """Combine repeated scalar notes without relaxing any other field.

    Models sometimes split two independent page observations into two root
    ``notes`` facts. Notes are append-only narrative context, so joining their
    text is deterministic and lossless. Duplicate identity, quantity, date,
    direction, or money facts remain hard contract failures.
    """

    facts = [
        fact
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict)
    ]
    note_facts = [fact for fact in facts if fact.get("field") == "notes"]
    if len(note_facts) <= 1:
        return
    if any(
        str(fact.get("value_kind") or "") not in {"text", "text_list"}
        for fact in note_facts
    ):
        return
    values = [
        str(value or "").strip()
        for fact in note_facts
        for value in (
            [fact.get("text_value")]
            if fact.get("value_kind") == "text"
            else list(fact.get("text_values") or [])
        )
        if str(value or "").strip()
    ]
    semantic_notes = [
        str(fact.get("semantic_note") or "").strip()
        for fact in note_facts
        if str(fact.get("semantic_note") or "").strip()
    ]
    retained = note_facts[0]
    retained.update(
        {
            "value_kind": "text",
            "text_value": "；".join(dict.fromkeys(values)) or None,
            "number_value": None,
            "integer_value": None,
            "boolean_value": None,
            "text_values": [],
            "number_values": [],
            "integer_values": [],
            "unit": None,
            "semantic_note": "；".join(dict.fromkeys(semantic_notes)) or None,
        }
    )
    candidate["facts"] = [
        fact
        for fact in facts
        if fact.get("field") != "notes" or fact is retained
    ]
