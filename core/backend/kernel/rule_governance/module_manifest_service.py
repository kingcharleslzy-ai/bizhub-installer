from __future__ import annotations

import os
import re
import sqlite3
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Literal, Mapping

from backend.config import settings
from backend.kernel.profile_registry import RuntimeRegistry, digest_json
from backend.kernel.runtime.public import (
    BusinessWriteOwnership,
    REVIEW_ONLY_ENTRYPOINT,
    assemble_business_write_ownership,
    get_business_write_owner,
)
from backend.kernel.runtime.public import resolve_runtime_path, stable_runtime_data_root


MODULE_MANIFEST_SCHEMA_VERSION = "module_manifest.v1"
MODULE_SYSTEM_MAP_SCHEMA_VERSION = "bizhub-system-map.v1"
MODULE_EVIDENCE_REF_SCHEMA_VERSION = "module_evidence_ref.v1"
MODULE_ACTION_SCHEMA_VERSION = "module_action.v1"
MODULE_MANIFEST_DRIFT_SCHEMA_VERSION = "module_manifest_drift.v1"
MODULE_EVIDENCE_READBACK_PLAN_SCHEMA_VERSION = "module_evidence_readback_plan.v1"
MODULE_BOUNDED_READBACK_PREVIEW_SCHEMA_VERSION = "module_evidence_bounded_readback_preview.v1"
MODULE_ACTION_GUIDANCE_SCHEMA_VERSION = "module_action_guidance.v1"

MODULE_STANDARD_TOOLS = (
    "platform_list_modules",
    "platform_get_module_manifest",
    "platform_get_system_map",
    "module_explain_metric",
    "module_get_evidence",
    "module_list_anomalies",
    "module_preview_action",
)

BUSINESS_WRITE_MODE = "delegate_to_existing_backend_gate_single_writer"
PURE_READ_API_EFFECT = "pure_read"
REPO_ROOT = Path(__file__).resolve().parents[3]
MAX_BOUNDED_PREVIEW_TABLES = 3
MAX_BOUNDED_PREVIEW_ROWS = 5
MAX_BOUNDED_PREVIEW_FIELDS = 8
MAX_BOUNDED_TEXT_CHARS = 120
MAX_ACTION_GUIDANCE_TESTS = 8

_SQL_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SENSITIVE_FIELD_TOKENS = (
    "password",
    "passwd",
    "token",
    "secret",
    "cookie",
    "authorization",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "body_html",
    "body_text",
    "content",
)
_PROTECTED_SAMPLE_FIELD_TOKENS = ("path", "sha", "content", "body", "html")

SUPPORTED_EVIDENCE_TYPES = (
    "wechat_message",
    "mail_message",
    "attachment",
    "image",
    "runner_artifact",
    "business_record",
    "health_snapshot",
    "workflow_run",
)

_EVIDENCE_PROTOCOLS: dict[str, dict[str, Any]] = {
    "wechat_message": {
        "owner": "backend/modules/platform/source_ingress/wechat_workbench_service.py",
        "read_api": "/api/v2/document/Communication",
        "tables": ("wechat_messages", "wechat_parse_reviews", "wechat_parse_tasks"),
        "fields": ("id", "group_name", "sender", "msg_type", "content", "image_paths_json", "parse_status"),
        "access_method": "authenticated_api_or_erpnext_readonly_read",
    },
    # Owner-module evidence types (mail_message, attachment) are contributed by
    # the owner module manifest ``evidence_protocol`` section and merged in
    # ``evidence_protocols`` below; this catalog keeps only the
    # platform-inherent protocols.
    "image": {
        "owner": "backend/routers/wechat.py",
        "read_api": "/api/wechat/messages/{message_id}/image",
        "tables": ("wechat_messages",),
        "fields": ("id", "msg_type", "image_paths_json", "parse_status"),
        "access_method": "authenticated_api; keep original image behind existing media auth",
    },
    "runner_artifact": {
        "owner": "existing agent/script runner owner",
        "read_api": "runner output summary or registered artifact path",
        "tables": ("workflow_artifacts", "mail_agent_runs", "resident_ai_action_logs"),
        "fields": ("artifact_ref", "summary_json", "status", "error", "created_at"),
        "access_method": "read-only artifact pointer; do not execute runner",
    },
    "business_record": {
        "owner": "module owner / existing backend read API",
        "read_api": "module read_api",
        "tables": (),
        "fields": ("id", "business_date", "status", "source_message_id"),
        "access_method": "formal read API or ERPNext readonly read tools (erpnext MCP)",
    },
    "health_snapshot": {
        "owner": "backend/modules/platform/operations/ops_health_contract.py",
        "read_api": "/api/ops/external-sync/status or scripts/check_tencent_live_runtime_health.py --json",
        "tables": (),
        "fields": ("overall_status", "alerts", "checks", "module_digests", "generated_at"),
        "access_method": "read-only health API/script output",
    },
    "workflow_run": {
        "owner": "backend/modules/platform/workflow/workflow_readonly_runner.py",
        "read_api": "workflow ledger readback",
        "tables": ("workflow_runs", "workflow_steps", "workflow_artifacts", "workflow_business_links"),
        "fields": ("workflow_id", "status", "environment", "commit_short", "output_summary_json"),
        "access_method": "ERPNext readonly read of BizHub Workflow Run / Step / Artifact",
    },
}


def _evidence_protocols(*, registry: RuntimeRegistry) -> dict[str, dict[str, Any]]:
    """The effective evidence protocol catalog: platform-inherent protocols
    merged with the ``evidence_protocol`` contributions every enabled owner
    module declares in its Runtime Registry manifest."""

    merged = {name: _copy(protocol) for name, protocol in _EVIDENCE_PROTOCOLS.items()}
    for manifest in _runtime_manifests(registry=registry):
        contributions = manifest.get("evidence_protocol")
        if not isinstance(contributions, dict):
            continue
        for name, protocol in contributions.items():
            if isinstance(protocol, dict):
                merged[str(name)] = _copy(protocol)
    return merged


class ModuleManifestError(ValueError):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _writer_refs(record_types: tuple[str, ...], business_writers: tuple[str, ...], *, catalog: BusinessWriteOwnership) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    fallback_writers = list(business_writers)
    for record_type in record_types:
        owner = get_business_write_owner(record_type, catalog=catalog)
        if owner is None:
            rows.append(
                {
                    "record_type": record_type,
                    "known_to_ownership_registry": False,
                    "canonical_writer": fallback_writers[0] if fallback_writers else "",
                    "allowed_auto_entrypoints": [],
                    "allowed_review_entrypoint": REVIEW_ONLY_ENTRYPOINT,
                    "business_fact_tables": [],
                    "mode": BUSINESS_WRITE_MODE,
                    "direct_mcp_sql_writer_enabled": False,
                }
            )
            continue
        item = owner.to_dict()
        item["known_to_ownership_registry"] = True
        item["mode"] = BUSINESS_WRITE_MODE
        item["direct_mcp_sql_writer_enabled"] = False
        rows.append(item)
    if not rows and fallback_writers:
        rows.append(
            {
                "record_type": "",
                "known_to_ownership_registry": False,
                "canonical_writer": fallback_writers[0],
                "allowed_auto_entrypoints": [],
                "allowed_review_entrypoint": REVIEW_ONLY_ENTRYPOINT,
                "business_fact_tables": [],
                "mode": BUSINESS_WRITE_MODE,
                "direct_mcp_sql_writer_enabled": False,
            }
        )
    return rows


