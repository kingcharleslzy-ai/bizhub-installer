"""Canonical typed registry for the semantic-first Business Agent runtime.

The registry owns the observation schemas, context-tool surface, compiler
identity, owner identity, terminal effect, and the only business risks that may
be projected as a human Review.  Models observe facts; they never select an
action, writer, gate, or Review result.

Importing this module only builds definitions.  Every customer-derived value
(record specs, agent names, fingerprints) is assembled by the Host from the
Registry it selected and read through the installed Agent Host assembly; see
``agent_host.py``.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Iterable, Literal

from jsonschema import Draft202012Validator

from .record_contract import (
    AgentName, RuntimeRecordSpec, _array, _nullable, _strict_object,
    CONTEXT_CAPABILITIES, SOURCE_RISKS, RELATION_RISKS, OWNER_RISKS, WRITE_RISKS,
    _extend_schema_object,
)
from .contributions import AgentContracts, rule_entry_payload

from backend.kernel.runtime.public import (
    BusinessWriteOwnership,
    list_business_write_owners as catalog_business_write_owners,
)
from .agent_host import get_business_write_owner


RUNTIME_VERSION = "business_agent_semantic_runtime.v1"
PRIMARY_CANDIDATE_SCHEMA_VERSION = "business_agent_semantic_candidate.v1"
CONTEXT_TOOLS_VERSION = "business_agent_context_tools.v3"
CONTEXT_TOOL_REQUEST_VERSION = "business_agent_context_request.v2"
VISUAL_VERIFICATION_VERSION = "business_agent_semantic_visual.v1"
COMPILED_CANDIDATE_VERSION = "business_agent_semantic_compiled.v1"
OWNER_COMMAND_VERSION = "business_agent_owner_command.v1"
OWNER_PREVIEW_VERSION = "owner_preview.v1"
DECISION_VERSION = "business_agent_decision.v2"
REVIEW_VERSION = "business_agent_review.v2"
INFERENCE_COMPONENT_VERSION = "business_agent_inference_component.v1"
VISUAL_COMPONENT_VERSION = "business_agent_visual_component.v2"
DETERMINISTIC_COMPONENT_VERSION = "business_agent_deterministic_component.v2"
SOURCE_WINDOW_CONTRACT_VERSION = "business_agent_source_windows.v2"
MATERIALIZED_FIELD_SEGMENT_RE = re.compile(
    r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\[(?P<index>\d+)\])?$"
)
MATERIALIZED_FIELD_INDEX_RE = re.compile(r"\[\d+\]")
REVIEW_FIELD_SEGMENT_RE = re.compile(
    r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?:\[(?P<index>\d*)\])?$"
)


def normalize_materialized_field_path(path: Any) -> str:
    return MATERIALIZED_FIELD_INDEX_RE.sub(
        "[]",
        str(path or "").strip(),
    )


def read_materialized_field_value(
    payload: dict[str, Any],
    path: str,
) -> tuple[bool, Any]:
    current: Any = payload
    text = str(path or "").strip()
    if not text or "[]" in text:
        return False, None
    for raw_part in text.split("."):
        match = MATERIALIZED_FIELD_SEGMENT_RE.fullmatch(raw_part)
        if match is None or not isinstance(current, dict):
            return False, None
        name = str(match.group("name"))
        if name not in current:
            return False, None
        current = current[name]
        raw_index = match.group("index")
        if raw_index is None:
            continue
        if not isinstance(current, list):
            return False, None
        index = int(raw_index)
        if index >= len(current):
            return False, None
        current = current[index]
    return True, current


def is_owner_answerable_review_field(
    *,
    record_type: str,
    owner_payload: dict[str, Any],
    field_path: Any,
    agent_name: str | None = None,
) -> bool:
    """Return whether one Review field has a formal resolution path.

    A root fact may be absent from an older editable payload because the
    answered-Review gateway can seed that exact registered root.  Nested paths
    must already materialize in the payload; arbitrary relation labels and
    schema-external model fields are never answerable business questions.  The
    only non-leaf exceptions are the ``(agent, record_type, field)`` triples a
    business module registers as owner-answerable review-field overrides.
    Callers that omit ``agent_name`` (including the answer-to-leaf adapter)
    cannot use them.
    """

    spec = get_runtime_record_spec(record_type, agent_name=agent_name)
    if spec is None or not isinstance(owner_payload, dict):
        return False
    text = str(field_path or "").strip()
    if not text:
        return False
    from .compiler_policy import compiler_policy

    overrides = compiler_policy().services.owner_answerable_review_field_overrides
    if agent_name is not None and (agent_name, record_type, text) in overrides:
        return True
    if text in spec.answerable_relation_fields:
        owner_schema = owner_payload_schema_for_record(record_type)
        return text in (owner_schema.get("properties") or {})
    parts: list[tuple[str, str | None]] = []
    for raw_part in text.split("."):
        match = REVIEW_FIELD_SEGMENT_RE.fullmatch(raw_part)
        if match is None:
            return False
        parts.append((str(match.group("name")), match.group("index")))

    schema_node: Any = spec.facts_schema
    for name, raw_index in parts:
        if not isinstance(schema_node, dict) or schema_node.get("type") != "object":
            return False
        child = (schema_node.get("properties") or {}).get(name)
        if not isinstance(child, dict):
            return False
        if raw_index is not None:
            if child.get("type") != "array" or not isinstance(child.get("items"), dict):
                return False
            schema_node = child["items"]
        else:
            schema_node = child

    if len(parts) == 1 and parts[0][1] is None:
        return True

    def payload_path_exists(current: Any, position: int) -> bool:
        if not isinstance(current, dict):
            return False
        name, raw_index = parts[position]
        if name not in current:
            return False
        value = current[name]
        final = position == len(parts) - 1
        if raw_index is None:
            return True if final else payload_path_exists(value, position + 1)
        if not isinstance(value, list) or not value:
            return False
        if raw_index:
            index = int(raw_index)
            if index >= len(value):
                return False
            selected = [value[index]]
        else:
            selected = value
        if final:
            return True
        return any(payload_path_exists(item, position + 1) for item in selected)

    return payload_path_exists(owner_payload, 0)


# 只有三种情况问人（用户 09-27 口径）：①关键值读不清、缺失或几次读数矛盾；
# ②与已有正式记录矛盾、对不上或重复；③出现系统里没有（或认不出是哪一个）的
# 主体、物品或业务类型。每个风险码只归一类；三类之外的疑问由确定性规则处理，
# 不生成 Review。
REVIEW_ASK_CLASSES: dict[str, str] = {
    "unclear_value": "读不清",
    "record_conflict": "和已有记录对不上",
    "new_entity": "系统里没有",
}


REVIEW_RISK_DEFINITIONS: dict[str, dict[str, str]] = {
    "visual_value_unreadable": {
        "ask_class": "unclear_value",
        "category": "source",
        "title_zh": "这张图有内容看不清",
        "human_action_zh": "请对照原图确认；对就直接保存，不对就改。",
    },
    "visual_value_conflict": {
        "ask_class": "unclear_value",
        "category": "source",
        "title_zh": "这张图有内容两次读得不一样",
        "human_action_zh": "请对照原图，选对的那个。",
    },
    "source_text_conflict": {
        "ask_class": "unclear_value",
        "category": "source",
        "title_zh": "这条记录前后说法不一致",
        "human_action_zh": "请对照原消息和原图，确认以哪个说法为准。",
    },
    "source_required_field_missing": {
        "ask_class": "unclear_value",
        "category": "source",
        "title_zh": "这条记录原消息里没写全",
        "human_action_zh": "请补上这条记录缺的内容。",
    },
    "master_data_ambiguous": {
        "ask_class": "new_entity",
        "category": "relation",
        "title_zh": "这条记录的信息在系统里找不到唯一对应",
        "human_action_zh": "请从系统已有记录里选一个；确实是新的就确认新建。",
    },
    "formal_relation_ambiguous": {
        "ask_class": "record_conflict",
        "category": "relation",
        "title_zh": "这条记录能对上好几条已有记录，定不了是哪一条",
        "human_action_zh": "请确认这条记录对应哪一条已有记录。",
    },
    "formal_relation_multiple_matches": {
        "ask_class": "record_conflict",
        "category": "relation",
        "title_zh": "这条记录能对上好几条已有记录，定不了是哪一条",
        "human_action_zh": "请确认这条记录对应哪一条已有记录。",
    },
    "party_role_record_type_mismatch": {
        "ask_class": "new_entity",
        "category": "relation",
        "title_zh": "这方的身份和这类记录对不上",
        "human_action_zh": "请确认按这方身份应记成哪类单据，或补上它的正式信息。",
    },
    "missing_item_detail": {
        "ask_class": "unclear_value",
        "category": "source",
        "title_zh": "这条记录缺装箱单或逐件明细",
        "human_action_zh": "请补装箱单或逐件明细，或说明对应哪次已有出入库。",
    },
    "owner_lifecycle_conflict": {
        "ask_class": "record_conflict",
        "category": "owner",
        "title_zh": "这条记录和系统里已有的记录对不上",
        "human_action_zh": "请核对这条记录和已有记录，确认哪边是对的。",
    },
    "duplicate_identity_conflict": {
        "ask_class": "record_conflict",
        "category": "owner",
        "title_zh": "这条记录和已有记录重复但内容不一样",
        "human_action_zh": "请确认这次和已有记录是不是同一件事；不是的话写明区别。",
    },
    "business_direction_conflict": {
        "ask_class": "record_conflict",
        "category": "owner",
        "title_zh": "这条记录分不清是进还是出（收还是付）",
        "human_action_zh": "请确认这条是进还是出（收还是付）。",
    },
    "numeric_closure_failed": {
        "ask_class": "record_conflict",
        "category": "owner",
        "title_zh": "这条记录的数加起来对不上",
        "human_action_zh": "请核对数字，把对不上的地方改对。",
    },
    "formal_state_conflict": {
        "ask_class": "record_conflict",
        "category": "owner",
        "title_zh": "这条记录在检查之后系统里的数据又变了，需要重新确认",
        "human_action_zh": "请按系统里最新的数据重新确认一次。",
    },
}


def review_ask_class(code: str) -> str | None:
    """The one ask class a Review risk code belongs to."""

    definition = REVIEW_RISK_DEFINITIONS.get(str(code or ""))
    return definition["ask_class"] if definition else None


REVIEW_CREATION_INVARIANT = {
    "version": "business_agent_review_creation_invariant.v1",
    "allowed_origins": (
        "typed_business_field_uncertainty",
        "formal_relation_ambiguity",
        "owner_state_conflict",
    ),
    "forbidden_origins": (
        "source_coverage_declaration",
        "effect_coverage_declaration",
        "page_coverage_declaration",
        "segment_metadata",
    ),
    "policy_zh": (
        "辅助覆盖或结构声明本身不得生成业务 Review；只有待写库的具体业务字段、"
        "正式关系或 Owner 状态存在真实不确定时才能生成 Review。"
    ),
}


NUMBER = _nullable("number")
INTEGER = _nullable("integer")
BOOLEAN = _nullable("boolean")


def agent_contracts() -> AgentContracts:
    """The installed Host's assembled Agent contracts."""

    from .agent_host import installed_agent_host

    return installed_agent_host().contracts


