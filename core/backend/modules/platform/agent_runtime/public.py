"""Public Agent-runtime providers."""

from __future__ import annotations

from .contributions import (
    AgentContribution, AgentContracts, AgentRole, AgentRuleEntry, AgentRuleScope,
    AgentKnowledgeScope, AgentKnowledgeProjection, RuleValidationIssue,
    render_agent_knowledge,
    RuleValidationError, assemble_agent_contracts, read_agent_knowledge, with_clarifications,
)
from .query_contract import AgentQueryPolicy, require_business_tool
from .execution import (
    ExecutionBudget,
    ExecutionBudgetError,
    UncertainTaskEffect,
    bounded_request,
)
from .record_contract import (
    ReviewPartitionContract,
    RuntimeRecordSpec,
    _array as array_schema,
    _extend_schema_array_items as extend_array_item_schema,
    _extend_schema_object as extend_object_schema,
    _spec as record_spec,
    _strict_object as strict_object_schema,
)

MODULE_ID = "platform.agent_runtime"

_ORIGINAL_SOURCE_READ_NAMES = frozenset({
    "ORIGINAL_SOURCE_DOCUMENT_MAX_BYTES",
    "ORIGINAL_SOURCE_EXCEL_ROW_WINDOW_MAX",
    "ORIGINAL_SOURCE_IMAGE_EXTENSIONS",
    "ORIGINAL_SOURCE_IMAGE_MAX_BYTES",
    "ORIGINAL_SOURCE_PDF_PAGE_WINDOW_MAX",
    "OriginalSourceReader",
    "emit_original_image",
    "original_source_hash_fields",
    "original_source_ok_rows",
    "read_document_window",
    "read_original_file_bytes",
    "read_original_source",
})


def list_module_manifests(*, include_details: bool = False, category: str | None = None):
    from backend.kernel.rule_governance.public import list_module_manifests as query
    from .agent_host import installed_agent_host

    return query(registry=installed_agent_host().registry, include_details=include_details, category=category)


def get_module_manifest(module_id: str):
    from backend.kernel.rule_governance.public import get_module_manifest as query
    from .agent_host import installed_agent_host

    return query(module_id, registry=installed_agent_host().registry)


def build_system_map():
    from backend.kernel.rule_governance.public import build_system_map as query
    from .agent_host import installed_agent_host

    return query(registry=installed_agent_host().registry)


def strict_live_readonly_read_apis(module_id: str | None = None):
    from backend.kernel.rule_governance.public import strict_live_readonly_read_apis as query
    from .agent_host import installed_agent_host

    return query(module_id, registry=installed_agent_host().registry)


def check_module_manifest_drift(*, module_id: str | None = None, repo_root=None, source="runtime_registry"):
    from backend.kernel.rule_governance.public import check_module_manifest_drift as query
    from .agent_host import installed_agent_host

    return query(registry=installed_agent_host().registry, module_id=module_id, repo_root=repo_root, source=source)


def explain_module_metric(module_id: str, metric: str):
    from backend.kernel.rule_governance.public import explain_module_metric as query
    from .agent_host import installed_agent_host

    return query(module_id, metric, registry=installed_agent_host().registry)


def get_module_evidence(ref: str, *, module_id: str | None = None, include_bounded_preview: bool = False, preview_limit: int = 3, db_path=None):
    from backend.kernel.rule_governance.public import get_module_evidence as query
    from .agent_host import installed_agent_host

    return query(ref, registry=installed_agent_host().registry, module_id=module_id, include_bounded_preview=include_bounded_preview, preview_limit=preview_limit, db_path=db_path)


def list_module_anomalies(*, module_id: str | None = None, severity: str | None = None):
    from backend.kernel.rule_governance.public import list_module_anomalies as query
    from .agent_host import installed_agent_host

    return query(registry=installed_agent_host().registry, module_id=module_id, severity=severity)


def runtime_module_is_enabled(module_id: str, *, registry=None) -> bool:
    from backend.architecture.enterprise_operations_public import module_is_enabled as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    return query(module_id, registry=registry)


def require_runtime_module_enabled(module_id: str, error_code: str, *, registry=None) -> None:
    from backend.architecture.enterprise_operations_public import require_module_enabled as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    query(module_id, error_code, registry=registry)


def require_manifest_module_enabled(module_id: str, *, registry=None) -> None:
    from backend.architecture.core_business_operation_gate import require_manifest_module_enabled as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    query(module_id, registry=registry)


def require_core_business_modules(module_ids, *, registry=None) -> None:
    from backend.architecture.core_business_operation_gate import require_core_business_modules as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    query(module_ids, registry=registry)


def require_trade_record_module_enabled(record_type: str, *, registry=None) -> None:
    from backend.architecture.core_business_operation_gate import require_trade_record_module_enabled as query

    if registry is None:
        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
    query(record_type, registry=registry)


_OWNER_THRESHOLD_SERVICE_NAMES = frozenset({
    "OwnerThresholds",
    "get_owner_threshold",
    "list_owner_threshold_defaults",
    "load_owner_thresholds",
    "owner_threshold",
    "reset_published_owner_thresholds",
    "resolve_owner_threshold_previewer",
})
_OWNER_THRESHOLD_PACK_NAMES = frozenset({
    "OwnerThresholdPack",
    "apply_owner_threshold_pack",
    "derive_owner_threshold_pack",
    "preview_owner_threshold_pack",
    "readback_owner_thresholds",
})


