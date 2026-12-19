"""Lightweight semantic candidate contract for the four Business Agents.

The model describes business meaning with generic typed facts.  The service
projects compatible facts into an existing business record, while the full
source remains durable in its SourceCluster.  An unfamiliar field name or a
harmless value-shape drift is therefore not a technical failure: missing
write-critical facts are handled later as a business Review at the Owner
boundary.  The model never chooses an action, Review or writer.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import re
from typing import Any, Iterable
import unicodedata

from jsonschema import Draft202012Validator, ValidationError

from .business_agent_registry import (
    PRIMARY_CANDIDATE_SCHEMA_VERSION,
    RuntimeRecordSpec,
    formal_agent_names,
    get_runtime_record_spec,
    list_runtime_record_specs,
)


SEMANTIC_CANDIDATE_VERSION = PRIMARY_CANDIDATE_SCHEMA_VERSION
SEMANTIC_RUNTIME_VERSION = "business_agent_semantic_runtime.v1"
FACT_VALUE_KINDS = (
    "text",
    "number",
    "integer",
    "boolean",
    "text_list",
    "number_list",
    "integer_list",
    "null",
)
COVERAGE_STATES = ("observed", "not_business", "unavailable")
SOURCE_FORMS = ("physical_photo", "typed_image", "pure_text", "unknown")
CONTEXT_GROUP_ROLES = (
    "primary_fact",
    "supporting_evidence",
    "related_fact",
    "follow_up_confirmation",
    "correction",
    "superseded_source",
)
EVIDENCE_MEDIA = ("text", "image", "email", "attachment")
READABILITY_STATES = ("readable", "partially_readable", "unreadable")
# Structured observations; none of these labels grants write authority or a
# source/visual exemption. Free page_role/region/detail remain display only.
EVIDENCE_VALUE_ROLES = ("actual", "aggregate", "manufacturing_requirement", "historical_comparison", "input_material_context", "unknown", None)
EVIDENCE_SCOPES = ("field", "line", "group", "document", "product_label", "unknown", None)
EVIDENCE_DOCUMENT_ROLES = ("customer_order", "packing_slip", "shipment", "address", "price_supplement", "unknown", None)
EVIDENCE_ROW_COMPLETENESS = ("complete", "clipped_partial", "unknown", None)
UNCERTAINTY_SUBTYPES = ("unit_unspecified", "nonformal_identifier", "unallocated_summary", "other", None)
EFFECT_COVERAGE_AGENT_NAMES = frozenset(
    {"processing-chain-agent", "trade-ledger-agent"}
)
UNCERTAINTY_KINDS = (
    "unreadable",
    "source_conflict",
    "relation_ambiguous",
    "missing_source",
    # Server-only: the platinum direction preset knows the record type and
    # asks for the packing list/item detail instead of the business type.
    "missing_item_detail",
    # Server-only: relation-first v1 raises one pick-one Review when formal
    # identifiers match several formal records.
    "relation_multiple",
    # Server-only: the counterparty router found the record type impossible
    # for the receiver's formal identity and lists the candidate types.
    "party_role_record_type_mismatch",
    "other",
)
FIELD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
COLLECTION_FIELD_PATH_RE = re.compile(
    r"^(?P<collection>[A-Za-z_][A-Za-z0-9_]*)\[\]\."
    r"(?P<field>[A-Za-z_][A-Za-z0-9_]*)$"
)
PAGE_ROLE_PSEUDO_FIELD = "field_evidence.page_role"
SERVER_ONLY_RECORD_TYPES = frozenset(
    {"source_correction_relation", "source_effect_review"}
)
# Contract fields retired from the model contract whose values may still sit in
# historical replay payloads (stored cluster results, answered Review owner
# payloads).  Historical replay read entries strip them before the payload
# re-enters contract validation, so replaying a legacy row keeps its decision.
# Retire this list once no live row still carries any of these keys.
# page_coverage：生长整页三块覆盖声明，生长改简单读法后退役（11-30）。
RETIRED_REPLAY_FACT_FIELDS = frozenset({"estimated_return_after_days", "page_coverage"})


def strip_retired_replay_fact_fields(node: Any) -> Any:
    """Deep-copy one replay payload without the retired contract fields.

    Read-side shim only: new observations never carry these keys because the
    contract no longer declares them, and stripped legacy values were all-null
    rules text, so dropping them cannot change a replayed decision.
    """

    if isinstance(node, dict):
        return {
            key: strip_retired_replay_fact_fields(value)
            for key, value in node.items()
            if key not in RETIRED_REPLAY_FACT_FIELDS
        }
    if isinstance(node, list):
        return [strip_retired_replay_fact_fields(value) for value in node]
    return node


class SemanticCandidateContractError(ValueError):
    """A technical candidate/shape failure; never a business Review."""

    def __init__(
        self,
        message: str,
        *,
        source_refs: Iterable[str] = (),
        retryable: bool = True,
        detail_zh: str = "",
    ) -> None:
        super().__init__(message)
        self.source_refs = tuple(
            dict.fromkeys(str(item) for item in source_refs if str(item))
        )
        self.retryable = retryable
        # 哪里不对的中文明细（原因码在 message 里不变）：读单交单时退回模型改用（#3668）。
        self.detail_zh = detail_zh


@dataclass(frozen=True)
class MaterializedSemanticCandidate:
    candidate_ref: str
    record_type: str
    business_purpose: str
    source_refs: tuple[str, ...]
    facts: dict[str, Any]
    field_evidence: tuple[dict[str, Any], ...]
    context_trace_refs: tuple[str, ...]
    uncertainties: tuple[dict[str, Any], ...]
    # 模型选定的正式对象：(事实路径, “领域:编号”)，编译时核对后落到同一行的编号字段。
    formal_refs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class MaterializedSemanticBatch:
    agent_name: str
    business_date: str
    source_coverage: tuple[dict[str, Any], ...]
    effect_coverage: tuple[dict[str, Any], ...]
    candidates: tuple[MaterializedSemanticCandidate, ...]
    technical_notes: tuple[str, ...]


def _strict_object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


def _array(
    items: dict[str, Any],
    *,
    min_items: int | None = None,
    max_items: int | None = None,
) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "array", "items": items}
    if min_items is not None:
        schema["minItems"] = max(0, int(min_items))
    if max_items is not None:
        schema["maxItems"] = max(0, int(max_items))
    return schema


def _nullable_string() -> dict[str, Any]:
    return {"type": ["string", "null"]}


def _source_ref_schema(
    allowed_source_refs: Iterable[str] | None,
) -> dict[str, Any]:
    values = tuple(
        dict.fromkeys(
            str(item).strip()
            for item in (allowed_source_refs or ())
            if str(item).strip()
        )
    )
    if not values:
        return {"type": "string"}
    return {"type": "string", "enum": list(values)}


def _context_group_schema(
    *,
    allowed_source_refs: Iterable[str] | None,
    allow_superseded_source: bool = True,
) -> dict[str, Any]:
    roles = list(CONTEXT_GROUP_ROLES)
    if not allow_superseded_source:
        roles.remove("superseded_source")
    return _strict_object(
        {
            "context_group_ref": {"type": "string"},
            "logic_summary": {"type": "string"},
            "steps": _array(
                _strict_object(
                    {
                        "source_ref": _source_ref_schema(
                            allowed_source_refs
                        ),
                        "role": {
                            "type": "string",
                            "enum": roles,
                        },
                        "reason": {"type": "string"},
                    }
                ),
                min_items=2,
            ),
        }
    )


def semantic_candidate_schema_for_agent(
    agent_name: str,
    *,
    allowed_source_refs: Iterable[str] | None = None,
) -> dict[str, Any]:
    if agent_name not in formal_agent_names():
        raise KeyError(f"business_agent_not_registered:{agent_name}")
    record_types = sorted(
        spec.record_type
        for spec in list_runtime_record_specs(agent_name=agent_name)
        if spec.record_type not in SERVER_ONLY_RECORD_TYPES
    )
    bounded_source_refs = tuple(
        dict.fromkeys(
            str(item).strip()
            for item in (allowed_source_refs or ())
            if str(item).strip()
        )
    )
    source_ref = _source_ref_schema(bounded_source_refs)
    fact = _strict_object(
        {
            "field": {"type": "string"},
            "value_kind": {
                "type": "string",
                "enum": list(FACT_VALUE_KINDS),
            },
            "text_value": _nullable_string(),
            "number_value": {"type": ["number", "null"]},
            "integer_value": {"type": ["integer", "null"]},
            "boolean_value": {"type": ["boolean", "null"]},
            "text_values": _array({"type": "string"}),
            "number_values": _array({"type": "number"}),
            "integer_values": _array({"type": "integer"}),
            "unit": _nullable_string(),
            "semantic_note": _nullable_string(),
        }
    )
    # 这条名称认的是哪个正式对象：从 resolve_master_data_candidates 的候选里选定后写“领域:编号”；可不写。
    fact["properties"]["formal_ref"] = _nullable_string()
    item = _strict_object(
        {
            "item_ref": {"type": "string"},
            "collection": {"type": "string"},
            "facts": _array(fact),
        }
    )
    evidence = _strict_object(
        {
            "source_ref": source_ref,
            "field": {"type": "string"},
            "item_ref": _nullable_string(),
            "raw_text": _nullable_string(),
            "visible_text": _nullable_string(),
            "value_role": {"type": ["string", "null"], "enum": list(EVIDENCE_VALUE_ROLES)},
            "observed_numbers": _array({"type": "number"}),
            "scope": {"type": ["string", "null"], "enum": list(EVIDENCE_SCOPES)},
            "row_completeness": {"type": ["string", "null"], "enum": list(EVIDENCE_ROW_COMPLETENESS)},
            "hand_marked": {"type": ["boolean", "null"]},
            "document_role": {"type": ["string", "null"], "enum": list(EVIDENCE_DOCUMENT_ROLES)},
            # Open location/display text is preserved without executable meaning.
            "page_role": _nullable_string(),
            "region": _nullable_string(),
            "medium": {
                "type": "string",
                "enum": list(EVIDENCE_MEDIA),
            },
            "readability": {
                "type": "string",
                "enum": list(READABILITY_STATES),
            },
        }
    )
    uncertainty = _strict_object(
        {
            "field": {"type": "string"},
            "item_ref": _nullable_string(),
            "kind": {
                "type": "string",
                "enum": list(UNCERTAINTY_KINDS),
            },
            "detail": {"type": "string"},
            "subtype": {"type": ["string", "null"], "enum": list(UNCERTAINTY_SUBTYPES)},
            "observed_numbers": _array({"type": "number"}),
            "source_refs": _array(source_ref),
        }
    )
    # 服务端投影（如关系优先多命中）会在 uncertainty 上附加结构化
    # observed_value；模型负载从不携带该键，因此它可选。
    uncertainty["properties"]["observed_value"] = {"type": "object"}
    candidate = _strict_object(
        {
            "candidate_ref": {"type": "string"},
            "record_type": {
                "type": "string",
                "enum": record_types,
            },
            "business_purpose": {"type": "string"},
            "source_refs": _array(source_ref),
            "facts": _array(fact),
            "items": _array(item),
            "evidence": _array(evidence),
            "uncertainties": _array(uncertainty),
        }
    )
    coverage = _strict_object(
        {
            "source_ref": source_ref,
            "source_form": {"type": "string", "enum": list(SOURCE_FORMS)},
            "observed_record_types": _array({"type": "string", "enum": record_types}),
            "source_title": _nullable_string(),
            "status": {
                "type": "string",
                "enum": list(COVERAGE_STATES),
            },
            "reason": _nullable_string(),
        }
    )
    context_group = _context_group_schema(
        allowed_source_refs=allowed_source_refs,
    )
    properties: dict[str, Any] = {
            "schema_version": {
                "type": "string",
                "const": SEMANTIC_CANDIDATE_VERSION,
            },
            "agent_name": {"type": "string", "const": agent_name},
            "business_date": {"type": "string"},
            "source_coverage": _array(coverage),
            "candidates": _array(candidate),
            "context_groups": _array(context_group),
            "technical_notes": _array({"type": "string"}),
    }
    if agent_name in EFFECT_COVERAGE_AGENT_NAMES:
        properties["effect_coverage"] = _array(
            _strict_object(
                {
                    "effect_ref": {"type": "string"},
                    "source_ref": source_ref,
                    "description": {"type": "string"},
                    "identifier_refs": _array({"type": "string"}),
                    "visible_text": _nullable_string(),
                    "item_ref": _nullable_string(),
                    "observed_numbers": _array({"type": "number"}),
                    "disposition": {
                        "type": "string",
                        "enum": ["candidate", "non_business", "review"],
                    },
                    "candidate_ref": _nullable_string(),
                    "field": _nullable_string(),
                    "reason": _nullable_string(),
                }
            )
        )
    return _strict_object(properties)


def _legacy_effect_coverage(
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """Read old persisted/test payloads without weakening the new model schema."""

    output: list[dict[str, Any]] = []
    for index, candidate in enumerate(payload.get("candidates") or []):
        if not isinstance(candidate, dict):
            continue
        candidate_ref = str(
            candidate.get("candidate_ref") or f"candidate:{index}"
        )
        for source_ref in candidate.get("source_refs") or []:
            source_ref = str(source_ref or "")
            if not source_ref:
                continue
            output.append(
                {
                    "effect_ref": f"legacy:{candidate_ref}:{source_ref}",
                    "source_ref": source_ref,
                    "description": str(
                        candidate.get("business_purpose")
                        or candidate.get("record_type")
                        or "业务候选"
                    ),
                    "disposition": "candidate",
                    "candidate_ref": candidate_ref,
                    "field": None,
                    "reason": "legacy semantic payload compatibility",
                }
            )
    return output


def _effect_coverage(
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    rows = payload.get("effect_coverage")
    output = (
        [dict(item) for item in rows if isinstance(item, dict)]
        if isinstance(rows, list)
        else _legacy_effect_coverage(payload)
    )
    covered_candidate_refs = {
        str(item.get("candidate_ref") or "").strip()
        for item in output
        if str(item.get("disposition") or "") == "candidate"
        and str(item.get("candidate_ref") or "").strip()
    }
    for index, candidate in enumerate(payload.get("candidates") or []):
        if not isinstance(candidate, dict):
            continue
        candidate_ref = str(
            candidate.get("candidate_ref") or f"candidate:{index}"
        ).strip()
        if not candidate_ref or candidate_ref in covered_candidate_refs:
            continue
        source_refs = [
            str(item).strip()
            for item in candidate.get("source_refs") or []
            if str(item).strip()
        ]
        for source_ref in source_refs:
            output.append(
                {
                    "effect_ref": (
                        "server-candidate-coverage:"
                        f"{candidate_ref}:{source_ref}"
                    ),
                    "source_ref": source_ref,
                    "description": str(
                        candidate.get("business_purpose")
                        or candidate.get("record_type")
                        or "业务候选"
                    ),
                    "disposition": "candidate",
                    "candidate_ref": candidate_ref,
                    "field": None,
                    "reason": (
                        "server restored candidate coverage omitted by model"
                    ),
                }
            )
        covered_candidate_refs.add(candidate_ref)
    return output


def _empty_value(schema: dict[str, Any]) -> Any:
    schema_type = schema.get("type")
    if schema_type == "object":
        return {
            key: _empty_value(value)
            for key, value in (schema.get("properties") or {}).items()
        }
    if schema_type == "array":
        return []
    return None


def _decode_fact_value(item: dict[str, Any]) -> Any:
    kind = str(item.get("value_kind") or "")
    slots = {
        "text": item.get("text_value"),
        "number": item.get("number_value"),
        "integer": item.get("integer_value"),
        "boolean": item.get("boolean_value"),
        "text_list": list(item.get("text_values") or []),
        "number_list": list(item.get("number_values") or []),
        "integer_list": list(item.get("integer_values") or []),
        "null": None,
    }
    if kind not in slots:
        raise SemanticCandidateContractError(
            f"semantic_fact_value_kind_invalid:{kind}"
        )
    value = slots[kind]
    required_slot = {
        "text": "text_value",
        "number": "number_value",
        "integer": "integer_value",
        "boolean": "boolean_value",
    }.get(kind)
    if required_slot is not None and value is None:
        raise SemanticCandidateContractError(
            f"semantic_fact_value_missing:{required_slot}"
        )
    return value


def _coerce_fact_value(
    value: Any,
    field_schema: dict[str, Any],
) -> Any:
    """Apply only lossless, schema-directed shape coercions.

    This is deliberately small.  It accepts ordinary model variations such as
    ``"12"`` for an integer or one scalar for a list, but it never guesses a
    business enum, relation, unit or database target.
    """

    validator = Draft202012Validator(field_schema)
    if not list(validator.iter_errors(value)):
        return deepcopy(value)

    raw_types = field_schema.get("type")
    accepted_types = set(
        raw_types if isinstance(raw_types, list) else [raw_types]
    )
    candidate = value
    if "array" in accepted_types and not isinstance(value, (list, tuple)):
        candidate = [value]
    elif "string" in accepted_types and not isinstance(
        value, (dict, list, tuple, bool)
    ):
        candidate = str(value).strip()
    elif "integer" in accepted_types:
        text = str(value or "").strip().replace(",", "")
        if re.fullmatch(r"[+-]?\d+(?:\.0+)?", text):
            candidate = int(float(text))
    elif "number" in accepted_types:
        text = str(value or "").strip().replace(",", "")
        if re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)", text):
            candidate = float(text)
    elif "boolean" in accepted_types:
        normalized = str(value or "").strip().casefold()
        if normalized in {"true", "yes", "1", "是", "有"}:
            candidate = True
        elif normalized in {"false", "no", "0", "否", "无"}:
            candidate = False

    if "array" in accepted_types and isinstance(candidate, (list, tuple)):
        item_schema = field_schema.get("items")
        if isinstance(item_schema, dict):
            coerced_items = [
                _coerce_fact_value(item, item_schema) for item in candidate
            ]
            if all(
                not list(
                    Draft202012Validator(item_schema).iter_errors(item)
                )
                for item in coerced_items
            ):
                candidate = coerced_items

    if list(validator.iter_errors(candidate)):
        return value
    return deepcopy(candidate)


def _field_allowed_text(field_schema: dict[str, Any]) -> str:
    """Compact contract text for feedback: the legal enum or the legal types."""

    enum = field_schema.get("enum")
    if enum is not None:
        return "enum=" + "|".join(
            "null" if item is None else str(item) for item in enum
        )
    raw_type = field_schema.get("type")
    types = tuple(
        str(item) for item in (raw_type if isinstance(raw_type, list) else [raw_type])
        if item
    )
    if not types:
        return "type=any"
    text = "type=" + "|".join(types)
    if "array" in types:
        # An illegal list is usually one bad element: name the element
        # contract (its enum or type) so the model knows what each item
        # must satisfy without dumping the full schema.
        items = field_schema.get("items")
        if isinstance(items, dict) and items.get("type") != "object":
            item_enum = items.get("enum")
            if item_enum is not None:
                text += "; items=enum:" + "|".join(
                    "null" if value is None else str(value) for value in item_enum
                )
            else:
                raw_item_type = items.get("type")
                item_types = "|".join(
                    str(item)
                    for item in (
                        raw_item_type if isinstance(raw_item_type, list) else [raw_item_type]
                    )
                    if item
                )
                if item_types:
                    text += "; items=" + item_types
    return text


def _bounded_rejected_value(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 160 else text[:157] + "..."


def _validate_field_name(value: Any) -> str:
    field = str(value or "").strip()
    if not FIELD_NAME_RE.fullmatch(field):
        raise SemanticCandidateContractError(
            f"semantic_fact_field_invalid:{field}"
        )
    return field


def _object_collections(spec: RuntimeRecordSpec) -> dict[str, dict[str, Any]]:
    output: dict[str, dict[str, Any]] = {}
    for name, schema in (spec.facts_schema.get("properties") or {}).items():
        if (
            isinstance(schema, dict)
            and schema.get("type") == "array"
            and isinstance(schema.get("items"), dict)
            and schema["items"].get("type") == "object"
        ):
            output[str(name)] = schema
    return output


def _assign_fact(
    target: dict[str, Any],
    *,
    target_schema: dict[str, Any],
    fact: dict[str, Any],
    label: str,
    error_scope: str | None = None,
) -> bool:
    try:
        field = _validate_field_name(fact.get("field"))
    except SemanticCandidateContractError:
        return False
    properties = target_schema.get("properties") or {}
    field_schema = properties.get(field)
    if not isinstance(field_schema, dict):
        raise SemanticCandidateContractError(
            f"semantic_fact_unmapped:{label}.{field}; "
            "map to an existing business field; supplementary information may use "
            "the existing notes field with its original name, value and source evidence; "
            "do not hide unmapped quantities, amounts, quality or inventory effects in notes"
        )
    if field_schema.get("type") == "object":
        return False
    try:
        value = _decode_fact_value(fact)
    except SemanticCandidateContractError:
        # The model declared a fact but provided no value: that genuinely
        # missing observation keeps the existing human Review boundary.
        return False
    value = _coerce_fact_value(value, field_schema)
    errors = list(Draft202012Validator(field_schema).iter_errors(value))
    if errors:
        # A value the model actually provided but that stays illegal after
        # lossless coercion and domain normalization is a contract failure
        # with actionable feedback, not a silent field drop that would later
        # misreport the source as missing the information.
        raise SemanticCandidateContractError(
            f"semantic_fact_value_contract_invalid:"
            f"{error_scope or label}.{field}; "
            f"rejected={_bounded_rejected_value(value)}; "
            f"allowed={_field_allowed_text(field_schema)}; "
            "该取值在无损类型转换和域正规化后仍不合法：请按原文改用列出的合法值"
            "（null 表示可留空）；原文无法支持任何合法值时保留证据并对该字段提出 "
            "uncertainty，不要为通过契约猜测取值"
        )
    target[field] = deepcopy(value)
    return True


def _materialize_facts(
    *,
    spec: RuntimeRecordSpec,
    root_facts: list[dict[str, Any]],
    items: list[dict[str, Any]],
) -> tuple[
    dict[str, Any],
    dict[str, tuple[str, int]],
    tuple[dict[str, Any], ...],
]:
    facts = _empty_value(deepcopy(spec.facts_schema))
    projection_uncertainties: list[dict[str, Any]] = []
    formal_refs: list[tuple[str, str]] = []
    seen_root: set[str] = set()
    for item in root_facts:
        try:
            field = _validate_field_name(item.get("field"))
        except SemanticCandidateContractError:
            continue
        if field in seen_root:
            continue
        assigned = _assign_fact(
            facts,
            target_schema=spec.facts_schema,
            fact=item,
            label=spec.record_type,
        )
        if assigned:
            seen_root.add(field)
            if str(item.get("formal_ref") or "").strip():
                formal_refs.append((field, str(item["formal_ref"]).strip()))
        elif field in (spec.facts_schema.get("properties") or {}):
            projection_uncertainties.append(
                {
                    "field": field,
                    "kind": "other",
                    "detail": (
                        "模型观察值无法无损投影到现有正式字段；"
                        "已保留原始来源并停止该字段自动写入。"
                    ),
                    "source_refs": [],
                }
            )

    collections = _object_collections(spec)
    item_index: dict[str, tuple[str, int]] = {}
    seen_item_fields: dict[str, set[str]] = {}
    for item_position, item in enumerate(items):
        item_ref = str(item.get("item_ref") or "").strip()
        collection = str(item.get("collection") or "").strip()
        if not item_ref:
            item_ref = f"item:{item_position}"
        if item_ref in item_index:
            continue
        collection_schema = collections.get(collection)
        if collection_schema is None:
            # Most formal records own exactly one row collection.  In that
            # unambiguous case, an unfamiliar model collection label is only
            # an envelope variation, not a new business concept.
            if len(collections) != 1:
                projection_uncertainties.append(
                    {
                        "field": collection or "items",
                        "kind": "other",
                        "detail": (
                            "模型行集合无法唯一对应现有正式业务明细；"
                            "已保留原始来源并停止该行自动写入。"
                        ),
                        "source_refs": [],
                    }
                )
                continue
            collection, collection_schema = next(iter(collections.items()))
        row_schema = collection_schema["items"]
        row = _empty_value(deepcopy(row_schema))
        row_index = len(facts[collection])
        seen_item_fields[item_ref] = set()
        for fact in item.get("facts") or []:
            try:
                field = _validate_field_name(fact.get("field"))
            except SemanticCandidateContractError:
                continue
            if field in seen_item_fields[item_ref]:
                continue
            assigned = _assign_fact(
                row,
                target_schema=row_schema,
                fact=fact,
                label=f"{spec.record_type}:{collection}",
                error_scope=f"{spec.record_type}:{collection}[{row_index}]",
            )
            if assigned:
                seen_item_fields[item_ref].add(field)
                if str(fact.get("formal_ref") or "").strip():
                    formal_refs.append((f"{collection}[{row_index}].{field}", str(fact["formal_ref"]).strip()))
            elif field in (row_schema.get("properties") or {}):
                projection_uncertainties.append(
                    {
                        "field": (
                            f"{collection}[{row_index}].{field}"
                            if collection == "entries" and field == "stage"
                            else f"{collection}[].{field}"
                        ),
                        "kind": "other",
                        "detail": (
                            "模型观察值无法无损投影到现有正式明细字段；"
                            "已保留原始来源并停止该字段自动写入。"
                        ),
                        "source_refs": [],
                    }
                )
        index = row_index
        facts[collection].append(row)
        item_index[item_ref] = (collection, index)

    errors = list(Draft202012Validator(spec.facts_schema).iter_errors(facts))
    if errors:
        raise SemanticCandidateContractError(
            "semantic_typed_facts_invalid:"
            f"{spec.record_type}:{errors[0].message}"
        )
    return facts, item_index, tuple(projection_uncertainties), tuple(formal_refs)


def _materialize_evidence(
    *,
    spec: RuntimeRecordSpec,
    evidence_rows: list[dict[str, Any]],
    item_index: dict[str, tuple[str, int]],
    facts: dict[str, Any],
) -> tuple[dict[str, Any], ...]:
    evidence_rows = _normalize_exact_item_identity_evidence(
        spec=spec,
        evidence_rows=evidence_rows,
        item_index=item_index,
        facts=facts,
    )
    root_properties = spec.facts_schema.get("properties") or {}
    collections = _object_collections(spec)
    output: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in evidence_rows:
        source_ref = str(item.get("source_ref") or "").strip()
        try:
            field = _validate_field_name(item.get("field"))
        except SemanticCandidateContractError:
            continue
        item_ref = str(item.get("item_ref") or "").strip()
        if item_ref:
            if item_ref not in item_index:
                if field in root_properties and field not in collections:
                    field_path = field
                    item_position = None
                else:
                    continue
            else:
                collection, index = item_index[item_ref]
                row_schema = collections[collection]["items"]
                if field in (row_schema.get("properties") or {}):
                    field_path = f"{collection}[].{field}"
                    item_position = index
                elif field in root_properties and field not in collections:
                    # A value can be a registered batch/root fact while its
                    # visible proof sits in one concrete table row.
                    field_path = field
                    item_position = None
                else:
                    continue
        else:
            collection_matches = [
                collection
                for collection, collection_schema in collections.items()
                if field
                in (
                    collection_schema["items"].get("properties") or {}
                )
            ]
            if field in root_properties and field not in collections:
                field_path = field
                item_position = None
            elif len(collection_matches) == 1:
                # Some source evidence describes an aggregate/table region
                # rather than one specific row. Preserve that evidence at the
                # collection field path without inventing an item attribution.
                field_path = f"{collection_matches[0]}[].{field}"
                if field_path in spec.identity_fields and not (
                    spec.record_type == "sales_batch"
                    and field_path == "entries[].quantity"
                ):
                    continue
                item_position = None
            else:
                continue
        observation = {
            "source_ref": source_ref,
            "field": field_path,
            "item_index": item_position,
            "item_ref": item.get("item_ref"),
            "raw_value": item.get("raw_text"),
            "visible_text": item.get("visible_text"),
            "page_role": item.get("page_role") or item.get("medium"),
            "region": item.get("region"),
            "readability": item.get("readability"),
            "medium": item.get("medium"),
            "value_role": item.get("value_role"),
            "observed_numbers": list(item.get("observed_numbers") or []),
            "scope": item.get("scope"),
            "row_completeness": item.get("row_completeness"),
            "hand_marked": item.get("hand_marked"),
            "document_role": item.get("document_role"),
        }
        # Only identical materialized observations are redundant. Structured
        # roles, scope and marks must survive independently of array order.
        key = json.dumps(observation, sort_keys=True, ensure_ascii=False)
        if key in seen:
            continue
        seen.add(key)
        output.append(observation)
    return tuple(output)


def _normalized_identity_source_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).upper()
    text = re.sub(r"[－﹣–—−]", "-", text)
    text = re.sub(r"\s*-\s*", "-", text)
    return re.sub(r"\s+", " ", text).strip()


def _source_text_contains_exact_identity(
    source_text: str,
    identity_value: str,
) -> bool:
    if not source_text or not identity_value:
        return False
    return bool(
        re.search(
            rf"(?<![0-9A-Z_-]){re.escape(identity_value)}"
            r"(?![0-9A-Z_-])",
            source_text,
        )
    )


def _normalize_exact_item_identity_evidence(
    *,
    spec: RuntimeRecordSpec,
    evidence_rows: list[dict[str, Any]],
    item_index: dict[str, tuple[str, int]],
    facts: dict[str, Any],
) -> list[dict[str, Any]]:
    """Retarget exact readable item evidence without inventing identity facts.

    Terra may describe a previously unseen document column with an open field
    name even though that row's raw text also visibly contains an item identity
    already present in the typed facts.  Leave that open row untouched and add
    a registered identity projection only when the same ``item_ref`` is
    readable and its text matches exactly one already-materialized textual
    identity for that collection field.  Unknown or anonymous rows, numeric-
    only coincidences, unreadable text, cross-row matches and ambiguous
    multi-identity text remain untouched so the existing targeted blind-read
    gate still owns them.
    """

    identity_fields: dict[str, tuple[str, ...]] = {}
    for identity_path in spec.identity_fields:
        match = COLLECTION_FIELD_PATH_RE.fullmatch(identity_path)
        if match is None:
            continue
        collection = match.group("collection")
        field = match.group("field")
        identity_fields[collection] = tuple(
            dict.fromkeys((*identity_fields.get(collection, ()), field))
        )
    if not identity_fields:
        return list(evidence_rows)

    known_values: dict[tuple[str, str], set[str]] = {}
    for collection, fields in identity_fields.items():
        rows = facts.get(collection)
        if not isinstance(rows, list):
            continue
        for field in fields:
            normalized = {
                _normalized_identity_source_text(row.get(field))
                for row in rows
                if isinstance(row, dict)
                and isinstance(row.get(field), str)
                and str(row.get(field) or "").strip()
            }
            if normalized:
                known_values[(collection, field)] = {
                    value for value in normalized if value
                }

    output = list(evidence_rows)
    existing = {
        (
            str(item.get("source_ref") or "").strip(),
            str(item.get("item_ref") or "").strip(),
            str(item.get("field") or "").strip(),
            str(item.get("region") or ""),
        )
        for item in evidence_rows
        if isinstance(item, dict)
    }
    for evidence in evidence_rows:
        if (
            not isinstance(evidence, dict)
            or evidence.get("readability") != "readable"
        ):
            continue
        item_ref = str(evidence.get("item_ref") or "").strip()
        binding = item_index.get(item_ref)
        if not item_ref or binding is None:
            continue
        collection, index = binding
        rows = facts.get(collection)
        if not isinstance(rows, list) or index >= len(rows):
            continue
        row = rows[index]
        if not isinstance(row, dict):
            continue
        texts = tuple(
            _normalized_identity_source_text(evidence.get(key))
            for key in ("raw_text", "visible_text")
            if str(evidence.get(key) or "").strip()
        )
        if not texts:
            continue
        for field in identity_fields.get(collection, ()):
            value = row.get(field)
            if not isinstance(value, str) or not value.strip():
                continue
            normalized_value = _normalized_identity_source_text(value)
            if not any(character.isalpha() for character in normalized_value):
                continue
            matches = {
                known
                for known in known_values.get((collection, field), set())
                if any(
                    _source_text_contains_exact_identity(text, known)
                    for text in texts
                )
            }
            if matches != {normalized_value}:
                continue
            key = (
                str(evidence.get("source_ref") or "").strip(),
                item_ref,
                field,
                str(evidence.get("region") or ""),
            )
            if key in existing:
                continue
            projected = deepcopy(evidence)
            projected["field"] = field
            output.append(projected)
            existing.add(key)
    return output


def _normalize_page_role_metadata(
    raw: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Upgrade the retired page-role pseudo fact without inventing facts.

    An early semantic prompt told the model to write
    ``field_evidence.page_role`` even though the lightweight candidate shape
    had no such fact path.  Real replay showed the model reasonably emitted a
    source-ordered text list plus pseudo evidence rows.  Page role is advisory
    source metadata, so migrate only this one reserved path into the now
    explicit ``evidence.page_role`` field.  Other unfamiliar facts are left in
    the persisted semantic result and simply do not enter the Owner payload.
    """

    source_refs = [
        str(item).strip()
        for item in raw.get("source_refs") or []
        if str(item).strip()
    ]
    facts: list[dict[str, Any]] = []
    roles: list[str] = []
    for fact in raw.get("facts") or []:
        if not isinstance(fact, dict):
            continue
        if str(fact.get("field") or "").strip() != PAGE_ROLE_PSEUDO_FIELD:
            facts.append(fact)
            continue
        try:
            value = _decode_fact_value(fact)
        except SemanticCandidateContractError:
            continue
        if isinstance(value, str) and value.strip():
            roles = [value.strip()]
        elif isinstance(value, list):
            roles = [str(item).strip() for item in value if str(item).strip()]

    role_by_source: dict[str, str] = {}
    if len(roles) == len(source_refs):
        role_by_source = dict(zip(source_refs, roles, strict=True))
    elif len(roles) == 1:
        role_by_source = {source_ref: roles[0] for source_ref in source_refs}

    evidence_rows: list[dict[str, Any]] = []
    for raw_evidence in raw.get("evidence") or []:
        if not isinstance(raw_evidence, dict):
            continue
        if (
            str(raw_evidence.get("field") or "").strip()
            == PAGE_ROLE_PSEUDO_FIELD
        ):
            continue
        evidence = deepcopy(raw_evidence)
        if not str(evidence.get("page_role") or "").strip():
            evidence["page_role"] = role_by_source.get(
                str(evidence.get("source_ref") or "").strip()
            )
        evidence_rows.append(evidence)
    return facts, evidence_rows