def formal_agent_names() -> tuple[str, ...]:
    from .agent_host import installed_agent_host

    return installed_agent_host().formal_agent_names


def formal_relation_types_by_agent() -> dict[str, tuple[str, ...]]:
    from .agent_host import installed_agent_host

    return dict(installed_agent_host().formal_relation_types_by_agent)


def agent_master_data_domains() -> dict[str, tuple[str, ...]]:
    from .agent_host import installed_agent_host

    return dict(installed_agent_host().master_data_domains_by_agent)


def review_risk_human_action_zh(code: str, *, agent_name: str | None = None) -> str:
    """Return the minimum human action wording for one Review risk.

    The registry keeps a neutral default per risk code.  A business module may
    register a wording for its own agent through ``review_risk_human_actions``;
    that wording replaces the default only for that ``(code, agent)`` pair.
    """

    if agent_name:
        override = agent_contracts().review_risk_human_actions.get(
            (str(code), str(agent_name))
        )
        if override:
            return override
    return REVIEW_RISK_DEFINITIONS[code]["human_action_zh"]


def get_runtime_record_spec(
    record_type: str,
    *,
    agent_name: str | None = None,
) -> RuntimeRecordSpec | None:
    from .agent_host import installed_agent_host

    spec = installed_agent_host().record_spec_index.get(str(record_type or "").strip())
    if spec is None:
        return None
    if agent_name is not None and agent_name not in spec.agents:
        return None
    return spec


