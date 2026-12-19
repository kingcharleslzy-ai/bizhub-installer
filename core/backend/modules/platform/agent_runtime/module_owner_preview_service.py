"""Owner preview and business-agent semantic-contract preview for module actions.

Moved verbatim out of ``backend/kernel/rule_governance/module_manifest_service.py``: this family
is the only part of the module-manifest service that depends on the
``platform.agent_runtime`` semantic runtime registry, so it lives with that Owner.
"""

from __future__ import annotations

from typing import Any

from jsonschema import Draft202012Validator

from .business_agent_registry import (
    runtime_fingerprint,
    get_runtime_record_spec,
)
from .business_text_catalog import (
    label_by_module,
    module_ids_by_kind,
    semantic_agent_name_by_kind,
)
from backend.kernel.rule_governance.public import (
    BUSINESS_WRITE_MODE,
    ModuleManifestError,
    _build_action_guidance,
    _copy,
)
from backend.modules.platform.agent_runtime.public import get_module_manifest


MODULE_OWNER_PREVIEW_SCHEMA_VERSION = "module_owner_preview.v1"


def _candidate_record_from_action(action: dict[str, Any]) -> dict[str, Any]:
    for key in ("candidate_record", "record", "agent_record"):
        value = action.get(key)
        if isinstance(value, dict):
            return dict(value)
    payload = action.get("record_payload") if isinstance(action.get("record_payload"), dict) else {}
    if payload:
        return {"record_payload": dict(payload)}
    return {}


def _owner_preview_context_sources(action: dict[str, Any]) -> list[dict[str, Any]]:
    record = _candidate_record_from_action(action)
    sources: list[dict[str, Any]] = []
    for source in (
        record.get("record_payload") if isinstance(record.get("record_payload"), dict) else None,
        record.get("payload") if isinstance(record.get("payload"), dict) else None,
        action.get("record_payload") if isinstance(action.get("record_payload"), dict) else None,
        action.get("payload") if isinstance(action.get("payload"), dict) else None,
        record,
        action,
    ):
        if isinstance(source, dict) and source not in sources:
            sources.append(source)
    return sources


def first_owner_preview_context_value(action: dict[str, Any], *keys: str) -> Any:
    for source in _owner_preview_context_sources(action):
        for key in keys:
            value = source.get(key)
            if value not in (None, "", []):
                return value
    return None


def _fact_path_values(
    value: Any,
    path: str,
) -> list[Any]:
    current = [value]
    for raw_part in path.split("."):
        is_array = raw_part.endswith("[]")
        key = raw_part[:-2] if is_array else raw_part
        selected: list[Any] = []
        for item in current:
            if not isinstance(item, dict) or key not in item:
                continue
            child = item[key]
            if is_array:
                if isinstance(child, list):
                    selected.extend(child)
            else:
                selected.append(child)
        current = selected
    return current