def __getattr__(name: str):
    if name in {
        "preview_mail_evidence_command",
        "resolve_mail_return_disposition",
        "mail_evidence_missing_fields",
    }:
        from . import mail_evidence_contract
        return getattr(mail_evidence_contract, name)
    if name in {
        "normalize_mail_schedule_review_context",
        "normalize_materialized_mail_context_uncertainties",
        "normalize_mail_candidate_uncertainties_after_context",
    }:
        from . import business_agent_mail_context_policy
        return getattr(business_agent_mail_context_policy, name)
    if name in {
        "_enrich_mail_po_candidates_from_source_documents",
        "_mail_material_context_risks",
        "_normalize_mail_candidate_value_shapes",
        "_normalize_mail_context_uncertainties",
        "_normalize_mail_return_case_correction_semantics",
        "_normalize_mail_return_dispatch_semantics",
        "_normalize_outgoing_mail_thread_context",
    }:
        from . import mail_semantic_normalization
        return getattr(mail_semantic_normalization, name)
    if name in _OWNER_THRESHOLD_SERVICE_NAMES:
        from . import owner_threshold_service

        return getattr(owner_threshold_service, name)
    if name in _OWNER_THRESHOLD_PACK_NAMES:
        from . import owner_threshold_pack

        return getattr(owner_threshold_pack, name)
    if name == "schedule_review_explanation_backfill":
        from .review_case_explanation import schedule_review_explanation_backfill
        return schedule_review_explanation_backfill
    if name == "SourcePartV1":
        from .source_contract import SourcePartV1
        return SourcePartV1
    if name in {"DECISION_VERSION", "decision_row_payload", "execute_prepared_decision_owner", "read_prepared_decision"}:
        from . import business_agent_decision_v2_service as decisions
        return getattr(decisions, name)
    if name in {"ExecutionAuthorization", "OwnerPlan", "OwnerEffect", "VerifiedReadback"}:
        from . import prepared_owner_execution as execution
        return getattr(execution, name)
    if name == "erpnext_site_instructions":
        from .erpnext_read_tools import site_instructions
        return site_instructions
    if name == "clear_erpnext_site_instructions_cache":
        from .erpnext_read_tools import clear_site_instructions_cache
        return clear_site_instructions_cache
    if name == "run_erp_read":
        from .erpnext_read_tools import run_erp_read
        return run_erp_read
    if name == "LINKED_DOCS_METHOD":
        from .erpnext_read_tools import LINKED_DOCS_METHOD
        return LINKED_DOCS_METHOD
    if name == "is_admin_own_session":
        from .erpnext_read_tools import is_admin_own_session
        return is_admin_own_session
    if name == "run_readonly_compute":
        from .supervisor_readonly_compute_service import run_readonly_compute
        return run_readonly_compute
    if name in {"run_erpnext_readonly_sql", "clear_readonly_sql_table_cache", "is_readonly_sql_configured", "parse_readonly_db_url", "validate_readonly_sql"}:
        from . import erpnext_readonly_sql_service as _ro_sql
        return getattr(_ro_sql, name)
    if name in _ORIGINAL_SOURCE_READ_NAMES:
        from . import original_source_read
        return getattr(original_source_read, name)

    if name in {
        "assemble_agent_host", "initialize_agent_host", "install_agent_host", "installed_agent_host",
        "get_business_write_owner", "list_business_write_owners",
        "summarize_business_write_ownership", "validate_business_write_ownership",
    }:
        from . import agent_host

        return getattr(agent_host, name)
    # Contract discovery and durable tasks also run without the optional SDK
    # executor or its Host admission/configuration dependencies installed.
    if name in {
        "prepare_agent_image_local_path",
        "prepare_agent_semantic_overview_local_path",
    }:
        # Shared agent image transport preparation (wxgf/HEVC/HEIF -> JPEG,
        # bounded dimension/byte transport views); customer modules must
        # import it through this public surface.
        from . import local_image_normalize_service as _image_transport

        return getattr(_image_transport, name)
    if name in {
        "_append_note",
        "_optional_positive_int",
        "_sf_tracking_note",
        "_sf_waybill_no",
        "_to_date",
        "_to_int",
        "resolve_message_business_date",
    }:
        from . import trade_ledger_apply_shared as _shared

        return getattr(_shared, name)
    if name in {
        "reused_inference_result",
        "visual_candidate_fingerprints",
    }:
        from . import business_agent_stage_reuse as _stage_reuse

        return getattr(_stage_reuse, name)
    if name == "apply_slice_sales_return_payload":
        # Registry-declared apply entrypoint; callers must not import the
        # owning customer module directly.
        from .trade_ledger_apply_registry import resolve as _resolve_trade_entrypoint

        from .agent_host import installed_agent_host

        registry = installed_agent_host().registry
        require_trade_record_module_enabled("slice_sales_return", registry=registry)
        return _resolve_trade_entrypoint("slice_sales_return", registry=registry)
    if name == "apply_trade_ledger_result":
        from . import trade_ledger_apply_service as _trade_hub

        return getattr(_trade_hub, name)
    if name == "append_correction_trace":
        from . import business_agent_correction_trace as _correction_trace

        return getattr(_correction_trace, name)
    if name == "log_business_agent_semantic_fingerprints":
        from . import business_agent_semantic_gate as _gate

        return getattr(_gate, name)
    if name == "execute_semantic_business_agent_batch":
        from . import business_agent_semantic_coordinator as _coordinator

        return getattr(_coordinator, name)
    if name in {
        "BusinessAgentSourceRequeueAction",
        "BusinessAgentSourceRequeueOut",
    }:
        from . import business_agent_semantic_requeue_api as _requeue_api

        return getattr(_requeue_api, name)
    if name in {
        "_cluster_result_has_decision",
        "_newer_completed_cluster_id",
        "_review_payload",
        "_semantic_review_decision_id",
        "_validated_cluster_members",
        "queue_business_agent_semantic_message",
        "requeue_business_agent_semantic_cluster",
        "requeue_business_agent_semantic_review",
        "requeue_business_agent_semantic_sources",
        "requeue_review_with_hint",
        "resolve_business_agent_semantic_review_cluster",
        "restore_source_cluster_projection",
        "superseded_source_decisions",
    }:
        from . import business_agent_semantic_queue as _queue

        return getattr(_queue, name)
    if name in {
        "CliproxyAgentError",
        "UNTRUSTED_INPUT_PREAMBLE",
        "build_cliproxy_request_metadata",
        "call_cliproxy_responses",
    }:
        from . import cliproxy_agent_client as _cliproxy

        return getattr(_cliproxy, name)
    if name in {"list_matching_experiences", "experience_order_key"}:
        from .review_experience_store import list_matching, order_key
        return list_matching if name == "list_matching_experiences" else order_key
    if name == "agent_activity":
        from . import agent_activity as _activity

        return _activity
    if name in {"agent_model_routing", "agent_effective_route", "agent_route_target"}:
        # 智能助手的主备模型与按天用量（总监问答、助手页用）。
        from . import agent_model_routing as _routing

        return {"agent_model_routing": _routing, "agent_effective_route": _routing.effective_route,
                "agent_route_target": _routing.route_target}[name]
    if name in {
        "derive_confirmed_field_evidence",
        "load_source_cluster_experience_evidence",
    }:
        from . import business_agent_review_experience_event_service as _event_service

        return getattr(_event_service, name)
    if name in {
        "BUSINESS_BURST_WINDOW_TEXT_CHARS",
        "SourceManifestV1",
        "build_source_manifest",
        "plan_source_windows",
        "source_catalog_from_manifest",
        "stable_json",
    }:
        from . import business_agent_source_manifest as _source_manifest

        return getattr(_source_manifest, name)
    if name in {
        "GroupAgentRuntimeSpec",
        "build_group_agent_runtime_snapshot",
        "build_group_image_chain_snapshot",
        "consume_pending_group_agent_queue_once",
        "run_group_agent_business_date",
        "group_agent_backoff_snapshot",
        "group_agent_consumer_loop",
        "list_pending_group_agent_business_dates",
        "read_duty_desk_consumer_heartbeat",
        "read_job_heartbeats",
        "record_duty_desk_consumer_heartbeat",
        "record_group_agent_attempt",
        "read_duty_control",
        "write_duty_control",
    }:
        from . import group_agent_runtime_service as _group_runtime

        return getattr(_group_runtime, name)
    if name == "trial_reread":
        # 同类已办旧单只读试跑（三方合议 4.4），公司配置改规则前在网页上比一比。
        from .reader_trial_run import trial_reread

        return trial_reread
    if name in {"SourceTimeRule", "source_time_for", "apply_message_time", "is_message_time_field"}:
        from . import source_time_policy as _source_time_policy

        return getattr(_source_time_policy, name)
    if name in {
        "FieldDefaultRule", "field_default_for", "ReportHeaderScope", "ReportQuantityRule",
        "fill_report_field", "report_scope_risks", "report_scope_renderer", "unproven_report_values",
    }:
        from . import field_default_policy as _field_default_policy

        return getattr(_field_default_policy, name)
    if name in {
        "AgentRuntimeBinding",
        "AgentRuntimeContribution",
        "assemble_agent_runtime_bindings",
        "binding_for_agent",
        "binding_for_group",
        "bindings_in_digest_order",
    }:
        from . import agent_runtime_bindings as _runtime_bindings

        return getattr(_runtime_bindings, name)
    if name in {
        "AgentServicesPolicy",
        "AnsweredReviewAction",
        "CompilerPolicy",
        "CompilerPolicyContribution",
        "ContextDataPolicy",
        "DeterministicContextPolicy",
        "OwnerPolicy",
        "SemanticCompilePolicy",
        "SemanticPreparation",
        "TypedCompilePolicy",
        "VisualVerifierPolicy",
        "assemble_compiler_policy",
        "compiler_policy",
        "semantic_preparation",
    }:
        from . import compiler_policy as _compiler_policy

        return getattr(_compiler_policy, name)
    if name in {
        "is_semantic_agent_of_kind",
        "label_by_kind",
        "label_list_by_kind",
        "semantic_agent_name_by_kind",
        "semantic_agent_names_by_kind",
    }:
        from . import business_text_catalog as _business_text_catalog

        return getattr(_business_text_catalog, name)
    if name in {
        "SourceClusterClaim",
        "SqlAlchemySourceSession",
        "semantic_runtime_code_version",
        "SourceClusterStateError",
        "wake_inventory_waits",
        "claim_next_source_cluster_promotion",
        "latest_source_technical_failures",
        "source_cluster_failure_with_retry_policy",
        "supersede_stale_unfinished_source_clusters",
    }:
        from . import business_agent_source_cluster_service as _cluster

        return getattr(_cluster, name)
    if name in {"InferenceCheckpoint", "PreparedBatch", "SourceCoverageOutcome",
                "PendingSourceCommit", "run_source_lifecycle"}:
        from . import source_lifecycle

        return getattr(source_lifecycle, name)
    if name == "ExecutionIdentity":
        from .source_journal import ExecutionIdentity

        return ExecutionIdentity
    if name in {"AgentsToolLoopError", "run_agents_tool_loop", "sdk_usage_payload"}:
        from . import sdk_runner

        return getattr(sdk_runner, name)
    if name in {
        "DocumentRoutingReading",
        "DocumentRoutingRule",
        "rebind_bound_results",
        "route_by_counterparty",
    }:
        from . import business_agent_party_role_type_mismatch as _document_routing

        return getattr(_document_routing, name)
    if name in {
        "BLOCK_COUNT_WITH_UNIT_RE",
        "_coalesce_duplicate_root_notes",
        "_expand_composite_semantic_evidence",
        "_filter_candidate_item_refs",
        "_normalize_semantic_metadata_evidence",
        "_normalize_semantic_tax_rate_units",
        "SERVER_CONTEXT_BINDING_ORIGIN",
        "TARGETED_IDENTITY_BLIND_REGION",
        "VISIBLE_NUMBER_TOKEN_RE",
        "append_semantic_root_note",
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
    }:
        from . import semantic_fact_helpers as _semantic_fact_helpers

        return getattr(_semantic_fact_helpers, name)
    if name in {
        "LEDGER_RESOLUTION_BASES", "apply_ledger_visual_identity_resolutions",
        "ledger_from_formal_context", "resolve_ledger_crystal_id",
    }:
        from . import business_agent_ledger_identity

        return getattr(business_agent_ledger_identity, name)
    if name in {
        "finalize_merged_candidate", "has_repeat_intent",
        "merge_pending_fact_commands", "pending_fact_row_alignment",
        "semantic_processor_input_observation",
        "processor_ledger_observations",
        "bound_relation_results", "bound_relation_rows", "compact_identifier",
        "row_awaits_shipment", "select_relation_rows", "check_model_linked_record",
    }:
        from . import business_agent_existing_document_match

        return getattr(business_agent_existing_document_match, name)
    if name == "apply_document_routing":
        from .business_agent_party_role_type_mismatch import apply_document_routing

        return apply_document_routing
    if name in {
        "agent_master_data_domains",
        "CONTEXT_TOOLS_VERSION",
        "CONTEXT_TOOL_REQUEST_VERSION",
        "inference_fingerprint",
        "REVIEW_ASK_CLASSES",
        "REVIEW_RISK_DEFINITIONS",
        "REVIEW_VERSION",
        "runtime_fingerprint",
        "review_ask_class",
        "context_tool_schema_for_agent",
        "evidence_field_path",
        "get_runtime_record_spec",
    "list_runtime_record_specs",
        "list_runtime_record_specs",
    }:
        from . import business_agent_registry as _registry

        return getattr(_registry, name)
    if name in {
        "CONTEXT_GROUP_ROLES",
        "SERVER_ONLY_RECORD_TYPES",
        "MaterializedSemanticCandidate",
        "SemanticCandidateContractError",
        "SEMANTIC_RUNTIME_VERSION",
    }:
        from . import business_agent_semantic_contract as _semantic_contract

        return getattr(_semantic_contract, name)
    if name in {
        "SemanticCandidateFailure",
        "compile_semantic_candidate_payload",
    }:
        from . import business_agent_semantic_compiler as _semantic_compiler

        return getattr(_semantic_compiler, name)
    if name in {
        "exclude_visual_failed_candidates",
    }:
        from . import business_agent_semantic_visual as _semantic_visual

        return getattr(_semantic_visual, name)
    if name in {
        "DeterministicContextResult",
        "context_evidence_source_ref",
        "context_fact_value",
        "context_query_payload",
        "close_deterministic_business_context",
        "close_visual_deterministic_business_context",
        "merge_deterministic_context_results",
    }:
        from . import business_agent_deterministic_context as _deterministic_context

        return getattr(_deterministic_context, name)
    if name in {
        "SemanticInferenceError",
        "SemanticModelConfig",
        "read_semantic_knowledge",
    }:
        from . import business_agent_semantic_inference as _semantic_inference

        return getattr(_semantic_inference, name)
    if name in {
        "BusinessAgentContextToolError",
        "MAX_RESULT_ROWS",
        "_formal_relation_candidates",
        "_master_data_candidates",
        "_owner_match_preview",
    }:
        from . import business_agent_context_data_service as _context_data

        return getattr(_context_data, name)
    if name in {
        "BusinessAgentCompileError",
        "CompiledBatchV1",
        "CompiledCandidateV1",
        "_append_business_note",
        "_business_number",
        "_digest",
        "_normalized_crystal_id",
        "_source_message_id",
        "_unique_entry_value",
        "_unique_exact_open_customer_order_delivery",
        "_unique_formal_default",
        "_unique_formal_customer_identity",
        "compile_human_review_edit",
    }:
        from . import business_agent_typed_command_compiler as _typed_compiler

        return getattr(_typed_compiler, name)
    if name in {
        "SemanticCorrectionCompileResult",
        "_merge_correction_source_evidence",
    }:
        from . import business_agent_semantic_correction_service as _semantic_correction

        return getattr(_semantic_correction, name)
    if name in {
        "FORMAL_SALES_WAYBILL_LINK_CONFIDENCES",
        "SALES_CUSTOMER_IDENTITY_BLIND_REGION",
        "SALES_CUSTOMER_IDENTITY_TARGET_KIND",
        "SHARED_OPERATIONAL_SUMMARY_SCOPE",
        "ordered_positive_message_ids",
        "return_reference_tracking_nos",
        "sales_batch_mixed_document_guardrail_hits",
        "sales_entry_document_identities",
        "sales_evidence_scope",
        "sales_explicit_document_graph_is_complete",
        "sales_tracking_nos",
    }:
        from . import sales_evidence_contract as _sales_evidence

        return getattr(_sales_evidence, name)
    if name in {
        "apply_customer_order_context_evidence",
        "customer_order_context_closed_fields",
        "is_same_unique_formal_customer_representation_conflict",
    }:
        from . import trade_semantic_policy_buyer_order as _customer_order_policy

        return getattr(_customer_order_policy, name)
    if name == "normalize_field_path":
        from .business_agent_visual_verifier import normalize_field_path

        return normalize_field_path
    if name == "label_by_module":
        from .business_text_catalog import label_by_module

        return label_by_module
    if name in {
        "MODULE_OWNER_PREVIEW_SCHEMA_VERSION",
        "first_owner_preview_context_value",
        "preview_module_action",
    }:
        from . import module_owner_preview_service as _owner_preview

        return getattr(_owner_preview, name)
    if name in {
        "MAIL_STATUS_LABELS",
        "TECHNICAL_FAILURE_PROCESSING_STATUSES",
        "build_mail_status_projection",
        "build_message_platform_summary_projection",
    }:
        from . import agent_consumer_projection_service as _consumer_projection

        return getattr(_consumer_projection, name)
    if name in {
        "_compact_business_value_zh",
        "_field_label_zh",
        "enrich_review_risk_presentation",
        "project_business_agent_review_v2",
    }:
        from . import business_agent_review_v2_service as _review_v2

        return getattr(_review_v2, name)
    if name in {
        "ReviewSentenceContext",
        "ReviewRulePresentation",
        "field_label_zh",
        "parse_structured_summary",
        "render_owner_lifecycle_observed",
        "render_module_rule_sentences",
        "render_module_rule_presentation",
        "risk_audit_summary",
        "row_subject_zh",
        "clean_chinese_note",
        "FORMAL_MISMATCHES_KEY",
        "formal_mismatch_rows",
        "formal_mismatch_record_texts",
        "formal_mismatch_sentence",
    }:
        from . import review_reason_presentation as _presentation

        return getattr(_presentation, name)
    if name in {
        "ACTIVE_DECISION_STATES",
        "decisions_for_source_object",
        "decisions_for_source_objects",
        "historical_growth_review_reason",
        "historical_visual_verification_conflict_section",
        "historical_wechat_payload_summary",
        "historical_wechat_review_ai_summary",
        "historical_wechat_review_issue_projection",
        "latest_owner_payload",
        "project_current_wechat_review_record",
        "project_historical_wechat_review_record",
        "v3_review_issue_projection",
    }:
        from . import business_agent_history_projection_service as _history

        return getattr(_history, name)
    if name in {
        "WECHAT_REVIEW_CASE_CONTEXT_SCHEMA_VERSION",
        "build_wechat_review_case_context",
    }:
        from . import wechat_review_case_context_service as _review_case_context

        if name == "WECHAT_REVIEW_CASE_CONTEXT_SCHEMA_VERSION":
            return _review_case_context.SCHEMA_VERSION
        return _review_case_context.build_wechat_review_case_context
    if name in {
        "BusinessAgentSourceImageRecheckError",
        "read_source_image_batch",
        "read_source_message_originals",
        "read_source_metadata",
        "recheck_source_image_fact",
        "source_image_recheck_time_limit_seconds",
    }:
        from . import business_agent_source_image_recheck_service as _image_recheck

        return getattr(_image_recheck, name)
    if name in {"WorkItemActionError", "preview_work_item_action", "apply_work_item_action", "run_owner_work_item_action_relay"}:
        from . import work_item_action_service as _work_item_actions

        return getattr(_work_item_actions, name)
    if name in {
        "AnsweredReviewExecutionError",
        "verify_answer_authority",
        "execute_answered_wechat_review",
        "run_answered_wechat_review_transaction",
        "confirmed_distinct_occurrence",
        "answer_case_event_keys",
    }:
        from . import answered_review_execution_service as _answered

        if name == "verify_answer_authority":
            # Public name for the answer-authority check; the Owner keeps its
            # registered implementation symbol.
            return _answered._verify_answer_authority
        return getattr(_answered, name)
    if name in {
        "cloud_duty_desk_worker_loop",
        "cloud_duty_status_file",
        "is_auth_expired_error",
        "is_cloud_duty_desk_enabled",
        "prepare_cloud_duty_sandbox",
        "read_cloud_duty_status",
        "run_cloud_duty_cycle_once",
    }:
        from . import cloud_duty_worker as _cloud_duty

        return getattr(_cloud_duty, name)
    if name in {
        "BusinessAgentCoordinatorTechnicalError",
        "promote_source_cluster_owner_effects",
        "refresh_promotion_presentations_after_commit",
    }:
        from . import business_agent_owner_execution as _owner_execution

        return getattr(_owner_execution, name)
    if name in {
        "_apply_mail_business_agent_review_edit",
        "BusinessAgentManualReviewError",
        "apply_workbench_manual_edit",
        "invalidate_business_agent_review_after_retraction",
        "preview_workbench_manual_edit",
        "review_retraction_decision",
    }:
        from . import business_agent_manual_review as _manual_review

        return getattr(_manual_review, name)
    if name in {
        "BusinessAgentOwnerTechnicalError",
        "MASTER_DATA_AUTO_ALIASES_KEY",
        "_mail_message",
        "_owner_error_risk",
        "_result_has_effect",
        "_result_is_duplicate",
        "_risk",
        "_wechat_message",
    }:
        from . import business_agent_owner as _owner_contract

        return getattr(_owner_contract, name)
    if name in {
        "append_wechat_review_retraction_experience_events",
        "reconcile_wechat_message_after_review_resolution",
        "load_wechat_source_terminal_evidence",
        "SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE",
        "SOURCE_RECALL_REVIEW_REASON_CODE",
        "close_wechat_review_for_source_recall",
        "is_source_recall_review_payload",
        "open_source_recall_review",
        "pending_source_recall_reviews",
        "rescope_pending_source_recall_review",
        "source_recall_review_message_ids",
    }:
        from . import business_agent_wechat_review_experience as _wechat_review_experience

        return getattr(_wechat_review_experience, name)
    if name in {"QUEUED_WECHAT_SOURCE_STATUSES", "reduce_source_terminal_status"}:
        from . import business_agent_terminal_state_service

        return getattr(business_agent_terminal_state_service, name)
    if name in {
        "ReviewRetractionUnsupportedError",
        "live_message_type_decisions",
        "related_message_ids_for_retraction",
        "resolve_retraction_final_type",
        "retract_erpnext_source_message",
        "retract_review_business_effects",
        "retract_review_business_effects_for_all_types",
        "supported_retraction_types",
    }:
        from . import review_retraction_service as _review_retraction

        return getattr(_review_retraction, name)
    if name == "invalidate_decision_v2":
        from . import business_agent_decision_v2_service as _decision_v2

        return getattr(_decision_v2, name)
    if name in {
        "SemanticGroupAgentAdapter",
        "run_group_business_agent_semantic_for_date",
    }:
        from . import business_agent_semantic_group_runtime as _group_runtime

        return getattr(_group_runtime, name)
    if name in _PARSE_FAILURE_NAMES:
        # 读单尝试只留出错的：那条群消息上的【读单出错】评论。
        from . import parse_failure_record as _parse_failure

        return getattr(_parse_failure, name)

    if name == "source_cluster_store":
        # 读单批次存取口（批次记在 ERPNext 读单批次单据上）：别的模块经这个对外入口按来源反查批次、读批次。
        from . import source_cluster_store

        return source_cluster_store
    if name == "read_decision_store":
        # 读单决定存取口（决定记在 ERPNext 读单决定单据上）：别的模块经这个对外入口（或组合能力）只读决定。
        from . import read_decision_store

        return read_decision_store
    if name == "review_todo_store":
        # 待审存取口（一张待审一条 ERPNext 待办）：别的模块经这个对外入口读写待审。
        from . import review_todo_store

        return review_todo_store
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def module_is_enabled() -> bool:
    from backend.architecture.platform_module_public import module_is_enabled as _enabled

    return _enabled(MODULE_ID)


