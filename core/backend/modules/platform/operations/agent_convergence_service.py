from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from backend.kernel.runtime.public import repository_root


AGENT_CONVERGENCE_SCHEMA_VERSION = "bizhub-agent-convergence.v1"
AGENT_CONVERGENCE_REGISTRY = "docs/current-contracts/bizhub-agent-convergence.v1.json"

ALLOWED_PHASES = {
    "p1_readonly_mcp",
    "p2_codex_plugin",
    "p3_agent_report_shadow",
    "p4_agent_report_planned",
    "p4_agent_report_shadow",
    "p5_director_planned",
    "p5_director_shadow",
    "p6_safe_fix_planned",
    "p6_safe_fix_shadow",
    "p7_production_agent_mcp",
    "p7_resident_ai_publish",
    "p7_orchestrator_planned",
    "p8_operator_planned",
    "p8_operator_active",
    "p9_business_agent_semantic_active",
    "p10_business_agent_semantic_runtime_active",
}
ALLOWED_ADAPTER_STATUS = {"adapter", "shadow_only", "rollback_only", "retired"}
ALLOWED_CONSUMER_MIGRATION_STATUS = {"adapter", "shadow_only", "canonical", "planned", "retired"}
ALLOWED_WRITE_MODES = {
    "none",
    "workflow_ledger_only",
    "derived_observation_shadow",
    "derived_observation_only",
    "existing_backend_gate_single_writer",
    "delegate_to_existing_backend_gate_single_writer",
}


class AgentConvergenceRegistryError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error": self.code, "message": self.message}


def default_repo_root() -> Path:
    return repository_root()


def registry_path(repo_root: Path | None = None) -> Path:
    return (repo_root or default_repo_root()) / AGENT_CONVERGENCE_REGISTRY