def list_runtime_record_specs(
    *,
    agent_name: str | None = None,
) -> list[RuntimeRecordSpec]:
    from .agent_host import installed_agent_host

    return [
        spec
        for spec in installed_agent_host().record_specs
        if agent_name is None or agent_name in spec.agents
    ]


def review_partition_scope(
    record_type: str,
    command: dict[str, Any],
    *,
    agent_name: str | None = None,
) -> Any:
    """The command's declared review-partition scope value, or None.

    Reads the storage key the record spec declared, so already-persisted
    partitioned commands keep matching without platform-side field names.
    """
    spec = get_runtime_record_spec(record_type, agent_name=agent_name)
    if spec is None or spec.review_partition is None:
        return None
    return (command.get("evidence") or {}).get(spec.review_partition.scope_evidence_key)


SERVER_TEXT = _nullable("string")
SERVER_NUMBER = _nullable("number")
SERVER_INTEGER = _nullable("integer")
SERVER_BOOLEAN = _nullable("boolean")
SERVER_STRING_LIST = _array({"type": "string"})
SERVER_INTEGER_LIST = _array({"type": "integer"})
SERVER_OPAQUE_OBJECT = {
    "type": "object",
    "additionalProperties": True,
}
SERVER_OBJECT_LIST = _array(SERVER_OPAQUE_OBJECT)