def semantic_sdk_runtime():
    from . import semantic_sdk

    return semantic_sdk


def visual_prompt_source():
    from . import business_agent_visual_verifier
    return business_agent_visual_verifier.__file__


def simple_reader_runtime():
    """简单读法：读法选用（source_executor）、是否用简单读法、没做盲看时的空结果。"""
    from . import simple_reader

    return simple_reader


def execution_budget(seconds: float):
    from .execution import ExecutionBudget, execution_scope

    return execution_scope(ExecutionBudget.start(seconds))


def execution_scope(budget):
    """Lazily re-export the execution scope context manager for customer modules."""

    from .execution import execution_scope as _impl

    return _impl(budget)


def edit_datasets():
    """统一更正入口里本模块管的数据集：各模块共用的阈值配置表。"""

    from backend.modules.platform.evidence.public import EditDatasetContribution

    from .owner_threshold_pack import owner_threshold_edit_dataset
    from .owner_threshold_service import installed_source_modules

    # 没有任何模块登记阈值默认值的企业不列这张表（它的库里也不建）。
    specs = (owner_threshold_edit_dataset(),) if installed_source_modules() else ()
    return EditDatasetContribution(module_id=MODULE_ID, specs=specs)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    """This module's MCP tool ids, read from its own manifest in the Runtime Registry."""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().module_mcp_tool_ids(MODULE_ID)