def _materialize_uncertainties(
    *,
    spec: RuntimeRecordSpec,
    uncertainty_rows: list[dict[str, Any]],
    item_index: dict[str, tuple[str, int]],
) -> tuple[dict[str, Any], ...]:
    root_properties = spec.facts_schema.get("properties") or {}
    collections = _object_collections(spec)
    output: list[dict[str, Any]] = []
    for raw in uncertainty_rows:
        item = deepcopy(raw)
        item_ref = str(item.get("item_ref") or "").strip()
        raw_field = str(item.get("field") or "").strip()
        collection_path = COLLECTION_FIELD_PATH_RE.fullmatch(raw_field)
        if collection_path is not None and not item_ref:
            collection = collection_path.group("collection")
            field = collection_path.group("field")
            collection_schema = collections.get(collection)
            if (
                collection_schema is None
                or field
                not in (
                    collection_schema["items"].get("properties") or {}
                )
            ):
                item["field"] = raw_field
                item.pop("item_ref", None)
                output.append(item)
                continue
            # The prompt glossary exposes registered paths as
            # ``items[].field``.  Real models can reasonably echo that exact
            # aggregate path when the uncertainty applies to a whole table
            # column rather than one invented row.  Accept only a registered
            # collection/field pair and keep the canonical path unchanged.
            item["field"] = raw_field
            item.pop("item_ref", None)
            output.append(item)
            continue
        try:
            field = _validate_field_name(raw_field)
        except SemanticCandidateContractError:
            item["field"] = raw_field or "unmapped_source_fact"
            item.pop("item_ref", None)
            output.append(item)
            continue
        if item_ref:
            if item_ref not in item_index:
                matching_items = [
                    (collection, index)
                    for collection, index in item_index.values()
                    if field
                    in (
                        collections[collection]["items"].get("properties")
                        or {}
                    )
                ]
                if len(matching_items) != 1:
                    item["field"] = raw_field
                    item.pop("item_ref", None)
                    output.append(item)
                    continue
                collection, index = matching_items[0]
                item["field"] = f"{collection}[{index}].{field}"
                item.pop("item_ref", None)
                output.append(item)
                continue
            collection, index = item_index[item_ref]
            item["field"] = f"{collection}[{index}].{field}"
        else:
            collection_matches = [
                collection
                for collection, collection_schema in collections.items()
                if field
                in (
                    collection_schema["items"].get("properties") or {}
                )
            ]
            if field in collections:
                # A model may explicitly state that an entire registered row
                # collection is missing or unreadable. Preserve that bounded
                # uncertainty as the collection path instead of requiring an
                # invented item_ref merely to pass the contract.
                item["field"] = field
            elif field in root_properties:
                item["field"] = field
            elif len(collection_matches) == 1:
                item["field"] = f"{collection_matches[0]}[].{field}"
            else:
                item["field"] = raw_field
        item.pop("item_ref", None)
        output.append(item)
    return tuple(output)