def _compact_writer_refs(writer_refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in writer_refs:
        rows.append(
            {
                "record_type": item.get("record_type") or "",
                "canonical_writer": item.get("canonical_writer") or "",
                "allowed_review_entrypoint": item.get("allowed_review_entrypoint") or "",
                "allowed_auto_entrypoints": list((item.get("allowed_auto_entrypoints") or [])[:3]),
                "business_fact_tables": list((item.get("business_fact_tables") or [])[:8]),
                "mode": item.get("mode") or BUSINESS_WRITE_MODE,
                "direct_mcp_sql_writer_enabled": False,
            }
        )
    return rows


def _meaningful_test_tokens(*values: Any) -> set[str]:
    generic = {
        "api",
        "app",
        "apply",
        "backend",
        "business",
        "chain",
        "contract",
        "current",
        "dashboard",
        "docs",
        "gate",
        "module",
        "owner",
        "platform",
        "preview",
        "read",
        "readonly",
        "record",
        "router",
        "routers",
        "script",
        "scripts",
        "service",
        "services",
        "test",
        "tests",
        "write",
        "writer",
    }
    tokens: set[str] = set()
    for value in values:
        text = str(value or "").lower()
        tokens.add(text.replace("_", ""))
        tokens.update(part for part in re.split(r"[^a-z0-9]+", text) if part)
    return {token for token in tokens if len(token) >= 4 and token not in generic}


@lru_cache(maxsize=128)
def _infer_relevant_tests(
    module_id: str,
    owner: str,
    read_apis: tuple[str, ...],
    contracts: tuple[str, ...],
    record_types: tuple[str, ...],
) -> list[str]:
    tests_dir = REPO_ROOT / "backend/tests"
    selected: list[str] = []

    def add_if_exists(relative: str) -> None:
        if relative not in selected and (REPO_ROOT / relative).exists():
            selected.append(relative)

    add_if_exists("backend/tests/test_module_manifest_service.py")
    add_if_exists("backend/tests/test_bizhub_mcp_service.py")
    add_if_exists("backend/tests/test_bizhub_mcp_server.py")

    tokens = _meaningful_test_tokens(module_id, owner, *read_apis, *contracts, *record_types)
    if tests_dir.exists() and tokens:
        for path in sorted(tests_dir.glob("test_*.py")):
            relative = str(path.relative_to(REPO_ROOT))
            if relative in selected:
                continue
            name = path.name.lower()
            if any(token in name for token in tokens):
                selected.append(relative)
            if len(selected) >= MAX_ACTION_GUIDANCE_TESTS:
                break
    return selected[:MAX_ACTION_GUIDANCE_TESTS]


def _formal_apply_owners(
    *,
    writer_refs: list[dict[str, Any]],
    owner_preview: dict[str, Any] | None,
) -> list[str]:
    owners: list[str] = []
    for item in writer_refs:
        for key in ("canonical_writer", "allowed_review_entrypoint"):
            owner = str(item.get(key) or "").strip()
            if owner and owner not in owners:
                owners.append(owner)
    if owner_preview:
        for action in owner_preview.get("candidate_actions") or []:
            if not isinstance(action, dict):
                continue
            for key in ("formal_apply_owner", "collector_owner"):
                owner = str(action.get(key) or "").strip()
                if owner and owner not in owners:
                    owners.append(owner)
    return owners[:8]


def _action_guidance_required_context(
    *,
    wants_business_write: bool,
    record_type: str,
    owner_preview: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    missing_context = (owner_preview or {}).get("missing_context") or []
    if missing_context:
        return list(missing_context)
    if wants_business_write:
        rows = [
            {
                "field": "record_type",
                "status": "provided" if record_type else "required",
                "value": record_type or None,
                "reason": "Business apply guidance must resolve to an existing owner record_type.",
            },
            {
                "field": "candidate_record_or_owner_context",
                "status": "requires_owner_contract_readback",
                "reason": "Do not invent module parameters; call module_preview_action with owner-required context, or read the owner contract/code first.",
            },
        ]
        if owner_preview and owner_preview.get("status") == "real_owner_preview":
            rows[1]["status"] = "owner_preview_accepted_current_context"
        return rows
    return [
        {
            "field": "module_id",
            "status": "provided_by_tool_call",
            "reason": "Read/explain guidance only needs the module id and the requested metric/evidence/action intent.",
        }
    ]


def _safe_default_mode(
    *,
    action_mode: str,
    wants_business_write: bool,
    owner_preview_status: str,
) -> str:
    if not wants_business_write:
        if "resident_ai" in action_mode:
            return "resident_ai_preview_or_profile_gated_publish"
        return "read_or_explain_only"
    if owner_preview_status == "real_owner_preview":
        return "owner_preview_only"
    if owner_preview_status == "missing_context":
        return "missing_context_requires_owner_contract_readback"
    if owner_preview_status == "delegate_to_existing_owner_required":
        return "delegate_to_existing_owner_required"
    if owner_preview_status == "owner_preview_missing":
        return "requires_owner_contract_readback"
    return "preview_before_existing_owner_apply"


def _build_action_guidance(
    *,
    registry: RuntimeRegistry,
    manifest: dict[str, Any],
    action_id: str,
    intent: str,
    action_mode: str,
    wants_business_write: bool,
    record_type: str = "",
    known_record_type: bool | None = None,
    writer_refs: list[dict[str, Any]] | None = None,
    owner_preview: dict[str, Any] | None = None,
    formal_readbacks: list[str] | None = None,
) -> dict[str, Any]:
    active_writer_refs = list(writer_refs or manifest.get("writer_refs") or [])
    owner_preview_status = str((owner_preview or {}).get("status") or "")
    readbacks = list(formal_readbacks or manifest.get("read_apis") or ["platform_get_module_manifest"])[:5]
    strict_readbacks = [
        str(item.get("api") or "")
        for item in manifest.get("read_api_effects") or []
        if item.get("strict_live_readonly_allowed") and item.get("api")
    ][:5]
    missing_context = _action_guidance_required_context(
        wants_business_write=wants_business_write,
        record_type=record_type,
        owner_preview=owner_preview,
    )
    compact_writer_refs = _compact_writer_refs(active_writer_refs)
    source_refs = {
        "module_manifest": "backend/kernel/rule_governance/module_manifest_service.py",
        "system_map": "platform_get_system_map",
        "manifest_drift": "platform_check_manifest_drift",
        "owner_registry": "backend/kernel/runtime/business_write_ownership_service.py" if compact_writer_refs else "",
        "owner_code": [manifest.get("owner") or "", *_formal_apply_owners(writer_refs=active_writer_refs, owner_preview=owner_preview)],
        "contracts": list(manifest.get("contracts") or []),
        "brainmaps": list(manifest.get("brainmaps") or []),
    }
    risk_notes = [
        "MCP guidance is read-only/preview by default; it does not execute apply, restart, deploy, send, or direct SQL.",
        "Business facts must be delegated to existing owner gate/review/apply single-writer paths.",
        "If owner-required parameters are not confirmed dynamically, return missing_context or requires_owner_contract_readback instead of inventing values.",
    ]
    if any(not item.get("strict_live_readonly_allowed") for item in manifest.get("read_api_effects") or []):
        risk_notes.append(
            "Some listed read APIs are read-with-refresh; strict live-readonly checks should use strict_live_readonly_read_apis or read-only DB/runtime evidence."
        )
    if owner_preview_status == "owner_preview_missing":
        risk_notes.append("No registered owner preview adapter is available for this record_type; read owner code/contract before proposing apply.")
    if owner_preview_status == "missing_context":
        risk_notes.append("Owner preview needs additional context; do not infer missing module parameters from stale docs.")

    return {
        "schema_version": MODULE_ACTION_GUIDANCE_SCHEMA_VERSION,
        "module_id": manifest["module_id"],
        "action_id": action_id,
        "intent": intent,
        "current_owner": {
            "module_owner": manifest.get("owner"),
            "writer_refs": compact_writer_refs,
            "business_write_mode": BUSINESS_WRITE_MODE,
            "direct_mcp_sql_writer_enabled": False,
        },
        "safe_default_mode": _safe_default_mode(
            action_mode=action_mode,
            wants_business_write=wants_business_write,
            owner_preview_status=owner_preview_status,
        ),
        "required_context": missing_context,
        "preview_path": {
            "tool": "module_preview_action" if wants_business_write else "platform_get_module_manifest",
            "owner_preview_status": owner_preview_status or None,
            "owner_preview_adapter": (owner_preview or {}).get("adapter"),
            "preview_executed": bool((owner_preview or {}).get("preview_executed")),
            "enabled_in_live_readonly": True,
        },
        "apply_owner": {
            "mode": BUSINESS_WRITE_MODE if wants_business_write else "not_required_for_read_or_explain",
            "formal_apply_owners": _formal_apply_owners(writer_refs=active_writer_refs, owner_preview=owner_preview),
            "explicit_authorization_required": bool(wants_business_write),
            "enabled_in_mcp_preview": False,
            "business_fact_write_enabled": False,
            "direct_mcp_sql_writer_enabled": False,
        },
        "readback_path": {
            "formal_readbacks": readbacks,
            "strict_live_readonly_readbacks": strict_readbacks,
            "evidence_tool": "module_get_evidence",
            "owner_readback_paths": list((owner_preview or {}).get("readback_paths") or []),
            "post_apply_readback_required": bool(wants_business_write),
        },
        "relevant_tests": _infer_relevant_tests(
            str(manifest.get("module_id") or ""),
            str(manifest.get("owner") or ""),
            tuple(str(item) for item in manifest.get("read_apis") or []),
            tuple(str(item) for item in manifest.get("contracts") or []),
            tuple(str(item) for item in manifest.get("record_types") or []),
        ),
        "risk_notes": risk_notes,
        "source_refs": source_refs,
        "freshness": {
            "generated_from": "current module_manifest_service runtime",
            "live_fetch_executed": False,
            "current_details_source": "MCP live readback, module manifest, owner registry, owner code, and current contracts",
            "drift_check_tool": "platform_check_manifest_drift",
        },
        "drift_flags": {
            "manifest_drift_check_available": True,
            "known_record_type": known_record_type,
            "owner_preview_status": owner_preview_status or None,
            "owner_preview_missing": owner_preview_status == "owner_preview_missing",
            "missing_context": owner_preview_status == "missing_context" or bool((owner_preview or {}).get("missing_context")),
            "requires_owner_contract_readback": bool(wants_business_write and owner_preview_status != "real_owner_preview"),
            "direct_sql_writer_forbidden": True,
        },
    }


def _copy(value: Any) -> Any:
    return deepcopy(value)


def _runtime_manifests(*, registry: RuntimeRegistry) -> list[dict[str, Any]]:
    modules = registry.payload.get("modules") or []
    return [item for item in modules if isinstance(item, dict)]


def _runtime_profile_id(*, registry: RuntimeRegistry) -> str:
    return str(registry.payload.get("profile_id") or "")


def _resident_ai_alert_route(*, registry: RuntimeRegistry) -> str | None:
    """The single UI route of the module that provides Resident AI's
    ``attention.notification_policy.*`` capability, read from the Runtime
    Registry instead of a hardcoded dashboard path. Fails closed when the
    provider is ambiguous or it declares no ``ui_routes``. A selection
    without a notification provider cannot publish a Resident AI report."""

    providers = [
        module
        for module in _runtime_manifests(registry=registry)
        if any(
            str(capability).startswith("attention.notification_policy.")
            for capability in ((module.get("capabilities") or {}).get("provides") or [])
        )
    ]
    if not providers:
        return None
    if len(providers) != 1:
        raise ModuleManifestError(
            "resident_ai_alert_route_ambiguous",
            "expected exactly one attention.notification_policy capability "
            f"provider in the Runtime Registry, found {len(providers)}",
        )
    ui_routes = (providers[0].get("surfaces") or {}).get("ui_routes") or []
    path = str(ui_routes[0].get("path") or "") if ui_routes else ""
    if not path:
        raise ModuleManifestError(
            "resident_ai_alert_route_missing",
            f"{providers[0].get('module_id')}: no ui_routes declared in the Runtime Registry",
        )
    return path


def _public_api_code_ref(runtime_manifest: dict[str, Any]) -> str:
    public_api = str((runtime_manifest.get("package") or {}).get("public_api") or "")
    module_name, _, symbol = public_api.partition(":")
    if not module_name:
        return ""
    path = module_name.replace(".", "/") + ".py"
    return f"{path}:{symbol}" if symbol else path


def _runtime_business_writers(runtime_manifest: dict[str, Any]) -> list[str]:
    ownership = runtime_manifest.get("ownership") or {}
    writers: list[str] = []

    def add(value: Any) -> None:
        ref = str(value or "").strip()
        if ref and ref not in writers:
            writers.append(ref)

    for key in ("record_types", "tables", "delegated_business_effects"):
        for row in ownership.get(key) or []:
            if isinstance(row, dict):
                add(row.get("canonical_writer"))
    for row in ownership.get("schema_observations") or []:
        if not isinstance(row, dict):
            continue
        add(row.get("canonical_writer"))
        for ref in row.get("canonical_writers") or []:
            add(ref)
    for row in (runtime_manifest.get("surfaces") or {}).get("execution_entrypoints") or []:
        if isinstance(row, dict) and row.get("kind") in {
            "canonical_service_writer",
            "typed_owner_adapter",
            "audit_writer",
        }:
            add(row.get("ref"))
    return writers


def _runtime_record_types(runtime_manifest: dict[str, Any]) -> list[str]:
    record_types: list[str] = []

    def add(value: Any) -> None:
        record_type = str(value or "").strip()
        if record_type and record_type not in record_types:
            record_types.append(record_type)

    for row in (runtime_manifest.get("ownership") or {}).get("record_types") or []:
        if isinstance(row, dict):
            add(row.get("record_type"))
    for action in (runtime_manifest.get("surfaces") or {}).get("actions") or []:
        if not isinstance(action, dict):
            continue
        for record_type in action.get("record_types") or []:
            add(record_type)
    return record_types


def _runtime_actions(
    runtime_manifest: dict[str, Any],
    *,
    manifest_context: dict[str, Any],
    registry: RuntimeRegistry,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    writer_refs = list(manifest_context.get("writer_refs") or [])
    for runtime_action in (runtime_manifest.get("surfaces") or {}).get("actions") or []:
        if not isinstance(runtime_action, dict):
            continue
        action_id = str(runtime_action.get("action_id") or "")
        record_types = [str(item) for item in runtime_action.get("record_types") or []]
        action_writer_refs = [
            item for item in writer_refs if item.get("record_type") in record_types
        ]
        wants_business_write = bool(record_types)
        mode = (
            "delegate_to_existing_owner_preview_only"
            if wants_business_write
            else "read_only"
        )
        row = {
            "schema_version": MODULE_ACTION_SCHEMA_VERSION,
            "action_id": action_id,
            "label": action_id,
            "mode": mode,
            "entrypoint": (
                "module_preview_action"
                if wants_business_write
                else "platform_get_module_manifest"
            ),
            "owner_ref": runtime_action.get("owner_ref"),
            "record_types": record_types,
            "execution_enabled": False,
            "business_fact_write_enabled": False,
            "verification": "Use formal module readback after any separately authorized Owner apply.",
            "rollback": "No direct SQL rollback; use the existing Owner correction or review path.",
        }
        row["action_guidance"] = _build_action_guidance(
            registry=registry,
            manifest=manifest_context,
            action_id=action_id,
            intent=action_id,
            action_mode=mode,
            wants_business_write=wants_business_write,
            record_type=record_types[0] if len(record_types) == 1 else "",
            known_record_type=True if len(record_types) == 1 else None,
            writer_refs=action_writer_refs or writer_refs,
        )
        rows.append(row)
    return rows


def _project_runtime_manifest(runtime_manifest: dict[str, Any], *, catalog: BusinessWriteOwnership, registry: RuntimeRegistry) -> dict[str, Any]:
    context = runtime_manifest.get("agent_context")
    if not isinstance(context, dict):
        raise ModuleManifestError(
            "module_agent_context_missing",
            f"active module has no Agent context: {runtime_manifest.get('module_id')}",
        )
    module_id = str(runtime_manifest["module_id"])
    record_types = _runtime_record_types(runtime_manifest)
    business_writers = _runtime_business_writers(runtime_manifest)
    writer_refs = _writer_refs(tuple(record_types), tuple(business_writers), catalog=catalog)
    public_api = str((runtime_manifest.get("package") or {}).get("public_api") or "")
    read_api_effects = _copy(context.get("read_api_effects") or [])
    projected = {
        "schema_version": MODULE_MANIFEST_SCHEMA_VERSION,
        "module_id": module_id,
        **{
            key: _copy(context.get(key))
            for key in (
                "display_name",
                "category",
                "summary",
                "entities",
                "data_sources",
                "health_sources",
                "attention_sources",
                "evidence_types",
                "evidence_refs",
                "contracts",
                "brainmaps",
                "metrics",
                "anomalies",
                "anomaly_sources",
                "custom_rules",
                "productization",
            )
        },
        "owner": _public_api_code_ref(runtime_manifest),
        "routes": [
            str(item["path"])
            for item in (runtime_manifest.get("surfaces") or {}).get("ui_routes") or []
            if isinstance(item, dict) and item.get("path")
        ],
        "business_writers": business_writers,
        "writer_refs": writer_refs,
        "record_types": record_types,
        "read_apis": [
            str(item["api"])
            for item in read_api_effects
            if isinstance(item, dict) and item.get("api")
        ],
        "read_api_effects": read_api_effects,
        "mcp_tools": list(MODULE_STANDARD_TOOLS),
        "supported_evidence_types": list(SUPPORTED_EVIDENCE_TYPES),
        "architecture": {
            "style": "modular_monolith",
            "target_package": str((runtime_manifest.get("package") or {}).get("backend") or ""),
            "public_api": public_api,
            "boundary_status": "formal_runtime_manifest",
            "allowed_module_dependencies": list(runtime_manifest.get("dependencies") or []),
            "cross_module_import_policy": "public_api_only",
        },
        "business_fact_governance": {
            "business_fact_write_mode": BUSINESS_WRITE_MODE,
            "direct_mcp_sql_writer_enabled": False,
            "new_module_business_writer_enabled": False,
            "preview_required_before_apply": True,
            "apply_boundary": "module owner / existing backend gate / review / apply only",
        },
        "current_state": {
            "manifest_status": "formal_runtime_projection",
            "mcp_surface": "single bizhub-mcp service",
            "live_behavior_changed": False,
            "authority": f"backend/generated/{_runtime_profile_id(registry=registry)}_runtime_registry.v1.json",
            "source_commit": (runtime_manifest.get("source") or {}).get("commit"),
            "profile_activation_source": "backend/architecture/profile_registry.py",
        },
    }
    projected["actions"] = _runtime_actions(
        runtime_manifest,
        manifest_context=projected,
        registry=registry,
    )
    return projected


def _active_module_manifests(*, registry: RuntimeRegistry) -> list[dict[str, Any]]:
    modules = _runtime_manifests(registry=registry)
    catalog = assemble_business_write_ownership(modules)
    return [
        _project_runtime_manifest(manifest, catalog=catalog, registry=registry)
        for manifest in modules
        if isinstance(manifest.get("agent_context"), dict)
    ]


def _module_summary(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": manifest["schema_version"],
        "module_id": manifest["module_id"],
        "display_name": manifest["display_name"],
        "category": manifest["category"],
        "summary": manifest["summary"],
        "routes": list(manifest["routes"]),
        "read_apis": list(manifest["read_apis"]),
        "read_api_effects": list(manifest.get("read_api_effects") or []),
        "health_sources": list(manifest["health_sources"]),
        "business_writer_count": len(manifest["business_writers"]),
        "writer_ref_count": len(manifest.get("writer_refs") or []),
        "metric_count": len(manifest["metrics"]),
        "anomaly_count": len(manifest["anomalies"]),
        "evidence_ref_count": len(manifest.get("evidence_refs") or []),
        "action_count": len(manifest.get("actions") or []),
        "action_guidance_count": sum(1 for action in manifest.get("actions") or [] if action.get("action_guidance")),
        "architecture": _copy(manifest["architecture"]),
        "business_fact_write_mode": manifest["business_fact_governance"]["business_fact_write_mode"],
        "direct_mcp_sql_writer_enabled": False,
    }


def list_module_manifests(*, registry: RuntimeRegistry, include_details: bool = False, category: str | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for manifest in _active_module_manifests(registry=registry):
        if category and manifest["category"] != category:
            continue
        rows.append(_copy(manifest) if include_details else _module_summary(manifest))
    return rows


def strict_live_readonly_read_apis(module_id: str | None = None, *, registry: RuntimeRegistry) -> list[str]:
    manifests = [get_module_manifest(module_id, registry=registry)] if module_id else list_module_manifests(registry=registry, include_details=True)
    # 只读就是 GET：只收登记里确有 GET 路由的接口（只有 POST 的不会因为声明写错进只读白名单）。
    get_paths = {
        str(route).split("|")[2]
        for route in (registry.payload.get("effective_system_map") or {}).get("backend_routes") or []
        if len(str(route).split("|")) >= 3 and str(route).split("|")[1] == "GET"
    }
    apis: list[str] = []
    for manifest in manifests:
        for item in manifest.get("read_api_effects") or []:
            if item.get("strict_live_readonly_allowed"):
                api = str(item.get("api") or "").strip()
                if api and api not in apis and api.split("?", 1)[0] in get_paths:
                    apis.append(api)
    return apis


def get_module_manifest(module_id: str, *, registry: RuntimeRegistry) -> dict[str, Any]:
    key = str(module_id or "").strip()
    modules = _runtime_manifests(registry=registry)
    catalog = assemble_business_write_ownership(modules)
    for runtime_manifest in modules:
        if runtime_manifest.get("module_id") == key and isinstance(
            runtime_manifest.get("agent_context"), dict
        ):
            return _project_runtime_manifest(runtime_manifest, catalog=catalog, registry=registry)
    available_modules = sorted(
        str(item["module_id"])
        for item in modules
        if isinstance(item.get("agent_context"), dict)
    )
    raise ModuleManifestError(
        "unknown_module",
        f"unknown or inactive canonical module_id: {module_id}",
        details={"available_modules": available_modules},
    )


_CODE_REF_RE = re.compile(
    r"(?P<path>(?:backend|scripts|frontend|docs|公司数据库脑图)/[\w./-]+(?:\.py|\.sh|\.ps1|\.ts|\.vue|\.md))"
    r"(?::(?P<symbol>[A-Za-z_][A-Za-z0-9_\.]*))?"
)
_PATH_PARAM_RE = re.compile(r"{([A-Za-z_][A-Za-z0-9_]*)}|:([A-Za-z_][A-Za-z0-9_]*)")
_TIME_FIELD_TOKENS = ("date", "time", "_at", "created", "updated", "received", "business_date")
_PRIMARY_KEY_HINTS = ("id", "_id", "crystal_id", "message_id", "waybill_no", "order_no", "po_number", "num")
_PROTECTED_EVIDENCE_TYPES = {"attachment", "image"}


def _repo_root(repo_root: str | Path | None = None) -> Path:
    return Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parents[3]


def _normalize_route_path(path: str) -> str:
    cleaned = str(path or "").split("?", 1)[0].strip()
    if not cleaned:
        return ""
    if cleaned != "/" and cleaned.endswith("/"):
        cleaned = cleaned.rstrip("/")
    return cleaned


# The three indexes below used to be collected by walking the repository source
# tree inside whatever process asked for drift. The Resident AI attention
# refresh asks for module drift once per control-room candidate, so on
# 2026-09-19 the production worker re-walked the whole backend tree 36 times in
# one round (225s of a 278s round: 134s model source index + 86s backend route
# collection), holding a write lock long enough to knock out release ledger
# writes. A deployed release cannot change its own source tree anyway, so the
# runtime now reads the same three tables out of the build-time Runtime
# Registry that the release was built with, and never imports scripts/.
_DRIFT_SOURCE_RUNTIME_REGISTRY = "runtime_registry"
_DRIFT_SOURCE_WORKING_TREE = "working_tree"
_DRIFT_SURFACE_SOURCES = {
    _DRIFT_SOURCE_RUNTIME_REGISTRY: {
        "frontend_routes": "runtime registry effective_system_map.frontend_routes",
        "backend_apis": "runtime registry effective_system_map.backend_routes",
        "tables": "runtime registry effective_system_map.model_tables",
    },
    _DRIFT_SOURCE_WORKING_TREE: {
        "frontend_routes": "frontend/src/router/index.ts + the customer desktop layer route declaration",
        "backend_apis": "backend/routers/*.py APIRouter declarations",
        "tables": "backend/modules and backend/kernel SQLAlchemy declarations",
    },
}


def _registry_system_map(*, registry: RuntimeRegistry) -> Mapping[str, Any]:
    """Read comparison surfaces from the same explicitly selected Registry."""

    system_map = registry.payload.get("effective_system_map") or {}
    return system_map if isinstance(system_map, Mapping) else {}


def _registry_drift_indexes(*, registry: RuntimeRegistry) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    system_map = _registry_system_map(registry=registry)
    # The registry keys surfaces by their build identity: frontend routes are
    # "<surface_id>|<path>" and backend routes "<surface_id>|<METHOD>|<path>".
    # module_manifest.v1 declares plain paths, so project onto the path.
    frontend_routes = frozenset(
        route
        for route in (
            _normalize_route_path(str(item).split("|", 1)[-1])
            for item in system_map.get("frontend_routes") or []
        )
        if route
    )
    backend_routes = frozenset(
        route
        for route in (
            _normalize_route_path(str(item).split("|", 2)[-1])
            for item in system_map.get("backend_routes") or []
        )
        if route
    )
    model_tables = frozenset(str(item) for item in system_map.get("model_tables") or [] if item)
    return frontend_routes, backend_routes, model_tables


def _working_tree_drift_indexes(root: Path) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    # Deferred on purpose: only the developer-facing MCP tools ask for the
    # working tree, and web/worker processes must never import scripts/.
    from scripts.architecture.audit_cp1a_system_map import (
        collect_backend_api_routes,
        collect_frontend_routes,
        model_source_index,
    )

    return (
        frozenset(collect_frontend_routes(root)),
        frozenset(collect_backend_api_routes(root)),
        frozenset(model_source_index(root)),
    )


# Drift payloads for one explicitly named module are memoized so a repeated
# per-candidate check costs nothing at all. Callers mutate the payload they
# receive (the MCP tool stamps its schema version onto it), so every hit hands
# out its own copy.
_MODULE_MANIFEST_DRIFT_CACHE: dict[tuple[str, str, str, str], dict[str, Any]] = {}


def reset_module_manifest_source_index_cache() -> None:
    """Drop the memoized module drift payloads.

    Kept under its historical name because the MCP developer tools and tests
    call it before reading drift from a working tree they just edited.
    """

    _MODULE_MANIFEST_DRIFT_CACHE.clear()


def _code_refs(text: str) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    for match in _CODE_REF_RE.finditer(str(text or "")):
        refs.append({"path": match.group("path"), "symbol": match.group("symbol") or ""})
    return refs


def _symbol_exists(path: Path, symbol: str) -> bool:
    text = path.read_text(encoding="utf-8")
    escaped = re.escape(symbol.split(".", 1)[0])
    if path.suffix in {".vue", ".ts", ".js"}:
        # TypeScript / Vue script blocks declare symbols with function/const/let/class.
        return bool(
            re.search(rf"\b(?:function|const|let|class)\s+{escaped}\b", text)
        )
    return bool(re.search(rf"\b(def|class)\s+{escaped}\b", text))


def _drift_item(
    *,
    module_id: str,
    component_type: str,
    ref: str,
    status: str,
    severity: str,
    message: str,
) -> dict[str, Any]:
    return {
        "module_id": module_id,
        "component_type": component_type,
        "ref": ref,
        "status": status,
        "severity": severity,
        "message": message,
    }


def _check_code_ref(
    *,
    root: Path,
    module_id: str,
    component_type: str,
    ref: str,
) -> list[dict[str, Any]]:
    refs = _code_refs(ref)
    if not refs:
        return []
    items: list[dict[str, Any]] = []
    for item in refs:
        rel_path = item["path"]
        symbol = item["symbol"]
        abs_path = root / rel_path
        if not abs_path.exists():
            items.append(
                _drift_item(
                    module_id=module_id,
                    component_type=component_type,
                    ref=ref,
                    status="drift",
                    severity="high",
                    message=f"Declared code path is missing: {rel_path}",
                )
            )
            continue
        if symbol and not _symbol_exists(abs_path, symbol):
            items.append(
                _drift_item(
                    module_id=module_id,
                    component_type=component_type,
                    ref=ref,
                    status="drift",
                    severity="medium",
                    message=f"Declared code symbol is missing: {rel_path}:{symbol}",
                )
            )
            continue
        items.append(
            _drift_item(
                module_id=module_id,
                component_type=component_type,
                ref=ref,
                status="ok",
                severity="none",
                message="Declared code reference exists.",
            )
        )
    return items


def _manifest_tables(manifest: dict[str, Any]) -> list[str]:
    tables: list[str] = []
    for metric in manifest.get("metrics") or []:
        tables.extend(str(item) for item in (metric.get("tables") or []) if item)
    for evidence in manifest.get("evidence_refs") or []:
        tables.extend(str(item) for item in (evidence.get("tables") or []) if item)
    for writer_ref in manifest.get("writer_refs") or []:
        tables.extend(str(item) for item in (writer_ref.get("business_fact_tables") or []) if item)
    return sorted(dict.fromkeys(tables))


def check_module_manifest_drift(
    *,
    registry: RuntimeRegistry,
    module_id: str | None = None,
    repo_root: str | Path | None = None,
    source: Literal["runtime_registry", "working_tree"] = _DRIFT_SOURCE_RUNTIME_REGISTRY,
) -> dict[str, Any]:
    """Static drift check for module_manifest.v1 declarations.

    The checker verifies repo-local surfaces only. It does not call live APIs,
    open SQLite write handles, or mutate Resident AI rows by itself.

    ``source="runtime_registry"`` (the default, and the only path web/worker
    processes take) compares against the build-time Runtime Registry the
    release was generated from. ``source="working_tree"`` re-walks the
    repository and is for developer-time tools only: an MCP client edits the
    tree between calls, so it must read what is on disk right now.
    """

    if source not in (_DRIFT_SOURCE_RUNTIME_REGISTRY, _DRIFT_SOURCE_WORKING_TREE):
        raise ModuleManifestError(
            "unknown_drift_source",
            f"unsupported drift source: {source}",
            details={"supported": [_DRIFT_SOURCE_RUNTIME_REGISTRY, _DRIFT_SOURCE_WORKING_TREE]},
        )
    root = _repo_root(repo_root or registry.repo_root)
    selection_key = digest_json({
        "profile_id": registry.payload.get("profile_id"),
        "modules": registry.payload.get("modules") or [],
        "effective_system_map": registry.payload.get("effective_system_map") or {},
    })
    cache_key = (
        (selection_key, str(module_id), str(root), source)
        if module_id and source == _DRIFT_SOURCE_RUNTIME_REGISTRY else None
    )
    if cache_key is not None:
        cached = _MODULE_MANIFEST_DRIFT_CACHE.get(cache_key)
        if cached is not None:
            return _copy(cached)
    manifests = [get_module_manifest(module_id, registry=registry)] if module_id else _active_module_manifests(registry=registry)
    resolved_module_id = manifests[0]["module_id"] if module_id else None
    if source == _DRIFT_SOURCE_WORKING_TREE:
        frontend_routes, backend_api_routes, model_tables = _working_tree_drift_indexes(root)
    else:
        frontend_routes, backend_api_routes, model_tables = _registry_drift_indexes(registry=registry)
    items: list[dict[str, Any]] = []

    for manifest in manifests:
        mid = str(manifest["module_id"])
        for route in manifest.get("routes") or []:
            normalized = _normalize_route_path(route)
            ok = normalized in frontend_routes
            items.append(
                _drift_item(
                    module_id=mid,
                    component_type="route",
                    ref=str(route),
                    status="ok" if ok else "drift",
                    severity="none" if ok else "high",
                    message="Frontend route exists." if ok else f"Frontend route not found: {normalized}",
                )
            )
        for api in manifest.get("read_apis") or []:
            normalized_api = _normalize_route_path(api)
            ok = normalized_api in backend_api_routes
            items.append(
                _drift_item(
                    module_id=mid,
                    component_type="read_api",
                    ref=str(api),
                    status="ok" if ok else "drift",
                    severity="none" if ok else "high",
                    message="Backend API route exists." if ok else f"Backend API route not found: {normalized_api}",
                )
            )
        for ref in [manifest.get("owner"), *(manifest.get("business_writers") or [])]:
            items.extend(
                _check_code_ref(root=root, module_id=mid, component_type="owner_ref", ref=str(ref or ""))
            )
        for metric in manifest.get("metrics") or []:
            items.extend(
                _check_code_ref(
                    root=root,
                    module_id=mid,
                    component_type="metric_service",
                    ref=str(metric.get("service") or ""),
                )
            )
        for writer_ref in manifest.get("writer_refs") or []:
            for field_name in ("canonical_writer", "allowed_review_entrypoint"):
                items.extend(
                    _check_code_ref(
                        root=root,
                        module_id=mid,
                        component_type=f"writer_ref.{field_name}",
                        ref=str(writer_ref.get(field_name) or ""),
                    )
                )
        for table in _manifest_tables(manifest):
            ok = table in model_tables
            items.append(
                _drift_item(
                    module_id=mid,
                    component_type="table",
                    ref=table,
                    status="ok" if ok else "drift",
                    severity="none" if ok else "medium",
                    message="SQLAlchemy model table exists." if ok else f"Declared table not found in model source catalog: {table}",
                )
            )

    drift_items = [item for item in items if item["status"] == "drift"]
    high_items = [item for item in drift_items if item["severity"] == "high"]
    medium_items = [item for item in drift_items if item["severity"] == "medium"]
    module_summaries: list[dict[str, Any]] = []
    for manifest in manifests:
        mid = str(manifest["module_id"])
        module_items = [item for item in items if item["module_id"] == mid]
        module_drifts = [item for item in module_items if item["status"] == "drift"]
        module_summaries.append(
            {
                "module_id": mid,
                "display_name": manifest["display_name"],
                "status": "drift" if module_drifts else "ok",
                "checked_count": len(module_items),
                "drift_count": len(module_drifts),
                "high_count": sum(1 for item in module_drifts if item["severity"] == "high"),
                "medium_count": sum(1 for item in module_drifts if item["severity"] == "medium"),
            }
        )

    status = "critical" if high_items else "warning" if medium_items else "ok"
    resident_ai_agent_report = None
    alert_route = _resident_ai_alert_route(registry=registry) if high_items else None
    if high_items and alert_route:
        resident_ai_agent_report = {
            "schema_version": "agent_report.v1",
            "source_agent": "module-manifest-drift-checker",
            "source_run_id": "module-manifest-drift-checker:latest",
            "event_type": "failed",
            "module": "resident_ai",
            "severity": "critical",
            "business_object": "module_manifest.v1",
            "summary": f"module_manifest.v1 has {len(high_items)} high-severity drift item(s).",
            "detail": "Only Resident AI derived rows may receive this report; business fact tables must not be written.",
            "route": alert_route,
            "evidence_refs": ["bizhub://platform/manifest-drift"],
            "dedupe_key": "module_manifest_drift:critical",
            "needs_human": True,
            "allowed_auto_action": "readonly_recheck",
            "business_fact_write_enabled": False,
        }

    payload: dict[str, Any] = {
        "schema_version": MODULE_MANIFEST_DRIFT_SCHEMA_VERSION,
        "module_manifest_schema_version": MODULE_MANIFEST_SCHEMA_VERSION,
        "module_id": resolved_module_id,
        "status": status,
        "summary": {
            "module_count": len(manifests),
            "checked_count": len(items),
            "drift_count": len(drift_items),
            "high_count": len(high_items),
            "medium_count": len(medium_items),
        },
        "module_summaries": module_summaries,
        "drift_items": drift_items,
        "all_items": items,
        "resident_ai": {
            "readable": True,
            "attention_tool": "platform_query_fact",
            "attention_fact_id": "current_anomalies_and_attention",
            "may_write_only_derived_tables": False,
            "business_fact_write_enabled": False,
            "agent_report": resident_ai_agent_report,
        },
        "live_fetch_executed": False,
        "business_fact_write_enabled": False,
        "direct_mcp_sql_writer_enabled": False,
        "surface_source": source,
        "checked_surfaces": {
            "frontend_routes": _DRIFT_SURFACE_SOURCES[source]["frontend_routes"],
            "backend_apis": _DRIFT_SURFACE_SOURCES[source]["backend_apis"],
            "code_refs": "repo-local owner/service/writer paths",
            "tables": _DRIFT_SURFACE_SOURCES[source]["tables"],
        },
    }
    if cache_key is not None:
        _MODULE_MANIFEST_DRIFT_CACHE[cache_key] = _copy(payload)
    return payload


def _extract_path_params(endpoint: str) -> list[dict[str, Any]]:
    params: list[dict[str, Any]] = []
    for match in _PATH_PARAM_RE.finditer(str(endpoint or "")):
        name = match.group(1) or match.group(2)
        params.append({"name": name, "location": "path", "required": True})
    return params


def _classify_fields(fields: list[str]) -> dict[str, list[str]]:
    primary_keys: list[str] = []
    time_fields: list[str] = []
    business_fields: list[str] = []
    for field in fields:
        lowered = field.lower()
        if field == "id" or any(token != "id" and token in lowered for token in _PRIMARY_KEY_HINTS):
            primary_keys.append(field)
        elif any(token in lowered for token in _TIME_FIELD_TOKENS):
            time_fields.append(field)
        else:
            business_fields.append(field)
    return {
        "primary_key_candidates": list(dict.fromkeys(primary_keys)),
        "time_fields": list(dict.fromkeys(time_fields)),
        "business_fields": list(dict.fromkeys(business_fields)),
    }


def _manifest_default_fields(manifest: dict[str, Any]) -> list[str]:
    fields: list[str] = []
    for metric in manifest.get("metrics") or []:
        fields.extend(str(item) for item in (metric.get("fields") or []) if item)
    for evidence in manifest.get("evidence_refs") or []:
        fields.extend(str(item) for item in (evidence.get("fields") or []) if item)
    return list(dict.fromkeys(fields))


def _readonly_select_template(table: str, fields: list[str], time_fields: list[str]) -> str:
    selected = ", ".join(fields[:8]) if fields else "*"
    if time_fields:
        return f"SELECT {selected} FROM {table} ORDER BY {time_fields[0]} DESC LIMIT :limit"
    return f"SELECT {selected} FROM {table} LIMIT :limit"


def build_evidence_readback_plan(evidence: dict[str, Any], *, manifest: dict[str, Any]) -> dict[str, Any]:
    evidence_type = str(evidence.get("evidence_type") or evidence.get("type") or "")
    source = str(evidence.get("source") or "")
    read_api = str(evidence.get("read_api") or "")
    if source.startswith("/api/"):
        read_api = source
    if read_api == "module read_api":
        read_api = (manifest.get("read_apis") or [""])[0]

    tables = [str(item) for item in (evidence.get("tables") or []) if item]
    if not tables:
        tables = _manifest_tables(manifest)[:6]
    fields = [str(item) for item in (evidence.get("fields") or []) if item] or _manifest_default_fields(manifest)
    classified = _classify_fields(fields)
    protected = evidence_type in _PROTECTED_EVIDENCE_TYPES or "attachment" in read_api or "image" in read_api
    db_tables = []
    for table in tables:
        db_tables.append(
            {
                "table": table,
                "primary_key_candidates": classified["primary_key_candidates"],
                "time_fields": classified["time_fields"],
                "business_fields": classified["business_fields"],
                "readonly_query_template": _readonly_select_template(table, fields, classified["time_fields"]),
            }
        )
    return {
        "schema_version": MODULE_EVIDENCE_READBACK_PLAN_SCHEMA_VERSION,
        "module_id": manifest["module_id"],
        "evidence_ref": evidence.get("ref"),
        "evidence_type": evidence_type,
        "source": source,
        "api_readback": {
            "available": bool(read_api and read_api.startswith("/api/")),
            "method": "GET",
            "endpoint": read_api if read_api.startswith("/api/") else "",
            "auth_required": bool(read_api and read_api.startswith("/api/")),
            "path_parameters": _extract_path_params(read_api),
            "optional_query": [
                {"name": "limit", "required": False, "default": 20},
                {"name": "business_date", "required": False, "when": "if the endpoint supports date filtering"},
            ],
            "field_policy": "Use the endpoint response schema as the formal API field contract; do not infer business facts from screenshots.",
        },
        "db_readback": {
            "available": bool(db_tables),
            "mode": "archived SQLite tables; current records come from the erpnext MCP read tools",
            "tables": db_tables,
            "write_sql_generated": False,
        },
        "protected_content_policy": {
            "protected": protected,
            "inline_content_allowed": False if protected else True,
            "notes": (
                "Return only authenticated media/attachment pointers; never inline token, cookie, attachment bytes, or protected image bytes."
                if protected
                else "No protected bytes are returned by this plan; fetch current values through formal read APIs or the erpnext MCP read tools."
            ),
        },
        "business_fact_write_enabled": False,
        "direct_sql_writer_enabled": False,
    }


def _sqlite_db_path_from_settings(db_path: str | Path | None = None) -> Path | None:
    if db_path:
        return Path(db_path).expanduser()
    raw = str(os.environ.get("BIZHUB_DB_PATH") or os.environ.get("BIZ_DB") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path
    runtime_data_root = stable_runtime_data_root(
        repo_root=REPO_ROOT,
        live_media_cache_root=settings.live_media_cache_root,
    )
    return resolve_runtime_path(path, repo_root=REPO_ROOT, data_root=runtime_data_root)


def _safe_identifier(value: str) -> str | None:
    text = str(value or "").strip()
    return text if _SQL_IDENTIFIER_RE.match(text) else None


def _field_is_sensitive(field: str, *, protected: bool) -> bool:
    lowered = field.lower()
    tokens = _SENSITIVE_FIELD_TOKENS + (_PROTECTED_SAMPLE_FIELD_TOKENS if protected else ())
    return any(token in lowered for token in tokens)


def _bounded_value(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = " ".join(str(value).split())
    if len(text) > MAX_BOUNDED_TEXT_CHARS:
        return text[:MAX_BOUNDED_TEXT_CHARS].rstrip() + "..."
    return text


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    if not _safe_identifier(table):
        return []
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return [str(row["name"]) for row in rows if row["name"]]


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ? LIMIT 1",
            (table,),
        ).fetchone()
    )


def _selectable_preview_fields(
    *,
    table_plan: dict[str, Any],
    columns: list[str],
    protected: bool,
) -> list[str]:
    wanted: list[str] = []
    for key in ("primary_key_candidates", "time_fields", "business_fields"):
        wanted.extend(str(item) for item in (table_plan.get(key) or []) if item)
    if not wanted:
        wanted = columns
    selected = [
        field
        for field in dict.fromkeys(wanted)
        if field in columns and _safe_identifier(field) and not _field_is_sensitive(field, protected=protected)
    ]
    return selected[:MAX_BOUNDED_PREVIEW_FIELDS]


def _latest_timestamp_field(table_plan: dict[str, Any], columns: list[str]) -> str | None:
    for field in table_plan.get("time_fields") or []:
        field_text = str(field)
        if field_text in columns and _safe_identifier(field_text):
            return field_text
    for fallback in ("updated_at", "created_at", "received_at", "generated_at", "business_date", "date"):
        if fallback in columns:
            return fallback
    return None


def build_bounded_readback_preview(
    evidence: dict[str, Any],
    *,
    manifest: dict[str, Any],
    readback_plan: dict[str, Any] | None = None,
    preview_limit: int = 3,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    plan = readback_plan or build_evidence_readback_plan(evidence, manifest=manifest)
    protected = bool((plan.get("protected_content_policy") or {}).get("protected"))
    limit = max(0, min(MAX_BOUNDED_PREVIEW_ROWS, int(preview_limit or 0)))
    db_path_obj = _sqlite_db_path_from_settings(db_path)
    table_plans = [
        item
        for item in ((plan.get("db_readback") or {}).get("tables") or [])
        if isinstance(item, dict) and _safe_identifier(str(item.get("table") or ""))
    ][:MAX_BOUNDED_PREVIEW_TABLES]
    payload: dict[str, Any] = {
        "schema_version": MODULE_BOUNDED_READBACK_PREVIEW_SCHEMA_VERSION,
        "module_id": manifest["module_id"],
        "evidence_ref": evidence.get("ref"),
        "evidence_type": evidence.get("evidence_type") or evidence.get("type"),
        "executed": False,
        "status": "unavailable",
        "preview_limit": limit,
        "table_count": len(table_plans),
        "tables": [],
        "protected_content_policy": {
            "protected": protected,
            "inline_content_allowed": False if protected else True,
            "sample_rows_returned": False if protected else limit > 0,
        },
        "business_fact_write_enabled": False,
        "direct_sql_writer_enabled": False,
        "write_sql_generated": False,
        "notes": [
            "SQLite is opened mode=ro and PRAGMA query_only=ON.",
            "Preview returns bounded counts/latest timestamps and small metadata samples only.",
            "Protected attachment/image bytes, tokens, cookies, passwords, and raw content fields are never returned.",
        ],
    }
    if not table_plans:
        payload["reason"] = "no_db_tables_declared"
        return payload
    if db_path_obj is None:
        payload["reason"] = "sqlite_database_path_unavailable"
        return payload
    if not db_path_obj.exists():
        payload["reason"] = "sqlite_database_not_found"
        return payload

    try:
        conn = sqlite3.connect(f"file:{db_path_obj}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error as exc:
        payload["reason"] = "sqlite_open_failed"
        payload["error"] = str(exc)
        return payload

    try:
        for table_plan in table_plans:
            table = str(table_plan.get("table") or "")
            table_payload: dict[str, Any] = {
                "table": table,
                "exists": False,
                "row_count": None,
                "latest_timestamp_field": None,
                "latest_timestamp": None,
                "sample_fields": [],
                "sample_rows": [],
                "sample_row_count": 0,
            }
            if not _table_exists(conn, table):
                table_payload["reason"] = "table_not_found"
                payload["tables"].append(table_payload)
                continue
            table_payload["exists"] = True
            columns = _table_columns(conn, table)
            table_payload["row_count"] = int(conn.execute(f'SELECT COUNT(*) AS count FROM "{table}"').fetchone()["count"])
            latest_field = _latest_timestamp_field(table_plan, columns)
            if latest_field:
                table_payload["latest_timestamp_field"] = latest_field
                table_payload["latest_timestamp"] = _bounded_value(
                    conn.execute(f'SELECT MAX("{latest_field}") AS latest_value FROM "{table}"').fetchone()[
                        "latest_value"
                    ]
                )
            fields = _selectable_preview_fields(table_plan=table_plan, columns=columns, protected=protected)
            table_payload["sample_fields"] = fields
            if fields and limit > 0 and not protected:
                order = f' ORDER BY "{latest_field}" DESC' if latest_field else ""
                selected_fields = ", ".join(f'"{field}"' for field in fields)
                sql = f'SELECT {selected_fields} FROM "{table}"{order} LIMIT ?'
                rows = conn.execute(sql, (limit,)).fetchall()
                table_payload["sample_rows"] = [
                    {field: _bounded_value(row[field]) for field in fields}
                    for row in rows
                ]
                table_payload["sample_row_count"] = len(table_payload["sample_rows"])
            payload["tables"].append(table_payload)
        payload["executed"] = True
        payload["status"] = "ok"
    except sqlite3.Error as exc:
        payload["status"] = "error"
        payload["error"] = str(exc)
    finally:
        conn.close()
    return payload


def build_system_map(*, registry: RuntimeRegistry) -> dict[str, Any]:
    route_index: dict[str, list[str]] = {}
    read_api_index: dict[str, list[str]] = {}
    writer_index: dict[str, list[str]] = {}
    writer_ref_index: dict[str, list[str]] = {}
    service_index: dict[str, list[str]] = {}
    table_index: dict[str, list[str]] = {}
    field_index: dict[str, list[str]] = {}
    health_source_index: dict[str, list[str]] = {}
    evidence_type_index: dict[str, list[str]] = {}
    evidence_ref_index: dict[str, list[str]] = {}
    anomaly_source_index: dict[str, list[str]] = {}
    action_index: dict[str, list[str]] = {}
    action_guidance_index: dict[str, list[dict[str, Any]]] = {}
    action_guidance_test_index: dict[str, list[str]] = {}
    contract_index: dict[str, list[str]] = {}
    category_counts: dict[str, int] = {}

    manifests = _active_module_manifests(registry=registry)
    for manifest in manifests:
        module_id = str(manifest["module_id"])
        category = str(manifest["category"])
        category_counts[category] = category_counts.get(category, 0) + 1
        for route in manifest["routes"]:
            route_index.setdefault(route, []).append(module_id)
        for api in manifest["read_apis"]:
            read_api_index.setdefault(api, []).append(module_id)
        for writer in manifest["business_writers"]:
            writer_index.setdefault(writer, []).append(module_id)
        for writer_ref in manifest.get("writer_refs") or []:
            record_type = str(writer_ref.get("record_type") or "").strip()
            canonical_writer = str(writer_ref.get("canonical_writer") or "").strip()
            if record_type:
                writer_ref_index.setdefault(record_type, []).append(module_id)
            if canonical_writer:
                service_index.setdefault(canonical_writer, []).append(module_id)
        for source in manifest["health_sources"]:
            health_source_index.setdefault(source, []).append(module_id)
        for metric in manifest["metrics"]:
            service = str(metric.get("service") or "").strip()
            if service:
                service_index.setdefault(service, []).append(module_id)
            for table in metric.get("tables") or []:
                table_index.setdefault(str(table), []).append(module_id)
            for field in metric.get("fields") or []:
                field_index.setdefault(str(field), []).append(module_id)
        for evidence_type in manifest["evidence_types"]:
            evidence_type_index.setdefault(evidence_type, []).append(module_id)
        for evidence in manifest.get("evidence_refs") or []:
            ref = str(evidence.get("ref") or "").strip()
            if ref:
                evidence_ref_index.setdefault(ref, []).append(module_id)
            for table in evidence.get("tables") or []:
                table_index.setdefault(str(table), []).append(module_id)
            for field in evidence.get("fields") or []:
                field_index.setdefault(str(field), []).append(module_id)
        for source in manifest.get("anomaly_sources") or []:
            anomaly_source_index.setdefault(str(source.get("source") or ""), []).append(module_id)
        for action in manifest.get("actions") or []:
            action_id = str(action.get("action_id") or "")
            action_index.setdefault(action_id, []).append(module_id)
            guidance = action.get("action_guidance") if isinstance(action.get("action_guidance"), dict) else {}
            if action_id and guidance:
                action_guidance_index.setdefault(action_id, []).append(
                    {
                        "module_id": module_id,
                        "intent": guidance.get("intent"),
                        "safe_default_mode": guidance.get("safe_default_mode"),
                        "current_owner": guidance.get("current_owner"),
                        "preview_path": guidance.get("preview_path"),
                        "apply_owner": guidance.get("apply_owner"),
                        "readback_path": guidance.get("readback_path"),
                        "relevant_tests": guidance.get("relevant_tests") or [],
                        "risk_notes": guidance.get("risk_notes") or [],
                        "source_refs": guidance.get("source_refs") or {},
                        "freshness": guidance.get("freshness") or {},
                        "drift_flags": guidance.get("drift_flags") or {},
                    }
                )
                for test_path in guidance.get("relevant_tests") or []:
                    action_guidance_test_index.setdefault(str(test_path), []).append(action_id)
        for contract in manifest["contracts"]:
            contract_index.setdefault(contract, []).append(module_id)

    return {
        "schema_version": MODULE_SYSTEM_MAP_SCHEMA_VERSION,
        "module_schema_version": MODULE_MANIFEST_SCHEMA_VERSION,
        "module_count": len(manifests),
        "category_counts": dict(sorted(category_counts.items())),
        "modules": [_module_summary(manifest) for manifest in manifests],
        "route_index": dict(sorted(route_index.items())),
        "read_api_index": dict(sorted(read_api_index.items())),
        "business_writer_index": dict(sorted(writer_index.items())),
        "writer_ref_index": dict(sorted(writer_ref_index.items())),
        "service_index": dict(sorted(service_index.items())),
        "table_index": dict(sorted(table_index.items())),
        "field_index": dict(sorted(field_index.items())),
        "health_source_index": dict(sorted(health_source_index.items())),
        "evidence_type_index": dict(sorted(evidence_type_index.items())),
        "evidence_ref_index": dict(sorted(evidence_ref_index.items())),
        "anomaly_source_index": dict(sorted((key, value) for key, value in anomaly_source_index.items() if key)),
        "action_index": dict(sorted((key, value) for key, value in action_index.items() if key)),
        "action_guidance_index": dict(sorted((key, value) for key, value in action_guidance_index.items() if key)),
        "action_guidance_test_index": dict(
            sorted((key, sorted(dict.fromkeys(value))) for key, value in action_guidance_test_index.items() if key)
        ),
        "contract_index": dict(sorted(contract_index.items())),
        "standard_tools": list(MODULE_STANDARD_TOOLS),
        "governance": {
            "single_mcp_surface": "bizhub-mcp",
            "business_fact_write_mode": BUSINESS_WRITE_MODE,
            "direct_mcp_sql_writer_enabled": False,
            "new_business_writer_enabled": False,
            "action_protocol": "context -> preview -> owner apply -> formal readback -> action log -> rollback note",
            "action_guidance_schema_version": MODULE_ACTION_GUIDANCE_SCHEMA_VERSION,
        },
    }


def explain_module_metric(module_id: str, metric: str, *, registry: RuntimeRegistry) -> dict[str, Any]:
    manifest = get_module_manifest(module_id, registry=registry)
    needle = str(metric or "").strip().lower()
    if not needle:
        raise ModuleManifestError("missing_metric", "metric is required")
    for item in manifest["metrics"]:
        haystack = f"{item.get('metric_id', '')} {item.get('label', '')}".lower()
        if needle == str(item.get("metric_id", "")).lower() or needle in haystack:
            return {
                "schema_version": "module_metric_explanation.v1",
                "module_id": manifest["module_id"],
                "display_name": manifest["display_name"],
                "metric": item,
                "api_sources": item.get("read_apis") or item.get("sources") or [],
                "service_owner": item.get("service") or manifest["owner"],
                "tables": item.get("tables") or [],
                "fields": item.get("fields") or [],
                "calculation": item.get("calculation") or item.get("description"),
                "writer_refs": manifest.get("writer_refs") or [],
                "routes": manifest["routes"],
                "read_apis": manifest["read_apis"],
                "evidence_refs": manifest["evidence_refs"],
                "source_refs": {
                    "module_manifest": "backend/kernel/rule_governance/module_manifest_service.py",
                    "code_owner": item.get("service") or manifest["owner"],
                    "contracts": manifest["contracts"],
                },
                "contracts": manifest["contracts"],
                "notes": [
                    "This is a manifest explanation, not a live data query.",
                    "Current numbers must be read from the listed formal API or live SQLite read-only evidence.",
                    "Metric definitions cite module manifest, current contracts, and code owners; direct MCP SQL writers remain disabled.",
                ],
            }
    raise ModuleManifestError(
        "metric_not_found",
        f"metric not found in module {module_id}: {metric}",
        details={"available_metrics": [item["metric_id"] for item in manifest["metrics"]]},
    )


def metric_definitions(manifests: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The generic metric (口径) table: every ``agent_context.metrics`` row a
    module registers in its runtime manifest, plus the top-level ``metrics``
    rows of modules that register metrics without an Agent context, keyed by
    ``metric_id`` and tagged with the registering ``module_id``.  A customer
    only registers rows in its own module manifests; one id naming two
    modules fails closed."""

    table: dict[str, dict[str, Any]] = {}
    for manifest in manifests:
        context = manifest.get("agent_context")
        context_metrics = (context.get("metrics") or []) if isinstance(context, Mapping) else []
        module_id = str(manifest.get("module_id") or "")
        for metric in [*context_metrics, *(manifest.get("metrics") or [])]:
            metric_id = str(metric.get("metric_id") or "").strip()
            if metric_id in table:
                raise ModuleManifestError(
                    "metric_id_conflict",
                    f"metric {metric_id} is registered by {table[metric_id]['module_id']} and {module_id}",
                )
            table[metric_id] = {**_copy(dict(metric)), "module_id": module_id}
    return table


def list_metric_definitions(*, registry: RuntimeRegistry) -> list[dict[str, Any]]:
    return list(metric_definitions(_runtime_manifests(registry=registry)).values())


def get_metric_definition(metric_id: str, *, registry: RuntimeRegistry) -> dict[str, Any]:
    table = metric_definitions(_runtime_manifests(registry=registry))
    key = str(metric_id or "").strip()
    if key not in table:
        raise ModuleManifestError("metric_not_found", f"metric not registered: {metric_id}")
    return table[key]


def get_module_evidence(
    ref: str,
    *,
    registry: RuntimeRegistry,
    module_id: str | None = None,
    include_bounded_preview: bool = False,
    preview_limit: int = 3,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    needle = str(ref or "").strip().lower()
    if not needle:
        raise ModuleManifestError("missing_evidence_ref", "ref is required")
    manifests = [get_module_manifest(module_id, registry=registry)] if module_id else _active_module_manifests(registry=registry)
    resolved_module_id = manifests[0]["module_id"] if module_id else None
    matches: list[dict[str, Any]] = []
    for manifest in manifests:
        for evidence in manifest["evidence_refs"]:
            haystack = " ".join(str(evidence.get(key) or "") for key in ("ref", "type", "description", "source")).lower()
            if needle in haystack:
                evidence_payload = _copy(evidence)
                evidence_payload["readback_plan"] = build_evidence_readback_plan(evidence_payload, manifest=manifest)
                bounded_preview = None
                if include_bounded_preview:
                    bounded_preview = build_bounded_readback_preview(
                        evidence_payload,
                        manifest=manifest,
                        readback_plan=evidence_payload["readback_plan"],
                        preview_limit=preview_limit,
                        db_path=db_path,
                    )
                    evidence_payload["bounded_readback_preview"] = bounded_preview
                matches.append(
                    {
                        "module_id": manifest["module_id"],
                        "display_name": manifest["display_name"],
                        "evidence": evidence_payload,
                        "contracts": manifest["contracts"],
                        "readback_plan": evidence_payload["readback_plan"],
                        "bounded_readback_preview": bounded_preview or {},
                    }
                )
    available_refs = [
        {
            "module_id": manifest["module_id"],
            "refs": [str(evidence.get("ref") or "") for evidence in manifest["evidence_refs"]],
        }
        for manifest in manifests
    ]
    not_found = None
    if not matches:
        not_found = {
            "reason": "No manifest evidence ref/type/source matched the requested text.",
            "searched_module_id": resolved_module_id,
            "searched_ref": ref,
            "next_steps": [
                "Call platform_get_module_manifest for the module and inspect evidence_refs.",
                "Search by a supported evidence type such as wechat_message, mail_message, attachment, image, runner_artifact, business_record, health_snapshot, or workflow_run.",
                "Use the returned read_api/table/owner pointers for authenticated readback; this tool intentionally does not fetch protected evidence.",
            ],
        }
    return {
        "schema_version": "module_evidence_lookup.v1",
        "ref": ref,
        "module_id": resolved_module_id,
        "matched": bool(matches),
        "matches": matches,
        "readback_plans": [item["readback_plan"] for item in matches],
        "bounded_readback_previews": [item["bounded_readback_preview"] for item in matches if item["bounded_readback_preview"]],
        "not_found": not_found,
        "available_refs": available_refs,
        "supported_evidence_types": list(SUPPORTED_EVIDENCE_TYPES),
        "live_fetch_executed": bool(include_bounded_preview),
        "bounded_preview_executed": bool(include_bounded_preview),
        "note": "Evidence lookup returns manifest pointers, read-only API/DB readback plans, and optional bounded readback previews. It never fetches protected bytes or writes business facts.",
    }


def list_module_anomalies(*, registry: RuntimeRegistry, module_id: str | None = None, severity: str | None = None) -> dict[str, Any]:
    manifests = [get_module_manifest(module_id, registry=registry)] if module_id else _active_module_manifests(registry=registry)
    resolved_module_id = manifests[0]["module_id"] if module_id else None
    rows: list[dict[str, Any]] = []
    _resident_ai_alert_route(registry=registry)  # Reject ambiguous providers.
    attention_read_api = next((
        str(item["read_api"])
        for module in _runtime_manifests(registry=registry)
        if any(str(cap).startswith("attention.notification_policy.")
               for cap in (module.get("capabilities") or {}).get("provides") or [])
        for item in (module.get("agent_context") or {}).get("anomaly_sources") or []
        if item.get("source") == "ERPNext ToDo" and item.get("read_api")
    ), None)
    for manifest in manifests:
        for anomaly in manifest["anomalies"]:
            if severity and anomaly.get("severity") != severity:
                continue
            rows.append(
                {
                    "module_id": manifest["module_id"],
                    "display_name": manifest["display_name"],
                    "contracts": manifest["contracts"],
                    "attention_sources": manifest["attention_sources"],
                    **anomaly,
                    "evidence": {
                        "refs": anomaly.get("evidence_refs") or [],
                        "lookup_tool": "module_get_evidence",
                    },
                    "business_impact": anomaly.get("business_impact"),
                    "handling_entrypoint": anomaly.get("handling_entrypoint") or anomaly.get("read_api"),
                    "current_read_plan": [
                        {
                            "step": "read_existing_source",
                            "entrypoint": anomaly.get("read_api"),
                            "source": anomaly.get("source"),
                        },
                        *([{
                            "step": "check_resident_ai_attention",
                            "entrypoint": attention_read_api,
                            "source": "ERPNext ToDo",
                        }] if attention_read_api else []),
                    ],
                }
            )
    return {
        "schema_version": "module_anomaly_index.v1",
        "module_id": resolved_module_id,
        "severity": severity,
        "count": len(rows),
        "rows": rows,
        "live_fetch_executed": False,
        "source_policy": "Existing module anomaly APIs, Resident AI attention, external-sync status, and dashboard aggregation are reused; no second anomaly rule engine is created.",
    }