__all__ = [
    "load_wechat_source_terminal_evidence",
    "reduce_source_terminal_status",
    "QUEUED_WECHAT_SOURCE_STATUSES",
    "build_system_map",
    "check_module_manifest_drift",
    "explain_module_metric",
    "get_module_evidence",
    "get_module_manifest",
    "list_module_anomalies",
    "list_module_manifests",
    "strict_live_readonly_read_apis",
    "erpnext_site_instructions",
    "clear_erpnext_site_instructions_cache",
    "run_erp_read",
    "LINKED_DOCS_METHOD",
    "is_admin_own_session",
    "run_readonly_compute",
    "run_erpnext_readonly_sql",
    "clear_readonly_sql_table_cache",
    "is_readonly_sql_configured",
    "parse_readonly_db_url",
    "validate_readonly_sql",
    "require_business_tool",
    *sorted(_ORIGINAL_SOURCE_READ_NAMES),


    "runtime_module_is_enabled",
    "require_runtime_module_enabled",
    "require_manifest_module_enabled",
    "require_core_business_modules",
    "require_trade_record_module_enabled",
    "get_business_write_owner",
    "list_business_write_owners",
    "summarize_business_write_ownership",
    "validate_business_write_ownership",
    "assemble_agent_host",
    "initialize_agent_host",
    "install_agent_host",
    "installed_agent_host",
    "WECHAT_REVIEW_CASE_CONTEXT_SCHEMA_VERSION",
    "build_wechat_review_case_context",
    "SqlAlchemySourceSession",
    "semantic_runtime_code_version",
    "ExecutionIdentity",
    "InferenceCheckpoint",
    "PreparedBatch",
    "SourceCoverageOutcome",
    "PendingSourceCommit",
    "run_source_lifecycle",
    "SourceClusterClaim",
    "SourceClusterStateError",
    "claim_next_source_cluster_promotion",
    "latest_source_technical_failures",
    "source_cluster_failure_with_retry_policy",
    "supersede_stale_unfinished_source_clusters",
    "GroupAgentRuntimeSpec",
    "AgentRuntimeBinding",
    "AgentRuntimeContribution",
    "agent_runtime_bindings",
    "agent_contracts",
    "compiler_policy_contribution",
    "validate_generic_worker",
    "assemble_agent_runtime_bindings",
    "binding_for_agent",
    "binding_for_group",
    "bindings_in_digest_order",
    "AgentServicesPolicy",
    "AnsweredReviewAction",
    "CompilerPolicy",
    "CompilerPolicyContribution",
    "ContextDataPolicy",
    "DeterministicContextPolicy",
    "OwnerPolicy",
    "SemanticCompilePolicy",
    "SemanticPreparation",
    "TypedCompilePolicy",
    "VisualVerifierPolicy",
    "assemble_compiler_policy",
    "compiler_policy",
    "semantic_preparation",
    "is_semantic_agent_of_kind",
    "label_by_kind",
    "label_list_by_kind",
    "semantic_agent_name_by_kind",
    "semantic_agent_names_by_kind",
    "build_group_agent_runtime_snapshot",
    "build_group_image_chain_snapshot",
    "consume_pending_group_agent_queue_once",
    "run_group_agent_business_date",
    "group_agent_backoff_snapshot",
    "group_agent_consumer_loop",
    "list_pending_group_agent_business_dates",
    "read_duty_desk_consumer_heartbeat",
    "read_job_heartbeats",
    "record_duty_desk_consumer_heartbeat",
    "read_duty_control",
    "write_duty_control",
    "trial_reread",
    "record_group_agent_attempt",
    "stable_json",
    "prepare_agent_image_local_path",
    "prepare_agent_semantic_overview_local_path",
    "BUSINESS_BURST_WINDOW_TEXT_CHARS",
    "SourceManifestV1",
    "build_source_manifest",
    "derive_confirmed_field_evidence",
    "load_source_cluster_experience_evidence",
    "plan_source_windows",
    "source_catalog_from_manifest",
    "resolve_business_agent_semantic_review_cluster",
    "restore_source_cluster_projection",
    "superseded_source_decisions",
    "SemanticGroupAgentAdapter",
    "run_group_business_agent_semantic_for_date",
    "CliproxyAgentError",
    "UNTRUSTED_INPUT_PREAMBLE",
    "build_cliproxy_request_metadata",
    "call_cliproxy_responses",
    "agent_model_routing",
    "agent_activity",
    "agent_effective_route",
    "agent_route_target",
    "_cluster_result_has_decision",
    "_newer_completed_cluster_id",
    "_review_payload",
    "_semantic_review_decision_id",
    "_validated_cluster_members",
    "BusinessAgentSourceRequeueAction",
    "BusinessAgentSourceRequeueOut",
    "queue_business_agent_semantic_message",
    "requeue_business_agent_semantic_cluster",
    "requeue_business_agent_semantic_review",
    "requeue_business_agent_semantic_sources",
    "requeue_review_with_hint",
    "execute_semantic_business_agent_batch",
    "log_business_agent_semantic_fingerprints",
    "append_correction_trace",
    "reused_inference_result",
    "visual_candidate_fingerprints",
    "_append_note",
    "_optional_positive_int",
    "_sf_tracking_note",
    "_sf_waybill_no",
    "_to_date",
    "_to_int",
    "resolve_message_business_date",
    "apply_trade_ledger_result",
    "apply_slice_sales_return_payload",
    "MODULE_OWNER_PREVIEW_SCHEMA_VERSION",
    "preview_module_action",
    "MODULE_ID",
    "module_is_enabled",
    "assemble_agent_contracts",
    "AgentContribution",
    "AgentContracts",
    "AgentRole",
    "AgentRuleEntry",
    "AgentRuleScope",
    "AgentKnowledgeScope",
    "AgentKnowledgeProjection",
    "render_agent_knowledge",
    "with_clarifications",
    "RuleValidationIssue",
    "RuleValidationError",
    "read_agent_knowledge",
    "AgentQueryPolicy",
    "UncertainTaskEffect",
    "ExecutionBudget",
    "ExecutionBudgetError",
    "bounded_request",
    "record_spec",
    "array_schema",
    "strict_object_schema",
    "extend_object_schema",
    "extend_array_item_schema",
    "execution_budget",
    "execution_scope",
    "AgentsToolLoopError",
    "run_agents_tool_loop",
    "sdk_usage_payload",
    "semantic_sdk_runtime",
    "visual_prompt_source",
    "SERVER_ONLY_RECORD_TYPES",
    "list_matching_experiences",
    "experience_order_key",
    "simple_reader_runtime",
    "read_semantic_knowledge",
    "DocumentRoutingReading",
    "DocumentRoutingRule",
    "rebind_bound_results",
    "route_by_counterparty",
    "BLOCK_COUNT_WITH_UNIT_RE",
    "SERVER_CONTEXT_BINDING_ORIGIN",
    "TARGETED_IDENTITY_BLIND_REGION",
    "VISIBLE_NUMBER_TOKEN_RE",
    "append_semantic_root_note",
    "find_semantic_fact",
    "has_image_source",
    "normalized_party_identity",
    "normalized_party_source_text",
    "normalized_source_identifier",
    "party_alias_canonical_map_from_tool_bundle",
    "party_texts_same_formal_party",
    "_coalesce_duplicate_root_notes",
    "_expand_composite_semantic_evidence",
    "_filter_candidate_item_refs",
    "_normalize_semantic_metadata_evidence",
    "_normalize_semantic_tax_rate_units",
    "LEDGER_RESOLUTION_BASES",
    "apply_ledger_visual_identity_resolutions",
    "apply_document_routing",
    "semantic_fact",
    "semantic_observed_value",
    "semantic_collection_values",
    "semantic_text_value",
    "set_semantic_number_fact",
    "set_semantic_text_fact",
    "normalize_field_path",
    "BusinessAgentCompileError",
    "CompiledBatchV1",
    "CompiledCandidateV1",
    "_append_business_note",
    "_business_number",
    "_digest",
    "_normalized_crystal_id",
    "_source_message_id",
    "_unique_entry_value",
    "_unique_exact_open_customer_order_delivery",
    "_unique_formal_default",
    "_unique_formal_customer_identity",
    "FORMAL_SALES_WAYBILL_LINK_CONFIDENCES",
    "SALES_CUSTOMER_IDENTITY_BLIND_REGION",
    "SALES_CUSTOMER_IDENTITY_TARGET_KIND",
    "SHARED_OPERATIONAL_SUMMARY_SCOPE",
    "ordered_positive_message_ids",
    "return_reference_tracking_nos",
    "sales_batch_mixed_document_guardrail_hits",
    "sales_entry_document_identities",
    "sales_evidence_scope",
    "sales_explicit_document_graph_is_complete",
    "sales_tracking_nos",
    "apply_customer_order_context_evidence",
    "customer_order_context_closed_fields",
    "is_same_unique_formal_customer_representation_conflict",
    "BusinessAgentContextToolError",
    "MAX_RESULT_ROWS",
    "_formal_relation_candidates",
    "_master_data_candidates",
    "_owner_match_preview",
    "SemanticInferenceError",
    "SemanticModelConfig",
    "DeterministicContextResult",
    "close_deterministic_business_context",
    "close_visual_deterministic_business_context",
    "merge_deterministic_context_results",
    "exclude_visual_failed_candidates",
    "agent_master_data_domains",
    "CONTEXT_GROUP_ROLES",
    "CONTEXT_TOOLS_VERSION",
    "CONTEXT_TOOL_REQUEST_VERSION",
    "inference_fingerprint",
    "MaterializedSemanticCandidate",
    "SemanticCandidateContractError",
    "REVIEW_ASK_CLASSES",
    "REVIEW_RISK_DEFINITIONS",
    "REVIEW_VERSION",
    "runtime_fingerprint",
    "SEMANTIC_RUNTIME_VERSION",
    "review_ask_class",
    "context_tool_schema_for_agent",
    "evidence_field_path",
    "get_runtime_record_spec",
    "SemanticCandidateFailure",
    "compile_semantic_candidate_payload",
    "invalidate_decision_v2",
    "ReviewRetractionUnsupportedError",
    "live_message_type_decisions",
    "related_message_ids_for_retraction",
    "resolve_retraction_final_type",
    "retract_erpnext_source_message",
    "retract_review_business_effects",
    "retract_review_business_effects_for_all_types",
    "supported_retraction_types",
    "MAIL_STATUS_LABELS",
    "TECHNICAL_FAILURE_PROCESSING_STATUSES",
    "build_mail_status_projection",
    "build_message_platform_summary_projection",
    "_compact_business_value_zh",
    "_field_label_zh",
    "enrich_review_risk_presentation",
    "project_business_agent_review_v2",
    "ReviewSentenceContext",
    "ReviewRulePresentation",
    "field_label_zh",
    "parse_structured_summary",
    "render_owner_lifecycle_observed",
    "render_module_rule_sentences",
    "render_module_rule_presentation",
    "risk_audit_summary",
    "row_subject_zh",
    "FORMAL_MISMATCHES_KEY",
    "formal_mismatch_rows",
    "formal_mismatch_record_texts",
    "formal_mismatch_sentence",
    "ACTIVE_DECISION_STATES",
    "decisions_for_source_object",
    "decisions_for_source_objects",
    "historical_growth_review_reason",
    "historical_visual_verification_conflict_section",
    "historical_wechat_payload_summary",
    "historical_wechat_review_ai_summary",
    "historical_wechat_review_issue_projection",
    "latest_owner_payload",
    "project_current_wechat_review_record",
    "project_historical_wechat_review_record",
    "v3_review_issue_projection",
    "_apply_mail_business_agent_review_edit",
    "BusinessAgentManualReviewError",
    "apply_workbench_manual_edit",
    "invalidate_business_agent_review_after_retraction",
    "preview_workbench_manual_edit",
    "review_retraction_decision",
    "append_wechat_review_retraction_experience_events",
    "reconcile_wechat_message_after_review_resolution",
    "promote_source_cluster_owner_effects",
    "refresh_promotion_presentations_after_commit",
    "BusinessAgentCoordinatorTechnicalError",
    "BusinessAgentSourceImageRecheckError",
    "read_source_image_batch",
    "read_source_message_originals",
    "read_source_metadata",
    "recheck_source_image_fact",
    "source_image_recheck_time_limit_seconds",
    "AnsweredReviewExecutionError",
    "verify_answer_authority",
    "execute_answered_wechat_review",
    "run_answered_wechat_review_transaction",
    "BusinessAgentOwnerTechnicalError",
    "MASTER_DATA_AUTO_ALIASES_KEY",
    "_mail_message",
    "_owner_error_risk",
    "_result_has_effect",
    "_result_is_duplicate",
    "_risk",
    "_wechat_message",
]