def owner_payload_schema_for_record(
    record_type: str,
) -> dict[str, Any]:
    """Generate the closed compiler/Owner payload contract from one registry row."""

    spec = get_runtime_record_spec(record_type)
    if spec is None:
        raise ValueError(
            f"owner_payload_runtime_record_missing:{record_type}"
        )
    return _owner_payload_schema_for_spec(spec)


def _owner_payload_schema_for_spec(spec: RuntimeRecordSpec) -> dict[str, Any]:
    schema = deepcopy(spec.facts_schema)
    _extend_schema_object(
        schema,
        {
            "business_date": SERVER_TEXT,
            "source_refs": SERVER_STRING_LIST,
            "source_message_ids": SERVER_INTEGER_LIST,
            "formal_context": SERVER_OBJECT_LIST,
        },
        required=(
            "business_date",
            "source_refs",
            "source_message_ids",
            "formal_context",
        ),
    )
    if spec.owner_schema_enricher is not None:
        schema = spec.owner_schema_enricher(spec, schema)
    return schema


def owner_command_contract_schema_for_record(
    record_type: str,
) -> dict[str, Any]:
    """Generate the fingerprinted command envelope without self-hash const."""

    spec = get_runtime_record_spec(record_type)
    if spec is None:
        raise ValueError(
            f"owner_payload_runtime_record_missing:{record_type}"
        )
    return _owner_command_contract_schema_for_spec(spec)


def _owner_command_contract_schema_for_spec(
    spec: RuntimeRecordSpec,
) -> dict[str, Any]:
    record_type = spec.record_type
    normalization_risk = _strict_object(
        {
            "code": {
                "type": "string",
                "enum": sorted(REVIEW_RISK_DEFINITIONS),
            },
            "field": SERVER_TEXT,
            "source_refs": SERVER_STRING_LIST,
            "observed_value": {},
            "formal_context_summary": SERVER_TEXT,
            "message_zh": {"type": "string"},
            "human_action_zh": {"type": "string"},
        }
    )
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            **({"owner_semantic_version": {"type": "integer", "const": spec.owner_semantic_version}}
               if spec.owner_semantic_version is not None else {}),
            "schema_version": {
                "type": "string",
                "const": OWNER_COMMAND_VERSION,
            },
            "record_type": {
                "type": "string",
                "const": record_type,
            },
            "business_date": {"type": "string"},
            "source_key": {"type": "string"},
            "source_refs": SERVER_STRING_LIST,
            "source_message_ids": SERVER_INTEGER_LIST,
            "observation_key": {"type": "string"},
            "idempotency_key": {"type": "string"},
            "payload": _owner_payload_schema_for_spec(spec),
            "evidence": SERVER_OPAQUE_OBJECT,
            "formal_context": SERVER_OBJECT_LIST,
            "runtime_fingerprint": {"type": "string"},
            "command_hash": {"type": "string"},
            "_normalization_risks": _array(normalization_risk),
        },
        "required": [
            "schema_version",
            "record_type",
            "business_date",
            "source_key",
            "source_refs",
            "source_message_ids",
            "observation_key",
            "idempotency_key",
            "payload",
            "evidence",
            "formal_context",
            "runtime_fingerprint",
        ],
    }


def _source_ref_schema(
    allowed_source_refs: Iterable[str] | None,
) -> dict[str, Any]:
    if allowed_source_refs is None:
        return {"type": "string"}
    values = sorted(
        {
            str(item).strip()
            for item in allowed_source_refs
            if str(item).strip()
        }
    )
    if not values:
        raise ValueError("business_agent_source_scope_empty")
    return {
        "type": "string",
        "enum": values,
    }


def fact_leaf_paths(schema: dict[str, Any]) -> tuple[str, ...]:
    """Return registry-owned fact field templates accepted from the model."""

    output: list[str] = []

    def walk(node: dict[str, Any], prefix: str) -> None:
        node_type = node.get("type")
        if node_type == "object":
            for name, child in (node.get("properties") or {}).items():
                child_prefix = f"{prefix}.{name}" if prefix else str(name)
                if isinstance(child, dict):
                    walk(child, child_prefix)
            return
        if node_type == "array":
            item = node.get("items") or {}
            if isinstance(item, dict) and item.get("type") == "object":
                walk(item, f"{prefix}[]")
            elif prefix:
                # Primitive arrays are observed as one aggregate field.  The
                # enclosing object row, if any, still owns the one item_index.
                output.append(prefix)
            return
        if prefix:
            output.append(prefix)

    walk(schema, "")
    return tuple(sorted(set(output)))


