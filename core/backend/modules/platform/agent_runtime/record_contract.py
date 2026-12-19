"""Customer-neutral observation contracts shared by module contributions."""

from __future__ import annotations

from copy import deepcopy

from dataclasses import dataclass

from typing import Any, Awaitable, Callable, Iterable, Literal

AgentName = str



CONTEXT_CAPABILITIES = (
    "resolve_master_data_candidates",
    "fetch_source_evidence",
    "find_formal_relation_candidates",
    "find_owner_linkage_candidates",
)


def _nullable(kind: str, *, enum: Iterable[Any] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": [kind, "null"]}
    if enum is not None:
        schema["enum"] = [*enum, None]
    return schema


def _strict_object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


def _array(item_schema: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": item_schema}


@dataclass(frozen=True)
class ReviewPartitionContract:
    """按某个分区字段把一张整单的待审拆开：键名和口径由登记方声明。

    The runtime only reads the declared storage keys and calls the declared
    hooks, so partition field names, labels and payload shapes stay with the
    contributing module.  The keys are storage-protocol names: already
    persisted decisions, executions and run payloads keep reading exactly as
    before.
    """

    scope_evidence_key: str
    result_key: str
    results_key: str
    rejection_result_key: str
    supersede_reason_code: str
    # 本次执行的分区结果行（挂在待审/执行负载上）；不是分区执行时返回 None。
    execution_result: Callable[..., dict[str, Any] | None]
    # 待审收回时交给登记方补充口径的结果行（如补充所属品类）。
    reconcile_row: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]
    # 整单待审被分区结果取代时的中文说明；不适用返回 None。
    whole_sheet_note: Callable[[dict[str, Any], tuple[dict[str, Any], ...]], str | None]
    # 执行期分区拒绝结果映射成 Owner 风险；不适用返回 None。
    apply_rejection_risk: Callable[..., dict[str, Any] | None]


@dataclass(frozen=True)
class RuntimeRecordSpec:
    record_type: str
    agents: tuple[AgentName, ...]
    facts_schema: dict[str, Any]
    identity_fields: tuple[str, ...]
    required_fact_paths: tuple[str, ...]
    context_capabilities: tuple[str, ...]
    required_context_agents: tuple[AgentName, ...]
    compiler_key: str
    owner_record_type: str | None
    effect: Literal["write", "context", "ignore"]
    review_risks: tuple[str, ...]
    prompt_description_zh: str
    owner_preview: str | None
    owner_writer: str | None
    owner_readback: str | None
    review_projector: str
    owner_schema_enricher: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None
    owner_case_context_reader: Callable[..., Any] | None = None
    owner_answer_basis_required: Callable[[dict[str, Any]], bool] | None = None
    owner_review_identity_matches: Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[bool]] | None = None
    owner_source_change_review: Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[list[dict[str, Any]] | None]] | None = None
    owner_review_risk_matches: Callable[..., bool] | None = None
    answerable_relation_fields: tuple[str, ...] = ()
    # 原图更正按记录类型登记：更正会改多少库存数量（预览展示）。
    source_correction_inventory_delta: Callable[..., Awaitable[dict[str, Any]]] | None = None
    # 按分区拆待审的登记：分区字段、口径和存储键名由登记方声明。
    review_partition: ReviewPartitionContract | None = None
    canonical_owner: str | None = None
    # 负责方命令的语义版本：登记方声明（如 2），通用管线照登记写进命令和命令契约，不按编译键列名单。
    owner_semantic_version: int | None = None

    @property
    def owner(self) -> str | None:
        return self.canonical_owner

    def fingerprint_payload(self) -> dict[str, Any]:
        return {
            "record_type": self.record_type,
            "agents": list(self.agents),
            "facts_schema": self.facts_schema,
            "identity_fields": list(self.identity_fields),
            "required_fact_paths": list(self.required_fact_paths),
            "context_capabilities": list(self.context_capabilities),
            "required_context_agents": list(self.required_context_agents),
            "compiler_key": self.compiler_key,
            "owner_record_type": self.owner_record_type,
            "owner": self.owner,
            "effect": self.effect,
            "review_risks": list(self.review_risks),
            "prompt_description_zh": self.prompt_description_zh,
            "owner_preview": self.owner_preview,
            "owner_writer": self.owner_writer,
            "owner_readback": self.owner_readback,
            "review_projector": self.review_projector,
            "answerable_relation_fields": list(self.answerable_relation_fields),
            "owner_case_context_reader": (
                f"{self.owner_case_context_reader.__module__}:{self.owner_case_context_reader.__qualname__}"
                if self.owner_case_context_reader is not None else None
            ),
            "owner_answer_basis_required": (
                f"{self.owner_answer_basis_required.__module__}:{self.owner_answer_basis_required.__qualname__}"
                if self.owner_answer_basis_required is not None else None
            ),
            "owner_review_identity_matches": (
                f"{self.owner_review_identity_matches.__module__}:{self.owner_review_identity_matches.__qualname__}"
                if self.owner_review_identity_matches is not None else None
            ),
            "owner_source_change_review": (
                f"{self.owner_source_change_review.__module__}:{self.owner_source_change_review.__qualname__}"
                if self.owner_source_change_review is not None else None
            ),
            "owner_review_risk_matches": (
                f"{self.owner_review_risk_matches.__module__}:{self.owner_review_risk_matches.__qualname__}"
                if self.owner_review_risk_matches is not None else None
            ),
            **{
                name: f"{hook.__module__}:{hook.__qualname__}"
                for name, hook in (
                    ("source_correction_inventory_delta", self.source_correction_inventory_delta),
                )
                if hook is not None
            },
            "review_partition": (
                {
                    "scope_evidence_key": partition.scope_evidence_key,
                    "result_key": partition.result_key,
                    "results_key": partition.results_key,
                    "rejection_result_key": partition.rejection_result_key,
                    "supersede_reason_code": partition.supersede_reason_code,
                    **{
                        name: f"{hook.__module__}:{hook.__qualname__}"
                        for name, hook in (
                            ("execution_result", partition.execution_result),
                            ("reconcile_row", partition.reconcile_row),
                            ("whole_sheet_note", partition.whole_sheet_note),
                            ("apply_rejection_risk", partition.apply_rejection_risk),
                        )
                    },
                }
                if (partition := self.review_partition) is not None
                else None
            ),
        }