def validate_semantic_candidate_payload(
    payload: dict[str, Any],
    *,
    agent_name: str,
    allowed_source_refs: Iterable[str],
) -> None:
    allowed = tuple(
        dict.fromkeys(
            str(item).strip()
            for item in allowed_source_refs
            if str(item).strip()
        )
    )
    # Older persisted semantic payloads may still carry the retired model-tool
    # reference field.  It is deliberately absent from the current model
    # schema and has no effect when materializing a new command.
    normalized_payload = deepcopy(payload)
    # Persisted v1 payloads predate explicit cross-candidate context groups.
    # They remain readable, while new model calls must satisfy the current
    # strict response schema and emit the field (an empty array is valid).
    normalized_payload.setdefault("context_groups", [])
    # Legacy persisted reads have no morphology declaration. Unknown never
    # grants a text-evidence exemption to a photograph.
    for item in normalized_payload.get("source_coverage") or []:
        if isinstance(item, dict):
            item.setdefault("source_form", "unknown")
            item.setdefault("observed_record_types", [])
            item.setdefault("source_title", None)
    if agent_name in EFFECT_COVERAGE_AGENT_NAMES:
        normalized_payload["effect_coverage"] = (
            _effect_coverage(normalized_payload)
        )
    for candidate in normalized_payload.get("candidates") or []:
        if isinstance(candidate, dict):
            candidate.pop("context_trace_refs", None)
            # Backward-compatible validation for persisted semantic payloads
            # created before evidence.page_role became explicit.
            for evidence in candidate.get("evidence") or []:
                if isinstance(evidence, dict):
                    for name in ("page_role", "value_role", "scope", "row_completeness", "hand_marked", "document_role"):
                        evidence.setdefault(name, None)
                    evidence.setdefault("observed_numbers", [])
            for uncertainty in candidate.get("uncertainties") or []:
                if isinstance(uncertainty, dict):
                    uncertainty.setdefault("subtype", None)
                    uncertainty.setdefault("observed_numbers", [])
    for effect in normalized_payload.get("effect_coverage") or []:
        if isinstance(effect, dict):
            effect.setdefault("identifier_refs", [])
            effect.setdefault("visible_text", None)
            effect.setdefault("item_ref", None)
            effect.setdefault("observed_numbers", [])
    try:
        Draft202012Validator(
            semantic_candidate_schema_for_agent(
                agent_name,
                allowed_source_refs=allowed,
            )
        ).validate(normalized_payload)
    except ValidationError as exc:
        raise SemanticCandidateContractError(
            f"semantic_candidate_schema_invalid:{exc.message}"
        ) from exc

    expected = set(allowed)
    coverage: dict[str, str] = {}
    for item in payload.get("source_coverage") or []:
        source_ref = str(item.get("source_ref") or "")
        if source_ref in coverage:
            raise SemanticCandidateContractError(
                f"semantic_source_coverage_duplicate:{source_ref}",
                source_refs=(source_ref,),
            )
        coverage[source_ref] = str(item.get("status") or "")
    missing = sorted(expected - set(coverage))
    extra = sorted(set(coverage) - expected)
    if missing or extra:
        raise SemanticCandidateContractError(
            "semantic_source_coverage_mismatch:"
            f"missing={','.join(missing)};extra={','.join(extra)}",
            source_refs=(*missing, *extra),
        )

    seen_context_refs: set[str] = set()
    context_source_owner: dict[str, str] = {}
    for group in normalized_payload.get("context_groups") or []:
        group_ref = str(group.get("context_group_ref") or "").strip()
        steps = [
            step
            for step in group.get("steps") or []
            if isinstance(step, dict)
        ]
        step_refs = [str(step.get("source_ref") or "").strip() for step in steps]
        if not group_ref or group_ref in seen_context_refs:
            raise SemanticCandidateContractError(
                f"semantic_context_group_ref_invalid:{group_ref}"
            )
        seen_context_refs.add(group_ref)
        if len(step_refs) < 2 or len(set(step_refs)) != len(step_refs):
            raise SemanticCandidateContractError(
                f"semantic_context_group_steps_invalid:{group_ref}",
                source_refs=step_refs,
            )
        invalid_refs = [source_ref for source_ref in step_refs if source_ref not in expected]
        if invalid_refs:
            raise SemanticCandidateContractError(
                f"semantic_context_group_source_out_of_scope:{group_ref}",
                source_refs=invalid_refs,
            )
        for source_ref in step_refs:
            previous_group = context_source_owner.get(source_ref)
            if previous_group and previous_group != group_ref:
                raise SemanticCandidateContractError(
                    f"semantic_context_group_source_conflict:{source_ref}",
                    source_refs=(source_ref,),
                )
            context_source_owner[source_ref] = group_ref
        superseded_refs = [
            str(step.get("source_ref") or "").strip()
            for step in steps
            if str(step.get("role") or "") == "superseded_source"
        ]
        candidate_source_refs = {
            str(source_ref)
            for candidate in normalized_payload.get("candidates") or []
            if isinstance(candidate, dict)
            for source_ref in candidate.get("source_refs") or []
        }
        invalid_superseded_refs = [
            source_ref
            for source_ref in superseded_refs
            if coverage.get(source_ref) != "not_business"
            or source_ref in candidate_source_refs
        ]
        if invalid_superseded_refs:
            raise SemanticCandidateContractError(
                f"semantic_context_group_superseded_source_invalid:{group_ref}",
                source_refs=invalid_superseded_refs,
            )

    if agent_name in EFFECT_COVERAGE_AGENT_NAMES:
        candidates = {
            str(item.get("candidate_ref") or ""): item
            for item in normalized_payload.get("candidates") or []
            if isinstance(item, dict)
        }
        seen_effect_refs: set[str] = set()
        covered_candidates: set[str] = set()
        for effect in normalized_payload.get("effect_coverage") or []:
            effect_ref = str(effect.get("effect_ref") or "").strip()
            source_ref = str(effect.get("source_ref") or "").strip()
            disposition = str(effect.get("disposition") or "")
            candidate_ref = str(effect.get("candidate_ref") or "").strip()
            if not effect_ref or effect_ref in seen_effect_refs:
                raise SemanticCandidateContractError(
                    f"semantic_effect_ref_invalid:{effect_ref}",
                    source_refs=(source_ref,),
                )
            seen_effect_refs.add(effect_ref)
            if disposition == "candidate":
                candidate = candidates.get(candidate_ref)
                if candidate is None or source_ref not in {
                    str(item) for item in candidate.get("source_refs") or []
                }:
                    raise SemanticCandidateContractError(
                        f"semantic_effect_candidate_invalid:{effect_ref}",
                        source_refs=(source_ref,),
                    )
                covered_candidates.add(candidate_ref)
            elif disposition in {"review", "non_business"}:
                if not str(effect.get("reason") or "").strip():
                    raise SemanticCandidateContractError(
                        f"semantic_effect_reason_missing:{effect_ref}",
                        source_refs=(source_ref,),
                    )
                if disposition == "review" and not str(
                    effect.get("field") or ""
                ).strip():
                    raise SemanticCandidateContractError(
                        f"semantic_effect_review_field_missing:{effect_ref}",
                        source_refs=(source_ref,),
                    )
        missing_candidate_effects = sorted(
            set(candidates) - covered_candidates
        )
        if missing_candidate_effects:
            raise SemanticCandidateContractError(
                "semantic_candidate_effect_coverage_missing:"
                + ",".join(missing_candidate_effects)
            )