def evidence_field_path(item: dict[str, Any]) -> str:
    """Materialize one strict field template without accepting free paths."""

    template = str(item.get("field") or "").strip()
    count = template.count("[]")
    item_index = item.get("item_index")
    if count == 0:
        if item_index is not None:
            raise ValueError("scalar_field_forbids_item_index")
        return template
    if count != 1:
        raise ValueError("array_field_requires_one_item_index")
    if item_index is None:
        # Semantic SourceClusters may preserve page/table aggregate evidence
        # at a collection field without assigning it to an arbitrary row.
        return template
    if not isinstance(item_index, int) or item_index < 0:
        raise ValueError("array_field_requires_one_item_index")
    return template.replace("[]", f"[{item_index}]")


def context_tool_schema_for_agent(
    agent_name: str,
    *,
    allowed_source_refs: Iterable[str] | None = None,
) -> dict[str, Any]:
    specs = list_runtime_record_specs(agent_name=agent_name)
    record_types = sorted(spec.record_type for spec in specs)
    allowed_capabilities = sorted(
        {
            capability
            for spec in specs
            for capability in spec.context_capabilities
        }
    )
    query_schema = _strict_object(
        {
            "query_ref": {"type": "string"},
            "capability": {
                "type": "string",
                "enum": allowed_capabilities,
            },
            "query": deepcopy(agent_contracts().roles[agent_name].context_query_schema),
        }
    )
    request_schema = _strict_object(
        {
            "request_ref": {"type": "string"},
            "source_ref": _source_ref_schema(allowed_source_refs),
            "record_type": {"type": "string", "enum": record_types},
            "queries": {
                "type": "array",
                "minItems": 1,
                "maxItems": 8,
                "items": query_schema,
            },
        }
    )
    parameters = _strict_object(
        {
            "requests": {
                "type": "array",
                "maxItems": 8,
                "items": request_schema,
            }
        }
    )
    domain = agent_name.removesuffix("-agent").replace("-", "_")
    return {
        "type": "function",
        "name": f"query_{domain}_context",
        "description": (
            "Query bounded, read-only formal BizHub context. Group all needed "
            "capabilities for the same source and record_type in one request; "
            "the whole call may contain at most eight queries. Use only when "
            "the current source cannot be closed from its own visible facts. "
            "fetch_source_evidence returns only the nearest same-group text "
            "metadata plus bounded same-day text matching explicit query "
            "anchors around the selected source, and never returns protected "
            "media. For master data, customer and supplier are party roles, "
            "so use domain=party with role=customer or role=supplier; use "
            "domain=material for a purchased material name. Relation "
            "capabilities return at most ten formal "
            "candidates. This tool cannot write business data."
        ),
        "parameters": parameters,
        "strict": True,
    }


def stable_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(stable_json(payload).encode("utf-8")).hexdigest()


def _component_source_hashes(*filenames: str) -> dict[str, str]:
    root = Path(__file__).resolve().parent
    output: dict[str, str] = {}
    for filename in filenames:
        path = root / filename
        output[filename] = hashlib.sha256(path.read_bytes()).hexdigest()
    return output