# Read-only symbols resolvable through "platform.agent_runtime.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()


__all__.extend(["RuntimeRecordSpec", "ReviewPartitionContract", "ledger_from_formal_context", "resolve_ledger_crystal_id",
                "finalize_merged_candidate", "has_repeat_intent",
                "merge_pending_fact_commands", "pending_fact_row_alignment",
        "semantic_processor_input_observation",
        "processor_ledger_observations",
                "bound_relation_results", "bound_relation_rows", "compact_identifier",
                "row_awaits_shipment", "select_relation_rows", "check_model_linked_record"])

__all__.extend([
    "SourcePartV1", "DECISION_VERSION", "decision_row_payload", "execute_prepared_decision_owner", "read_prepared_decision",
    "ExecutionAuthorization", "OwnerPlan", "OwnerEffect", "VerifiedReadback", "clean_chinese_note",
    "schedule_review_explanation_backfill",
    "compile_human_review_edit", "SemanticCorrectionCompileResult", "_merge_correction_source_evidence",
])

__all__.extend(["confirmed_distinct_occurrence", "answer_case_event_keys"])
__all__.extend(["SourceTimeRule", "source_time_for", "apply_message_time", "is_message_time_field"])
__all__.extend([
    "FieldDefaultRule", "field_default_for", "ReportHeaderScope", "ReportQuantityRule",
    "fill_report_field", "report_scope_risks", "report_scope_renderer", "unproven_report_values",
])
__all__.extend([
    "SOURCE_RECALL_CLUSTER_REVIEW_REASON_CODE", "SOURCE_RECALL_REVIEW_REASON_CODE",
    "close_wechat_review_for_source_recall", "is_source_recall_review_payload", "open_source_recall_review",
    "pending_source_recall_reviews", "rescope_pending_source_recall_review", "source_recall_review_message_ids",
])
__all__.extend(["WorkItemActionError", "apply_work_item_action", "preview_work_item_action", "run_owner_work_item_action_relay"])