def load_agent_convergence_registry(repo_root: Path | None = None) -> dict[str, Any]:
    path = registry_path(repo_root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise AgentConvergenceRegistryError(
            "agent_convergence_registry_missing",
            f"agent convergence registry not found: {path}",
        ) from exc
    except json.JSONDecodeError as exc:
        raise AgentConvergenceRegistryError(
            "agent_convergence_registry_invalid_json",
            f"agent convergence registry is not valid JSON: {exc}",
        ) from exc

    issues = validate_agent_convergence_registry(payload)
    if issues:
        raise AgentConvergenceRegistryError(
            "agent_convergence_registry_invalid",
            "; ".join(issues),
        )
    return payload


def validate_agent_convergence_registry(payload: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if not isinstance(payload, dict):
        return ["registry must be a JSON object"]
    if payload.get("schema_version") != AGENT_CONVERGENCE_SCHEMA_VERSION:
        issues.append("schema_version must be bizhub-agent-convergence.v1")

    capabilities = payload.get("capabilities")
    if not isinstance(capabilities, list) or not capabilities:
        issues.append("capabilities must be a non-empty list")
        return issues

    seen_ids: set[str] = set()
    for index, item in enumerate(capabilities, start=1):
        if not isinstance(item, dict):
            issues.append(f"capabilities[{index}] must be an object")
            continue
        capability_id = _required_text(item, "id", issues, index)
        if capability_id:
            if capability_id in seen_ids:
                issues.append(f"capabilities[{index}] duplicate id `{capability_id}`")
            seen_ids.add(capability_id)
        _required_text(item, "module", issues, index)
        _required_text(item, "canonical_owner", issues, index)
        _required_text(item, "canonical_contract", issues, index)

        phase = _required_text(item, "phase", issues, index)
        if phase and phase not in ALLOWED_PHASES:
            issues.append(f"{capability_id or index}: unsupported phase `{phase}`")

        formal_write = item.get("formal_write")
        if not isinstance(formal_write, dict):
            issues.append(f"{capability_id or index}: formal_write must be an object")
        else:
            mode = str(formal_write.get("mode") or "")
            if mode not in ALLOWED_WRITE_MODES:
                issues.append(f"{capability_id or index}: unsupported formal_write.mode `{mode}`")
            if formal_write.get("new_mcp_business_write_enabled") is not False:
                issues.append(f"{capability_id or index}: new_mcp_business_write_enabled must be false")
            if formal_write.get("business_fact_tables") and not str(formal_write.get("single_writer_owner") or "").strip():
                issues.append(f"{capability_id or index}: business fact writes require single_writer_owner")

        dual_run = item.get("dual_run")
        if not isinstance(dual_run, dict):
            issues.append(f"{capability_id or index}: dual_run must be an object")
        elif dual_run.get("allowed"):
            if not str(dual_run.get("single_writer_owner") or "").strip():
                issues.append(f"{capability_id or index}: dual_run requires single_writer_owner")
            if not _non_empty_list(dual_run.get("exit_criteria")):
                issues.append(f"{capability_id or index}: dual_run requires exit_criteria")

        adapters = item.get("legacy_adapters")
        if adapters is None:
            adapters = []
        if not isinstance(adapters, list):
            issues.append(f"{capability_id or index}: legacy_adapters must be a list")
            continue
        for adapter_index, adapter in enumerate(adapters, start=1):
            if not isinstance(adapter, dict):
                issues.append(f"{capability_id or index}: legacy_adapters[{adapter_index}] must be an object")
                continue
            status = str(adapter.get("status") or "")
            if status not in ALLOWED_ADAPTER_STATUS:
                issues.append(f"{capability_id or index}: legacy adapter `{adapter.get('name')}` has unsupported status `{status}`")
            if not str(adapter.get("retirement_condition") or "").strip():
                issues.append(f"{capability_id or index}: legacy adapter `{adapter.get('name')}` must declare retirement_condition")
            if not str(adapter.get("owner") or "").strip():
                issues.append(f"{capability_id or index}: legacy adapter `{adapter.get('name')}` must declare owner")

        consumer_migration = item.get("consumer_migration")
        if consumer_migration is None:
            consumer_migration = []
        if adapters and not consumer_migration:
            issues.append(f"{capability_id or index}: legacy adapters require consumer_migration entries")
        if not isinstance(consumer_migration, list):
            issues.append(f"{capability_id or index}: consumer_migration must be a list")
            continue
        for consumer_index, consumer in enumerate(consumer_migration, start=1):
            if not isinstance(consumer, dict):
                issues.append(f"{capability_id or index}: consumer_migration[{consumer_index}] must be an object")
                continue
            consumer_name = str(consumer.get("name") or "").strip()
            status = str(consumer.get("status") or "")
            if not consumer_name:
                issues.append(f"{capability_id or index}: consumer_migration[{consumer_index}] must declare name")
            if status not in ALLOWED_CONSUMER_MIGRATION_STATUS:
                issues.append(f"{capability_id or index}: consumer `{consumer_name or consumer_index}` has unsupported status `{status}`")
            for field in ("owner", "current_source", "target_contract", "retirement_condition"):
                if not str(consumer.get(field) or "").strip():
                    issues.append(f"{capability_id or index}: consumer `{consumer_name or consumer_index}` must declare {field}")

    return issues


def summarize_agent_convergence_registry(payload: dict[str, Any]) -> dict[str, Any]:
    issues = validate_agent_convergence_registry(payload)
    capabilities = payload.get("capabilities") if isinstance(payload, dict) else []
    if not isinstance(capabilities, list):
        capabilities = []

    phase_counts: dict[str, int] = {}
    adapter_counts: dict[str, int] = {}
    consumer_counts: dict[str, int] = {}
    pending: list[str] = []
    business_write_capabilities: list[str] = []
    legacy_consumer_blockers: list[dict[str, str]] = []
    for item in capabilities:
        if not isinstance(item, dict):
            continue
        capability_id = str(item.get("id") or "unknown")
        phase = str(item.get("phase") or "unknown")
        phase_counts[phase] = phase_counts.get(phase, 0) + 1
        if phase.endswith("_planned") or phase == "p4_agent_report_planned":
            pending.append(capability_id)
        formal_write = item.get("formal_write") if isinstance(item.get("formal_write"), dict) else {}
        if formal_write.get("business_fact_tables"):
            business_write_capabilities.append(capability_id)
        for adapter in item.get("legacy_adapters") or []:
            if not isinstance(adapter, dict):
                continue
            status = str(adapter.get("status") or "unknown")
            adapter_counts[status] = adapter_counts.get(status, 0) + 1
        for consumer in item.get("consumer_migration") or []:
            if not isinstance(consumer, dict):
                continue
            status = str(consumer.get("status") or "unknown")
            consumer_counts[status] = consumer_counts.get(status, 0) + 1
            legacy_read = consumer.get("legacy_schema_read") is True or status in {"adapter", "planned"}
            if legacy_read and status not in {"canonical", "retired"}:
                legacy_consumer_blockers.append(
                    {
                        "capability_id": capability_id,
                        "consumer": str(consumer.get("name") or "unknown"),
                        "status": status,
                        "target_contract": str(consumer.get("target_contract") or ""),
                    }
                )

    return {
        "schema_version": AGENT_CONVERGENCE_SCHEMA_VERSION,
        "valid": not issues,
        "issue_count": len(issues),
        "issues": issues,
        "capability_count": len(capabilities),
        "phase_counts": phase_counts,
        "legacy_adapter_counts": adapter_counts,
        "consumer_migration_counts": consumer_counts,
        "legacy_consumer_blocker_count": len(legacy_consumer_blockers),
        "legacy_consumer_blockers": legacy_consumer_blockers,
        "pending_capabilities": pending,
        "business_write_capabilities": business_write_capabilities,
        "new_mcp_business_write_enabled": False,
    }


def find_agent_convergence_capability(payload: dict[str, Any], capability_id: str) -> dict[str, Any]:
    target = capability_id.strip()
    for item in payload.get("capabilities") or []:
        if isinstance(item, dict) and item.get("id") == target:
            return item
    raise AgentConvergenceRegistryError(
        "agent_convergence_capability_not_found",
        f"agent convergence capability not found: {capability_id}",
    )


def _required_text(item: dict[str, Any], field: str, issues: list[str], index: int) -> str:
    value = item.get(field)
    if not isinstance(value, str) or not value.strip():
        issues.append(f"capabilities[{index}] missing `{field}`")
        return ""
    return value.strip()


def _non_empty_list(value: Any) -> bool:
    return isinstance(value, list) and any(str(item or "").strip() for item in value)