def _partial_strict_schema(value: Any) -> Any:
    if isinstance(value, list):
        return [_partial_strict_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    output = {
        key: _partial_strict_schema(item)
        for key, item in value.items()
    }
    if output.get("type") == "object":
        output["required"] = []
    return output


def _run_business_agent_semantic_contract_preview(
    *,
    module_id: str,
    record_type: str,
    action: dict[str, Any],
) -> dict[str, Any]:
    record = _candidate_record_from_action(action)
    record_payload = (
        record.get("record_payload")
        if isinstance(record.get("record_payload"), dict)
        else action.get("record_payload")
        if isinstance(action.get("record_payload"), dict)
        else {}
    )
    if not record_payload and isinstance(record.get("payload"), dict):
        record_payload = record["payload"]
    spec = get_runtime_record_spec(record_type)
    if spec is None:
        return {
            "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
            "status": "owner_preview_missing",
            "preview_executed": False,
            "record_type": record_type,
            "missing_requirements": ["registered_semantic_record_type"],
            "business_fact_write_enabled": False,
            "direct_mcp_sql_writer_enabled": False,
            "write_performed": False,
        }
    schema_errors = sorted(
        error.message
        for error in Draft202012Validator(
            _partial_strict_schema(spec.facts_schema)
        ).iter_errors(record_payload)
    )
    missing_fields = [
        path
        for path in spec.required_fact_paths
        if not any(
            value not in (None, "", [])
            for value in _fact_path_values(record_payload, path)
        )
    ]
    missing_context = [
        {
            "field": field,
            "reason": "required_typed_business_fact_missing",
        }
        for field in missing_fields
    ]
    missing_context.extend(
        {
            "field": "facts",
            "reason": f"strict_schema:{message}",
        }
        for message in schema_errors
    )
    return {
        "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
        "status": (
            "missing_context"
            if missing_context
            else "typed_contract_preview"
        ),
        "preview_executed": True,
        "adapter": (
            "backend/modules/platform/agent_runtime/business_agent_registry.py:"
            "get_runtime_record_spec"
        ),
        "authorization_owner": (
            "backend/modules/platform/agent_runtime/business_agent_owner.py:"
            "preview_owner_command"
        ),
        "record_type": record_type,
        "owner_decision": (
            "missing_business_facts"
            if missing_context
            else "typed_contract_valid_owner_preview_required"
        ),
        "missing_context": missing_context,
        "owner_reasons": [
            "typed_owner_facts_schema",
            "single_runtime_registry",
            "real_owner_preview_requires_source_and_database",
        ],
        "applied_checks": [
            "business_agent_semantic_registry_registration",
            "typed_owner_facts_schema",
            "required_business_fact_paths",
        ],
        "runtime_fingerprint": runtime_fingerprint(),
        "execution_enabled": False,
        "business_fact_write_enabled": False,
        "direct_mcp_sql_writer_enabled": False,
        "write_performed": False,
        "note": (
            "This is a schema-only read-only preview. A real preview must "
            "compile source-bound semantic candidates and call the formal Owner."
        ),
    }


def _run_mail_owner_preview(
    *,
    record_type: str,
    action: dict[str, Any],
) -> dict[str, Any]:
    from .business_agent_registry import get_runtime_record_spec

    candidate = _candidate_record_from_action(action)
    requested_type = str(
        candidate.get("record_type")
        or candidate.get("decision_type")
        or action.get("decision_type")
        or ""
    ).strip()
    spec = (
        get_runtime_record_spec(
            requested_type,
            agent_name=semantic_agent_name_by_kind("mail"),
        )
        if requested_type
        else None
    )
    missing_context = []
    if not (
        action.get("message_id")
        or candidate.get("message_id")
        or candidate.get("mail_message_id")
    ):
        missing_context.append(
            {
                "field": "message_id",
                "reason": "Mail semantic Owner preview requires one existing message id.",
            }
        )
    if spec is None:
        missing_context.append(
            {
                "field": "record_type",
                "reason": "Use one Mail record type registered by business_agent_semantic_runtime.v1.",
            }
        )
    owner_dry_run = {
        "schema_version": "business_agent_owner_preview_request.semantic.v1",
        "record_type": requested_type or None,
        "owner": spec.owner if spec is not None else None,
        "effect": spec.effect if spec is not None else None,
        "missing_context": missing_context,
        "execution_enabled": False,
        "write_performed": False,
    }
    return {
        "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
        "status": (
            "missing_context"
            if missing_context
            else "typed_contract_preview"
        ),
        "preview_executed": True,
        "adapter": "backend/modules/platform/agent_runtime/business_agent_owner.py:preview_owner_command",
        "record_type": record_type,
        "owner_decision": (
            "blocked_missing_context"
            if missing_context
            else "typed_owner_preview_required"
        ),
        "owner_reasons": ["missing_context"] if missing_context else ["mail_workbench_owner_dry_run_ready"],
        "candidate_actions": [],
        "impact_tables": [],
        "evidence": [],
        "missing_context": missing_context,
        "human_action_required": False,
        "formal_apply_owner": "backend/modules/platform/agent_runtime/business_agent_semantic_coordinator.py:execute_semantic_business_agent_batch",
        "readback_paths": ["/api/v2/document/Communication"],
        "owner_dry_run": owner_dry_run,
        "execution_enabled": False,
        "business_fact_write_enabled": False,
        "direct_mcp_sql_writer_enabled": False,
        "write_performed": False,
        "note": (
            "This is a typed request preview only; the real semantic Owner "
            "preview requires the source-bound compiled command and database."
        ),
    }


def _build_owner_preview(
    *,
    manifest: dict[str, Any],
    action: dict[str, Any],
    wants_business_write: bool,
    record_type: str,
    known_record_type: bool,
    writer_refs: list[dict[str, Any]],
    matching_writer_refs: list[dict[str, Any]],
) -> dict[str, Any]:
    active_writer_refs = matching_writer_refs or writer_refs
    manifest_module_id = str(manifest["module_id"])
    if not wants_business_write:
        return {
            "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
            "status": "read_or_explain_only",
            "preview_executed": False,
            "missing_requirements": [],
            "missing_owner_previews": [],
            "business_fact_write_enabled": False,
            "direct_mcp_sql_writer_enabled": False,
        }
    if record_type and not known_record_type:
        return {
            "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
            "status": "owner_preview_missing",
            "preview_executed": False,
            "missing_requirements": ["known_record_type"],
            "missing_owner_previews": [
                {
                    "record_type": record_type,
                    "reason": "record_type is not owned by this module manifest",
                    "expected_record_types": manifest.get("record_types") or [],
                }
            ],
            "business_fact_write_enabled": False,
            "direct_mcp_sql_writer_enabled": False,
        }
    if not record_type:
        return {
            "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
            "status": "delegate_to_existing_owner_required",
            "preview_executed": False,
            "missing_requirements": ["record_type"],
            "missing_owner_previews": [],
            "business_fact_write_enabled": False,
            "direct_mcp_sql_writer_enabled": False,
        }
    if (
        manifest_module_id in module_ids_by_kind("mail")
        and record_type == label_by_module(manifest_module_id, "mail_review_record_type")
    ):
        return _run_mail_owner_preview(record_type=record_type, action=action)
    owner_writer_ref = (matching_writer_refs or [{}])[0]
    canonical_writer = str(owner_writer_ref.get("canonical_writer") or "")
    from .agent_host import installed_agent_host

    registry = installed_agent_host().registry
    capability = f"module.action_preview.{manifest_module_id}"
    if any(capability in (module.get("capabilities") or {}).get("provides", [])
           for module in registry.payload.get("modules", [])):
        preview = registry.resolve_capability(capability, "preview_module_action")
        result = preview(record_type=record_type, action=action, formal_apply_owner=canonical_writer)
        if result is not None:
            incomplete = [
                name
                for name, check in (result.get("readonly_db_checks") or {}).items()
                if check.get("status") in {"error", "unavailable"}
                or check.get("executed") is False
                or any(key.endswith("_reason") for key in check)
            ]
            if incomplete and not result.get("missing_context"):
                result = {
                    **result,
                    "status": "owner_preview_unavailable",
                    "owner_decision": "readback_unavailable",
                    "owner_reasons": ["owner_readback_failed_or_incomplete"],
                    "readback_incomplete": incomplete,
                }
            return result
    registered_semantic = get_runtime_record_spec(record_type)
    if registered_semantic is not None:
        candidate = _candidate_record_from_action(action)
        if candidate:
            return _run_business_agent_semantic_contract_preview(
                module_id=manifest["module_id"],
                record_type=record_type,
                action=action,
            )
        return {
            "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
            "status": "delegate_to_existing_owner_required",
            "preview_executed": False,
            "available_owner_preview": registered_semantic.owner_preview,
            "authorization_owner": registered_semantic.owner_writer,
            "runtime_fingerprint": runtime_fingerprint(),
            "missing_requirements": [
                "source-bound business_agent_semantic_candidate.v1"
            ],
            "missing_owner_previews": [],
            "business_fact_write_enabled": False,
            "direct_mcp_sql_writer_enabled": False,
            "write_performed": False,
        }
    if active_writer_refs:
        return {
            "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
            "status": "delegate_to_existing_owner_required",
            "preview_executed": False,
            "available_owner_preview": None,
            "missing_requirements": [
                "canonical owner-specific preview input"
            ],
            "missing_owner_previews": [],
            "business_fact_write_enabled": False,
            "direct_mcp_sql_writer_enabled": False,
            "write_performed": False,
        }
    return {
        "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
        "status": "owner_preview_missing",
        "preview_executed": False,
        "missing_requirements": ["registered_owner_preview_adapter"],
        "missing_owner_previews": [
            {
                "record_type": str(item.get("record_type") or record_type),
                "canonical_writer": item.get("canonical_writer") or "",
                "allowed_review_entrypoint": item.get("allowed_review_entrypoint") or "",
                "reason": "No callable dry-run/preview adapter is registered for this owner in module_preview_action.",
            }
            for item in active_writer_refs
        ]
        or [
            {
                "record_type": record_type,
                "canonical_writer": "",
                "allowed_review_entrypoint": "",
                "reason": "No writer_ref or owner preview adapter is declared.",
            }
        ],
        "business_fact_write_enabled": False,
        "direct_mcp_sql_writer_enabled": False,
    }


def preview_module_action(module_id: str, action: dict[str, Any]) -> dict[str, Any]:
    manifest = get_module_manifest(module_id)
    if not isinstance(action, dict) or not action:
        raise ModuleManifestError("missing_action", "action object is required")
    action_type = str(action.get("type") or action.get("action_type") or "unspecified")
    record_type = str(action.get("record_type") or "").strip()
    wants_business_write = bool(record_type) or any(token in action_type.lower() for token in ("apply", "write", "import", "approve"))
    owner_candidates = list(manifest["business_writers"])
    writer_refs = list(manifest.get("writer_refs") or [])
    matching_writer_refs = [item for item in writer_refs if record_type and item.get("record_type") == record_type]
    known_record_type = record_type in set(manifest["record_types"]) if record_type else False
    owner_preview = _build_owner_preview(
        manifest=manifest,
        action=action,
        wants_business_write=wants_business_write,
        record_type=record_type,
        known_record_type=known_record_type,
        writer_refs=writer_refs,
        matching_writer_refs=matching_writer_refs,
    )
    decision = owner_preview["status"]
    formal_readbacks = list(manifest["read_apis"][:3])
    if not formal_readbacks:
        formal_readbacks = ["platform_get_module_manifest"]
    business_tables = sorted(
        {
            str(table)
            for item in (matching_writer_refs or writer_refs)
            for table in (item.get("business_fact_tables") or [])
            if table
        }
    )
    from .agent_host import installed_agent_host

    action_guidance = _build_action_guidance(
        registry=installed_agent_host().registry,
        manifest=manifest,
        action_id=f"{manifest['module_id']}:{action_type}" + (f":{record_type}" if record_type else ""),
        intent=action_type,
        action_mode="business_owner_preview" if wants_business_write else "read_or_explain",
        wants_business_write=wants_business_write,
        record_type=record_type,
        known_record_type=known_record_type if record_type else None,
        writer_refs=matching_writer_refs or writer_refs,
        owner_preview=owner_preview,
        formal_readbacks=formal_readbacks,
    )

    return {
        "schema_version": "module_action_preview.v1",
        "module_id": manifest["module_id"],
        "display_name": manifest["display_name"],
        "action": _copy(action),
        "decision": decision,
        "execution_enabled": False,
        "business_fact_write_enabled": False,
        "direct_mcp_sql_writer_enabled": False,
        "known_record_type": known_record_type,
        "owner_candidates": owner_candidates,
        "writer_refs": matching_writer_refs or writer_refs,
        "owner_preview_status": owner_preview.get("status"),
        "owner_preview": owner_preview,
        "real_owner_preview": owner_preview if owner_preview.get("status") == "real_owner_preview" else {},
        "owner_preview_missing": owner_preview.get("missing_owner_previews") or [],
        "missing_context": owner_preview.get("missing_context") or [],
        "action_guidance": action_guidance,
        "impact_scope": {
            "routes": manifest["routes"],
            "read_apis": manifest["read_apis"],
            "record_type": record_type,
            "business_fact_tables": business_tables,
            "evidence_refs": [item["ref"] for item in manifest["evidence_refs"][:5]],
            "attention_sources": manifest["attention_sources"],
        },
        "action_plan": [
            {
                "step": "read_current_state",
                "method": "formal_api_or_readonly_sql",
                "entrypoints": formal_readbacks,
            },
            {
                "step": "preview_existing_owner_gate",
                "method": "module owner / backend gate / review / apply preview",
                "writer_refs": matching_writer_refs or writer_refs,
            },
            {
                "step": "apply_only_if_authorized",
                "method": "delegate_to_existing_writer_gate",
                "enabled_in_this_preview": False,
            },
            {
                "step": "formal_readback",
                "method": "read module API/DB evidence after owner action",
                "entrypoints": formal_readbacks,
            },
            {
                "step": "action_log",
                "method": "record audited result / rollback note in Resident AI action log when an action is executed",
            },
        ],
        "required_writer_gate": {
            "mode": BUSINESS_WRITE_MODE if wants_business_write else "not_required_for_read_only_action",
            "delegate_only": True,
            "direct_sql_writer_forbidden": True,
            "matching_record_type": known_record_type,
            "writer_refs": matching_writer_refs or writer_refs,
        },
        "verification_method": {
            "formal_readback": formal_readbacks,
            "evidence_tool": "module_get_evidence",
            "health_or_attention_readback": ["/api/dashboard/control-room", "/api/ops/external-sync/status"],
        },
        "rollback": {
            "mode": "existing_owner_correction_or_manual_review",
            "direct_sql_rollback_generated": False,
            "notes": "Rollback must use the module owner's existing correction/review path with a before/after readback. MCP must not emit direct SQL writer or rollback SQL.",
        },
        "required_protocol": [
            "read current state from formal API or read-only SQLite",
            "preview with module owner / existing backend gate",
            "apply only through existing owner when explicitly authorized",
            "read back formal API/DB evidence",
            "write action log / rollback note when action is executed",
        ],
        "allowed_next_tools": (
            ["agent_get_business_write_ownership", "agent_run_company_tool"]
            if wants_business_write
            else ["platform_get_module_manifest", "module_explain_metric", "module_get_evidence"]
        ),
        "note": (
            "Preview only. Checks ran without apply/write; business_agent_semantic_runtime.v1 registered Owner remains the authorization boundary."
            if owner_preview.get("status") == "real_owner_preview"
            else "Preview only. No command, SQL, runner, apply, or live fetch was executed."
        ),
    }