def compute_inference_fingerprint(
    contracts: AgentContracts,
    record_specs: tuple[RuntimeRecordSpec, ...],
) -> str:
    """Fingerprint inputs capable of changing semantic observations."""

    source_hashes = _component_source_hashes(
        "agent_host.py",
        "contributions.py",
        "business_text_catalog.py",
        "business_agent_semantic_contract.py",
        "business_agent_semantic_inference.py",
        "business_agent_source_manifest.py",
        "source_contract.py",
        "sdk_runner.py",
        "heavy_agent_admission_service.py",
        "semantic_sdk.py",
    )
    payload = {
        "component_version": INFERENCE_COMPONENT_VERSION,
        "runtime_version": RUNTIME_VERSION,
        "primary_candidate_schema_version": PRIMARY_CANDIDATE_SCHEMA_VERSION,
        "context_tools_version": CONTEXT_TOOLS_VERSION,
        "context_tool_request_version": CONTEXT_TOOL_REQUEST_VERSION,
        "source_window_contract_version": SOURCE_WINDOW_CONTRACT_VERSION,
        "rule_entries": [rule_entry_payload(entry) for entry in sorted(
            contracts.rule_entries, key=lambda entry: (entry.id, entry.revision),
        )],
        "rule_supersessions": contracts.rule_supersessions,
        "records": [
            {
                "record_type": spec.record_type,
                "agents": list(spec.agents),
                "facts_schema": spec.facts_schema,
                "prompt_description_zh": spec.prompt_description_zh,
                "context_capabilities": list(spec.context_capabilities),
            }
            for spec in record_specs
        ],
        # Terra runs without tools. Keep the schema-47 prompt identity while
        # server-only formal relation types evolve under the deterministic
        # component fingerprint.
        "formal_relation_types": {
            name: list(role.inference_relation_types if role.inference_relation_types is not None else role.relation_types)
            for name, role in contracts.roles.items() if role.observation_role
        },
        "source_hashes": {
            **source_hashes,
            # Terra is explicitly called with tools=[]/tool_choice=none.
            # Preserve the schema-47 inference identity for these historical
            # keys, while deterministic context implementation changes are
            # owned exclusively by deterministic_fingerprint below.
            "business_agent_context_tools_v2.py": (
                "c63bcb06b19467624f24b8f41e28f2b0548a6598cad94ae34c50df8e9e48a59b"
            ),
            "business_agent_context_data_service.py": (
                "d924b57847658991f60dcfbe5c87d9c6595bcc036ae320e93a58f59b9fef7e04"
            ),
        },
    }
    return _fingerprint(payload)


def compute_visual_fingerprint(
    contracts: AgentContracts,
    record_specs: tuple[RuntimeRecordSpec, ...],
) -> str:
    """Fingerprint Sol blind-read, label and complete-window contracts."""

    payload = {
        "component_version": VISUAL_COMPONENT_VERSION,
        # Pre-visual normalizers can move a field to a different source page;
        # old blind reads must not certify that new evidence binding.
        "module_source_hashes": contracts.visual_source_hashes,
        "visual_verification_version": VISUAL_VERIFICATION_VERSION,
        "records": [
            {
                "record_type": spec.record_type,
                "agents": list(spec.agents),
                "facts_schema": spec.facts_schema,
                "review_risks": list(spec.review_risks),
            }
            for spec in record_specs
        ],
        "source_hashes": _component_source_hashes(
            "business_agent_source_manifest.py",
        "source_contract.py",
        "sdk_runner.py",
        "heavy_agent_admission_service.py",
        "semantic_sdk.py",
            "agent_host.py",
            "compiler_policy.py",
            "business_text_catalog.py",
            "../../../kernel/runtime/identifier_grammar.py",
            "business_agent_semantic_visual.py",
            "business_agent_visual_verifier.py",
            "business_agent_visual_views.py",
            "local_image_normalize_service.py",
        ),
    }
    return _fingerprint(payload)


# A module declares a data file that belongs in the runtime's own flat source
# table by prefixing its ``deterministic_source_hashes`` key; the rest of the
# key is the table key.  The platform names no module-owned path itself.
RUNTIME_SOURCE_HASH_PREFIX = "runtime-source:"


def _split_module_source_hashes(
    declared: dict[str, dict[str, str]],
) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    grouped: dict[str, dict[str, str]] = {}
    flat: dict[str, str] = {}
    for module_id, hashes in declared.items():
        own = {}
        for key, digest in hashes.items():
            if not key.startswith(RUNTIME_SOURCE_HASH_PREFIX):
                own[key] = digest
                continue
            flat_key = key.removeprefix(RUNTIME_SOURCE_HASH_PREFIX)
            if flat_key in flat:
                raise ValueError(f"agent_runtime_source_hash_duplicate:{flat_key}")
            flat[flat_key] = digest
        if own:
            grouped[module_id] = own
    return grouped, flat