SOURCE_RISKS = (
    "visual_value_unreadable",
    "visual_value_conflict",
    "source_text_conflict",
    "source_required_field_missing",
)


RELATION_RISKS = (
    "master_data_ambiguous",
    "formal_relation_ambiguous",
    # Server-only: relation-first v1 raises one pick-one Review when formal
    # identifiers match several formal records.
    "formal_relation_multiple_matches",
    # Server-only: the counterparty's formal identity does not fit the record type.
    "party_role_record_type_mismatch",
)


OWNER_RISKS = (
    "owner_lifecycle_conflict",
    "duplicate_identity_conflict",
    "business_direction_conflict",
    "numeric_closure_failed",
    "formal_state_conflict",
)


WRITE_RISKS = SOURCE_RISKS + RELATION_RISKS + OWNER_RISKS


def _spec(
    record_type: str,
    *,
    agents: tuple[AgentName, ...],
    facts: dict[str, Any],
    identity: tuple[str, ...],
    compiler: str,
    owner: str | None,
    effect: Literal["write", "context", "ignore"],
    description: str,
    context: tuple[str, ...] = CONTEXT_CAPABILITIES,
    required_context: tuple[AgentName, ...] = (),
    risks: tuple[str, ...] | None = None,
    required: tuple[str, ...] = (),
    owner_schema_enricher: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None,
    owner_case_context_reader: Callable[..., Any] | None = None,
    owner_answer_basis_required: Callable[[dict[str, Any]], bool] | None = None,
    owner_review_identity_matches: Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[bool]] | None = None,
    owner_source_change_review: Callable[[Any, dict[str, Any], dict[str, Any]], Awaitable[list[dict[str, Any]] | None]] | None = None,
    owner_review_risk_matches: Callable[..., bool] | None = None,
    answerable_relation_fields: tuple[str, ...] = (),
    source_correction_inventory_delta: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    review_partition: ReviewPartitionContract | None = None,
    owner_semantic_version: int | None = None,
) -> RuntimeRecordSpec:
    owner_preview = (
        "backend/modules/platform/agent_runtime/business_agent_owner.py:preview_owner_command"
        if owner is not None
        else None
    )
    owner_writer = (
        "backend/modules/platform/agent_runtime/business_agent_owner.py:apply_owner_command"
        if owner is not None
        else None
    )
    owner_readback = (
        "backend/modules/platform/agent_runtime/business_agent_owner.py:readback_owner_apply"
        if owner is not None
        else None
    )
    return RuntimeRecordSpec(
        record_type=record_type,
        owner_schema_enricher=owner_schema_enricher,
        owner_case_context_reader=owner_case_context_reader,
        owner_answer_basis_required=owner_answer_basis_required,
        owner_review_identity_matches=owner_review_identity_matches,
        owner_source_change_review=owner_source_change_review,
        owner_review_risk_matches=owner_review_risk_matches,
        answerable_relation_fields=answerable_relation_fields,
        source_correction_inventory_delta=source_correction_inventory_delta,
        review_partition=review_partition,
        owner_semantic_version=owner_semantic_version,
        agents=agents,
        facts_schema=facts,
        identity_fields=identity,
        required_fact_paths=required,
        context_capabilities=context,
        required_context_agents=required_context,
        compiler_key=compiler,
        owner_record_type=owner,
        effect=effect,
        review_risks=risks if risks is not None else (WRITE_RISKS if effect == "write" else SOURCE_RISKS),
        prompt_description_zh=description,
        owner_preview=owner_preview,
        owner_writer=owner_writer,
        owner_readback=owner_readback,
        review_projector=(
            "backend/modules/platform/agent_runtime/business_agent_review_v2_service.py:"
            "project_business_agent_review_v2"
        ),
    )