def materialize_semantic_batch(
    payload: dict[str, Any],
    *,
    agent_name: str,
    allowed_source_refs: Iterable[str],
) -> MaterializedSemanticBatch:
    validate_semantic_candidate_payload(
        payload,
        agent_name=agent_name,
        allowed_source_refs=allowed_source_refs,
    )
    expected_sources = set(str(item) for item in allowed_source_refs)
    candidate_refs: set[str] = set()
    candidates: list[MaterializedSemanticCandidate] = []
    for raw in payload.get("candidates") or []:
        candidate_ref = str(raw.get("candidate_ref") or "").strip()
        if not candidate_ref or candidate_ref in candidate_refs:
            raise SemanticCandidateContractError(
                f"semantic_candidate_ref_invalid:{candidate_ref}"
            )
        candidate_refs.add(candidate_ref)
        record_type = str(raw.get("record_type") or "").strip()
        spec = get_runtime_record_spec(
            record_type,
            agent_name=agent_name,
        )
        if spec is None:
            raise SemanticCandidateContractError(
                f"semantic_record_type_not_registered:{agent_name}:{record_type}"
            )
        source_refs = tuple(
            dict.fromkeys(
                str(item).strip()
                for item in raw.get("source_refs") or []
                if str(item).strip()
            )
        )
        if not source_refs:
            raise SemanticCandidateContractError(
                f"semantic_candidate_sources_empty:{candidate_ref}"
            )
        out_of_scope = sorted(set(source_refs) - expected_sources)
        if out_of_scope:
            raise SemanticCandidateContractError(
                f"semantic_candidate_sources_out_of_scope:{candidate_ref}",
                source_refs=out_of_scope,
            )
        root_facts, evidence_rows = _normalize_page_role_metadata(raw)
        observation_items = list(raw.get("items") or [])
        if (
            agent_name == "trade-ledger-agent"
            and record_type == "ignore"
            and not _object_collections(spec)
            and any(
                item.get("field") == "business_direction"
                and item.get("kind") == "relation_ambiguous"
                for item in raw.get("uncertainties") or []
                if isinstance(item, dict)
            )
        ):
            # The complete raw observations remain in the persisted cluster.
            # Until the type is resolved, ignore owns no business rows to
            # populate. Keep the direction Review instead of inventing a
            # missing row field that no Owner can answer.
            observation_items = []
        facts, item_index, projection_uncertainties, formal_refs = _materialize_facts(
            spec=spec,
            root_facts=root_facts,
            items=observation_items,
        )
        evidence = _materialize_evidence(
            spec=spec,
            evidence_rows=evidence_rows,
            item_index=item_index,
            facts=facts,
        )
        candidates.append(
            MaterializedSemanticCandidate(
                candidate_ref=candidate_ref,
                record_type=record_type,
                business_purpose=str(raw.get("business_purpose") or "").strip(),
                source_refs=source_refs,
                facts=facts,
                field_evidence=evidence,
                context_trace_refs=(),
                uncertainties=(
                    *_materialize_uncertainties(
                        spec=spec,
                        uncertainty_rows=[
                            item
                            for item in raw.get("uncertainties") or []
                            if isinstance(item, dict)
                        ],
                        item_index=item_index,
                    ),
                    *(
                        {
                            **item,
                            "source_refs": list(source_refs),
                        }
                        for item in projection_uncertainties
                    ),
                ),
                formal_refs=formal_refs,
            )
        )
    return MaterializedSemanticBatch(
        agent_name=agent_name,
        business_date=str(payload.get("business_date") or ""),
        source_coverage=tuple(
            deepcopy(item)
            for item in payload.get("source_coverage") or []
            if isinstance(item, dict)
        ),
        effect_coverage=tuple(
            deepcopy(item)
            for item in (
                _effect_coverage(payload)
                if agent_name in EFFECT_COVERAGE_AGENT_NAMES
                else []
            )
        ),
        candidates=tuple(candidates),
        technical_notes=tuple(
            str(item) for item in payload.get("technical_notes") or []
        ),
    )