def compute_deterministic_fingerprint(
    contracts: AgentContracts,
    record_specs: tuple[RuntimeRecordSpec, ...],
    business_write_ownership: BusinessWriteOwnership,
) -> str:
    """Fingerprint compiler, context, Owner and Review-only behavior."""

    formal_names = tuple(
        name for name, role in contracts.roles.items() if role.observation_role
    )
    master_data_domains = {
        name: role.master_data_domains for name, role in contracts.roles.items()
    }
    module_source_hashes, runtime_source_hashes = _split_module_source_hashes(
        contracts.deterministic_source_hashes
    )
    payload = {
        "module_source_hashes": module_source_hashes,
        "owner_shape_errors": contracts.owner_shape_errors,
        "business_write_ownership": catalog_business_write_owners(catalog=business_write_ownership),
        "component_version": DETERMINISTIC_COMPONENT_VERSION,
        "context_tools_version": CONTEXT_TOOLS_VERSION,
        "context_tool_request_version": CONTEXT_TOOL_REQUEST_VERSION,
        "compiled_candidate_version": COMPILED_CANDIDATE_VERSION,
        "owner_command_version": OWNER_COMMAND_VERSION,
        "owner_preview_version": OWNER_PREVIEW_VERSION,
        "decision_version": DECISION_VERSION,
        "review_version": REVIEW_VERSION,
        "records": [spec.fingerprint_payload() for spec in record_specs],
        "owner_command_schemas": {
            spec.record_type: _owner_command_contract_schema_for_spec(spec)
            for spec in record_specs
        },
        "formal_relation_types": {
            name: role.relation_types
            for name, role in contracts.roles.items() if role.observation_role
        },
        "master_data_domains": {
            agent_name: list(master_data_domains.get(agent_name) or ())
            for agent_name in formal_names
        },
        "review_risks": REVIEW_RISK_DEFINITIONS,
        "review_ask_classes": REVIEW_ASK_CLASSES,
        "review_creation_invariant": REVIEW_CREATION_INVARIANT,
        "source_hashes": runtime_source_hashes | _component_source_hashes(
            "agent_host.py",
            "compiler_policy.py",
            "business_text_catalog.py",
            "../../../kernel/runtime/identifier_grammar.py",
            "../../../kernel/runtime/business_write_ownership_service.py",
            "business_agent_owner_command_v1.py",
            "business_agent_deterministic_context.py",
            "business_agent_ledger_identity.py",
            "business_agent_context_data_service.py",
            "business_agent_party_role_type_mismatch.py",
            "business_agent_source_cluster_service.py",
            "source_journal.py",
            "source_lifecycle.py",
            "execution.py",
            "business_agent_semantic_coordinator.py",
            "business_agent_semantic_compiler.py",
            "semantic_fact_helpers.py",
            "../../trade_core/public.py",
            "../../trade_core/reference_comparison.py",
            "../../sales_settlement/statement_reconciliation.py",
            "../../trade_core/statement_reconciliation.py",
            "business_agent_semantic_correction_service.py",
            "business_agent_source_correction_service.py",
            "business_agent_semantic_group_runtime.py",
            "../evidence/workbook_preview_service.py",
            "../evidence/source_file_service.py",
            "business_agent_source_image_recheck_service.py",
            "business_agent_typed_command_compiler.py",
            "business_agent_owner.py",
            "business_agent_existing_document_match.py",
            "../../../kernel/runtime/documents/existing_document.py",
            "business_agent_owner_execution.py",
            "decision_journal.py",
            "prepared_owner_execution.py",
            "business_agent_review_v2_service.py",
            "business_agent_review_experience.py",
            "trade_ledger_apply_service.py",
            "trade_ledger_apply_shared.py",
        ),
    }
    return _fingerprint(payload)


def compute_runtime_fingerprint(
    inference: str, visual: str, deterministic: str
) -> str:
    return _fingerprint(
        {
            "inference_fingerprint": inference,
            "visual_fingerprint": visual,
            "deterministic_fingerprint": deterministic,
        }
    )


def inference_fingerprint() -> str:
    """The installed Host's fingerprint of semantic-observation inputs."""

    from .agent_host import installed_agent_host

    return installed_agent_host().fingerprints.inference


def visual_fingerprint() -> str:
    """The installed Host's fingerprint of blind-read contracts."""

    from .agent_host import installed_agent_host

    return installed_agent_host().fingerprints.visual


def deterministic_fingerprint() -> str:
    """The installed Host's fingerprint of compiler/Owner behavior."""

    from .agent_host import installed_agent_host

    return installed_agent_host().fingerprints.deterministic


def runtime_fingerprint() -> str:
    """The installed Host's overall runtime fingerprint."""

    from .agent_host import installed_agent_host

    return installed_agent_host().fingerprints.runtime


def _walk_schema(
    schema: Any,
    *,
    path: str = "$",
) -> Iterable[tuple[str, dict[str, Any]]]:
    if isinstance(schema, dict):
        yield path, schema
        for key, value in schema.items():
            yield from _walk_schema(value, path=f"{path}.{key}")
    elif isinstance(schema, list):
        for index, value in enumerate(schema):
            yield from _walk_schema(value, path=f"{path}[{index}]")