__all__.append("first_owner_preview_context_value")
__all__.extend(["context_evidence_source_ref", "context_fact_value", "context_query_payload"])

__all__.append("label_by_module")

__all__.extend([*sorted(_OWNER_THRESHOLD_SERVICE_NAMES), *sorted(_OWNER_THRESHOLD_PACK_NAMES), "edit_datasets"])

_PARSE_FAILURE_NAMES = frozenset({
    "ParseAttempt", "open_wechat_read_failures", "record_parse_failure", "record_parse_failures",
})
__all__.extend(sorted(_PARSE_FAILURE_NAMES))
__all__.extend([
    "cloud_duty_desk_worker_loop",
    "cloud_duty_status_file",
    "is_auth_expired_error",
    "is_cloud_duty_desk_enabled",
    "prepare_cloud_duty_sandbox",
    "read_cloud_duty_status",
    "run_cloud_duty_cycle_once",
])
__all__.append("source_cluster_store")
__all__.append("read_decision_store")
__all__.append("review_todo_store")

def attention_policy_contribution():
    """本模块在关注链上登记的东西（``attention.policy.platform.agent_runtime``）。"""
    from .attention_policy import attention_policy_contribution as provide

    return provide()


__all__.append("attention_policy_contribution")


# 仅在通用档案声明这三个提供项。其它组合继续由自身的已启用模块装配。
def agent_contracts(*, identifier_grammar):
    from .agent_runtime_bindings import GENERIC_READER
    return AgentContribution(module_id=MODULE_ID, roles=(AgentRole(
        agent_name=GENERIC_READER, purpose="核对原始材料和来源", source_contract="wechat",
        master_data_domains=(), simple_reader_source_references=True,
        simple_reader_rules_zh="只核对来源与明确给出的正式对象，缺少依据留待核实。不执行记账。",
    ),))