def shared_record_specs(roles):
    reference_agents = tuple(role.agent_name for role in roles if role.simple_reader_source_references)
    references = (_spec(
        "source_reference", agents=reference_agents, owner=None, effect="context",
        compiler="source_reference", context=(), description="已核对的补充证据，仅保存来源和认回的正式对象。",
        facts={"type": "object", "additionalProperties": False,
               "properties": {"observed_type": {"type": "string"}, "reason": {"type": "string"},
                              "documents": {"type": "array", "items": {"type": "string"}}},
               "required": ["observed_type", "reason", "documents"]},
        identity=("observed_type", "documents", "reason"),
    ),) if reference_agents else ()
    return (
    *references,
    _spec(
        'source_correction_relation',
        agents=tuple(role.agent_name for role in roles if role.observation_role and role.source_corrections),
        facts={'type': 'object',
         'additionalProperties': False,
         'properties': {'correction_ref': {'type': ['string', 'null']},
                        'target_source_ref': {'type': ['string', 'null']},
                        'target_record_type': {'type': ['string', 'null']},
                        'target_field': {'type': ['string', 'null']},
                        'original_value': {'type': ['string', 'null']},
                        'corrected_value': {'type': ['string', 'null']},
                        'reason': {'type': ['string', 'null']}},
         'required': ['correction_ref',
                      'target_source_ref',
                      'target_record_type',
                      'target_field',
                      'original_value',
                      'corrected_value',
                      'reason']},
        identity=('correction_ref', 'target_source_ref', 'target_field'),
        compiler='source_correction_relation',
        owner=None,
        effect='context',
        description='服务端专用的自然语言纠错关系结果；模型不得作为普通候选输出。',
        context=(),
        risks=('formal_relation_ambiguous',),
    ),
    _spec(
        'ignore',
        agents=tuple(role.agent_name for role in roles if role.observation_role),
        facts={'type': 'object',
         'additionalProperties': False,
         'properties': {'reason': {'type': ['string', 'null']},
                        'source_kind': {'type': ['string', 'null']}},
         'required': ['reason', 'source_kind']},
        identity=('reason',),
        compiler='ignore',
        owner=None,
        effect='ignore',
        description='明确无业务效果的来源；若来源可能含业务但不可读或关系不明，必须保留 uncertainty 并进入 Review，不得静默跳过。',
        # Relation-first v1 also queries formal relations for ignore
        # candidates (read-only); it never grants write capabilities.
        context=('find_formal_relation_candidates',),
        risks=('visual_value_unreadable', 'visual_value_conflict', 'source_text_conflict', 'source_required_field_missing') + RELATION_RISKS,
    ),
    )


def _extend_schema_object(
    schema: dict[str, Any],
    additions: dict[str, dict[str, Any]],
    *,
    required: Iterable[str] = (),
) -> None:
    properties = schema.setdefault("properties", {})
    properties.update(deepcopy(additions))
    current_required = list(schema.get("required") or [])
    schema["required"] = list(
        dict.fromkeys([*current_required, *required])
    )
    schema["additionalProperties"] = False

def _extend_schema_array_items(
    schema: dict[str, Any],
    field: str,
    additions: dict[str, dict[str, Any]],
) -> None:
    array_schema = (schema.get("properties") or {}).get(field)
    if not isinstance(array_schema, dict):
        raise ValueError(f"owner_payload_array_missing:{field}")
    item_schema = array_schema.get("items")
    if not isinstance(item_schema, dict):
        raise ValueError(f"owner_payload_array_items_missing:{field}")
    _extend_schema_object(item_schema, additions)