def validate_strict_openai_schema(schema: dict[str, Any]) -> list[str]:
    """Validate the closed JSON-Schema subset used by typed Owner commands."""

    issues: list[str] = []
    if schema.get("type") != "object":
        issues.append("$:root_must_be_object")
    forbidden = {"allOf", "if", "then", "else", "patternProperties"}
    for path, node in _walk_schema(schema):
        for keyword in forbidden:
            if keyword in node:
                issues.append(f"{path}:forbidden_keyword:{keyword}")
        if node.get("type") == "object":
            if node.get("additionalProperties") is not False:
                issues.append(f"{path}:object_must_close_additional_properties")
            properties = node.get("properties")
            required = node.get("required")
            if not isinstance(properties, dict):
                issues.append(f"{path}:object_properties_missing")
            elif set(required or []) != set(properties):
                issues.append(f"{path}:all_object_fields_must_be_required")
    return issues


def validate_runtime_registry() -> list[str]:
    from .agent_host import installed_agent_host

    host = installed_agent_host()
    record_specs = host.record_specs
    formal_names = set(host.formal_agent_names)
    issues: list[str] = []
    issues.extend(
        f"review_risk_ask_class_invalid:{code}"
        for code, definition in REVIEW_RISK_DEFINITIONS.items()
        if definition.get("ask_class") not in REVIEW_ASK_CLASSES
    )
    if len(host.record_spec_index) != len(record_specs):
        issues.append("duplicate_record_type")
    for spec in record_specs:
        if not spec.agents or any(agent not in formal_names for agent in spec.agents):
            issues.append(f"{spec.record_type}:invalid_agent")
        invalid_required_context_agents = sorted(
            set(spec.required_context_agents) - set(spec.agents)
        )
        if invalid_required_context_agents:
            issues.append(
                f"{spec.record_type}:required_context_agent_not_registered:"
                f"{','.join(invalid_required_context_agents)}"
            )
        if spec.required_context_agents and not spec.context_capabilities:
            issues.append(
                f"{spec.record_type}:required_context_has_no_capability"
            )
        if spec.effect == "write":
            owner = get_business_write_owner(spec.owner_record_type or "")
            if owner is None:
                issues.append(f"{spec.record_type}:write_owner_missing")
            elif spec.owner is None:
                issues.append(f"{spec.record_type}:canonical_writer_missing")
        elif spec.owner_record_type is not None:
            issues.append(f"{spec.record_type}:non_write_has_owner")
        unknown_risks = sorted(set(spec.review_risks) - set(REVIEW_RISK_DEFINITIONS))
        if unknown_risks:
            issues.append(
                f"{spec.record_type}:unknown_review_risks:{','.join(unknown_risks)}"
            )
        schema_issues = validate_strict_openai_schema(spec.facts_schema)
        issues.extend(
            f"{spec.record_type}:facts_schema:{issue}" for issue in schema_issues
        )
        try:
            Draft202012Validator.check_schema(
                _owner_command_contract_schema_for_spec(spec)
            )
        except Exception as exc:
            issues.append(
                f"{spec.record_type}:owner_command_schema:"
                f"{type(exc).__name__}:{exc}"
            )
    for agent_name in host.formal_agent_names:
        tool = context_tool_schema_for_agent(agent_name)
        if tool.get("strict") is not True:
            issues.append(f"{agent_name}:context_tool_not_strict")
        issues.extend(
            f"{agent_name}:context_tool:{issue}"
            for issue in validate_strict_openai_schema(tool["parameters"])
        )
    return issues


def declared_answerable_uncertainty_fields(*, record_type, owner_payload, source_refs,
        uncertainties=(), field_evidence=(), agent_name=None):
    """只有来源内明确声明、且 Owner 可作答的业务叶子允许暂缺。"""
    sources = set(source_refs)
    declared = [row for row in uncertainties if isinstance(row, dict)]
    declared.extend({"field": row.get("source_field") or evidence_field_path(row), "source_refs": [row.get("source_ref")], "kind": "unreadable"}
        for row in field_evidence if row.get("readability") == "unreadable")
    return tuple(sorted({str(row.get("field") or "") for row in declared
        if row.get("kind") in {"unreadable", "missing_source", "relation_ambiguous", "source_conflict"}
        and set(row.get("source_refs") or source_refs) <= sources
        and is_owner_answerable_review_field(record_type=record_type, owner_payload=owner_payload,
            field_path=row.get("field"), agent_name=agent_name)}))


def unresolved_answerable_observation_risks(*, record_type, owner_payload, source_refs, field_evidence):
    return [{"code": "source_required_field_missing", "field": field, "source_refs": list(source_refs),
        "message_zh": "来源未能明确这项业务事实，请核实后填写。"}
        for field in declared_answerable_uncertainty_fields(record_type=record_type, owner_payload=owner_payload,
            source_refs=source_refs, field_evidence=field_evidence)
        if read_materialized_field_value(owner_payload, field)[1] == "unknown"]