def agent_runtime_bindings():
    from .agent_runtime_bindings import generic_reader_binding, AgentRuntimeContribution
    return AgentRuntimeContribution(module_id=MODULE_ID, bindings=(generic_reader_binding(),))


def compiler_policy_contribution():
    from .compiler_policy import generic_compiler_policy
    return generic_compiler_policy(MODULE_ID)


def _generic_model_channel_ready(agent_id: str | None = None) -> bool:
    from backend.config import settings
    from . import agent_model_routing as routing

    if agent_id and agent_id in routing.AGENT_ROUTE_BY_ID:
        primary = routing.effective_route(agent_id)["primary_model"]
        if primary and routing.channel_configured(routing.channel_of(primary)):
            return True
    if settings.agent_model and routing.channel_configured(routing.channel_of(settings.agent_model)):
        return True
    return any(routing.channel_configured(ch.channel_id) for ch in routing.CHANNELS)


def validate_generic_worker(role: str) -> None:
    """登记仅供发现。启动前核对该工种所需的公司、独立身份和已配通的模型通道。"""
    from backend.config import settings

    if not all((settings.erpnext_base_url, settings.erpnext_site, settings.erpnext_company)):
        raise ValueError("请先绑定账本站点和公司")
    if role == "health" and settings.erpnext_api_token:
        return
    from .original_source_read import source_message_store
    intake = sorted(source_message_store().intake_sources())
    if role == "channel_intake":
        # 只收件、不调模型：只需限权收件身份就绪；零启用渠道时静默休眠待命，等待连接器中心热开启。
        if not (settings.erpnext_ingress_api_token and settings.erpnext_ingress_user):
            raise ValueError("待启用收件，请先绑定收件身份")
        return
    if role == "collector":
        if not (settings.erpnext_ingress_api_token and settings.erpnext_ingress_user and settings.group_list):
            raise ValueError("待启用收件，请先绑定内部群来源和收件身份")
        return
    if role == "cloud_duty_desk":
        if not (settings.cloud_duty_desk_enabled and settings.duty_desk_track == "agno_api"
                and settings.erpnext_duty_task_api_token and settings.erpnext_duty_task_user
                and not settings.erpnext_api_token):
            raise ValueError("待启用值班，请配置限权任务身份及接口通道（不得挂载主写账钥匙）")
        if not _generic_model_channel_ready("duty-desk"):
            raise ValueError("请先为值班台配通至少一条可用模型通道")
        return
    if role == "generic_reader":
        has_source = bool(settings.group_list or intake)
        tokens = [t for t in (settings.erpnext_reader_agent_api_token, settings.erpnext_ingress_api_token,
                              settings.erpnext_duty_task_api_token) if t]
        distinct_keys = len({t.partition(":")[0] for t in tokens}) == len(tokens)
        distinct_task_user = (not settings.erpnext_duty_task_user
                              or settings.erpnext_duty_task_user != settings.erpnext_ingress_user)
        if not (has_source and settings.erpnext_ingress_api_token and settings.erpnext_ingress_user
                and settings.erpnext_reader_agent_api_token and distinct_keys and distinct_task_user):
            raise ValueError("待启用读单，请先绑定收件身份与只读查账身份")
        if not _generic_model_channel_ready("generic_reader"):
            raise ValueError("请先为读单员配通至少一条可用模型通道")
        return
    raise ValueError("当前组合不具备该工种的运行条件")


def compile_movement(payload, *, receipt):
    from .compiler_policy import compile_movement as compile_record
    return compile_record(payload, receipt=receipt)


def generic_reader_ready():
    from backend.config import settings
    if not settings.generic_runtime or not settings.erpnext_reader_agent_api_token:
        return False
    try:
        validate_generic_worker("generic_reader")
        return True
    except ValueError:
        return False


__all__.extend(["generic_reader_ready", "compile_movement"])
