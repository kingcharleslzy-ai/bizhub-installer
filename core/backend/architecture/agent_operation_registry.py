"""Project a small read-only Operation Registry from existing MCP tools.

The Registry describes existing authorities and bindings.  It does not execute
an operation, add an MCP tool, expose HTTP, or grant a mutation capability.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from jsonschema import Draft202012Validator, FormatChecker

from backend.architecture.agent_protocol_contract import (
    resolve_operation_data_schema,
    validate_agent_protocol_artifact,
)
from backend.architecture.profile_registry import registry_files
from backend.kernel.profile_registry import RuntimeRegistry, RuntimeRegistryError, digest_json
from backend.modules.platform.agent_interface.bizhub_mcp_service import (
    TOOL_SCHEMA_VERSION,
    BizhubMcpService,
)


REGISTRY_SCHEMA_VERSION = "bizhub.agent-operation-registry.v1"
REGISTRY_VERSION = "1.0.0-draft.2"
REGISTRY_SCHEMA_PATH = (
    Path(__file__).resolve().parents[1]
    / "contracts"
    / "bizhub_readonly_operation_registry.v1.schema.json"
)
DATA_SCHEMA_BASE = "bizhub://contracts/read-only-operation-data.v1"
PROFILE_WITHOUT_OPERATIONS = "operation_registry_profile_without_mcp_tools"
ALLOWED_ROLES = ("observer", "solution", "builder", "inspector", "operator", "runtime")


class AgentOperationRegistryError(RuntimeError):
    """Fail-closed error raised when an existing tool cannot be described safely."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class OperationProjection:
    tool_name: str
    operation_id: str
    module_id: str | None
    kind: str
    required_scope: str
    input_schema_name: str
    result_schema_name: str


OPERATION_PROJECTIONS = (
    OperationProjection(
        "docs_search_contracts",
        "docs.search_contracts",
        None,
        "query",
        "docs.read",
        "docs_search_contracts_input",
        "docs_search_contracts_result",
    ),
    OperationProjection(
        "live_read_health",
        "live_read.health",
        None,
        "inspect",
        "system.read",
        "live_read_health_input",
        "live_read_health_result",
    ),
    OperationProjection(
        "ops_find_related_scripts",
        "ops.find_related_scripts",
        None,
        "query",
        "system.read",
        "ops_find_related_scripts_input",
        "ops_find_related_scripts_result",
    ),
    OperationProjection(
        "ops_get_registered_script",
        "ops.get_registered_script",
        None,
        "inspect",
        "system.read",
        "ops_get_registered_script_input",
        "ops_get_registered_script_result",
    ),
)


def _schema_ref(name: str) -> str:
    return f"{DATA_SCHEMA_BASE}#/$defs/{name}"


def _build_descriptor(spec: OperationProjection, tool: dict[str, Any]) -> dict[str, Any]:
    input_schema_ref = _schema_ref(spec.input_schema_name)
    result_schema_ref = _schema_ref(spec.result_schema_name)
    expected_input_schema = resolve_operation_data_schema(input_schema_ref)
    if expected_input_schema != tool.get("input_schema"):
        raise AgentOperationRegistryError(
            "operation_input_schema_drift",
            f"{spec.tool_name} input schema differs from {input_schema_ref}",
        )
    if resolve_operation_data_schema(result_schema_ref) is None:
        raise AgentOperationRegistryError(
            "operation_result_schema_missing",
            f"cannot resolve {result_schema_ref}",
        )
    if tool.get("read_only") is not True or tool.get("destructive") is True:
        raise AgentOperationRegistryError(
            "operation_tool_not_read_only",
            f"{spec.tool_name} is not a safe read-only tool",
        )
    if tool.get("migration_status") != "active":
        raise AgentOperationRegistryError(
            "operation_tool_not_active",
            f"{spec.tool_name} is not active",
        )

    descriptor = {
        "schema_version": "bizhub.agent-operation.v1",
        "operation_id": spec.operation_id,
        "operation_version": "1.0.0",
        "title": str(tool.get("title") or spec.operation_id),
        "summary": str(tool.get("description") or spec.operation_id),
        "kind": spec.kind,
        "risk_level": "read_only",
        "owner": {
            "module_id": spec.module_id,
            "authority": str(tool.get("canonical_owner") or ""),
            "delegation": "none",
        },
        "interface": {
            "input_data_schema_ref": input_schema_ref,
            "result_data_schema_ref": result_schema_ref,
            "bindings": [
                {
                    "transport": "cli",
                    "status": "active",
                    "executable": ".venv/bin/python",
                    "arguments": [
                        "scripts/bizhub_mcp.py",
                        "--profile",
                        "live-readonly",
                        "invoke-operation",
                    ],
                    "input_mode": "stdin-json",
                },
                {
                    "transport": "mcp",
                    "status": "active",
                    "server_id": "bizhub-mcp",
                    "tool_name": spec.tool_name,
                }
            ],
        },
        "authorization": {
            "allowed_roles": list(ALLOWED_ROLES),
            "required_scopes": [spec.required_scope],
            "approval_mode": "none",
        },
        "safety": {
            "destructive": False,
            "idempotent": bool(tool.get("idempotent")),
            "required_controls": [],
            "direct_sql_allowed": False,
            "arbitrary_runtime_command_allowed": False,
            "production_self_modify_allowed": False,
            "execution_mode": "registered_operation",
        },
        "plan_binding": {
            "required": False,
            "digest_algorithm": "not_applicable",
            "expires": False,
        },
        "evidence": {
            "trace_id_required": True,
            "source_refs_required": False,
            "audit_record_required": False,
        },
    }
    validation = validate_agent_protocol_artifact(descriptor)
    if validation["status"] != "ok":
        raise AgentOperationRegistryError(
            "operation_descriptor_invalid",
            json.dumps(validation["violations"], ensure_ascii=False, sort_keys=True),
        )
    return descriptor


def validate_readonly_operation_registry(
    payload: dict[str, Any],
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    violations: list[dict[str, str]] = []
    schema = json.loads(REGISTRY_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    for error in sorted(validator.iter_errors(payload), key=lambda item: list(item.absolute_path)):
        path = ".".join(str(part) for part in error.absolute_path) or "$"
        violations.append({"code": "schema_violation", "path": path, "message": error.message})

    operations = payload.get("operations") or []
    operation_ids = [str(item.get("operation_id") or "") for item in operations]
    if len(operation_ids) != len(set(operation_ids)):
        violations.append(
            {
                "code": "duplicate_operation_id",
                "path": "operations",
                "message": "operation_id values must be unique",
            }
        )
    source = payload.get("source") or {}
    if source.get("operation_count") != len(operations):
        violations.append(
            {
                "code": "operation_count_mismatch",
                "path": "source.operation_count",
                "message": "operation_count must match operations",
            }
        )

    active_module_ids: set[str] = set()
    try:
        runtime_registry = RuntimeRegistry.load(
            (repo_root or Path(__file__).resolve().parents[2]).resolve(),
            files=registry_files(source.get("profile_id")),
        )
    except RuntimeRegistryError as exc:
        violations.append({"code": exc.code, "path": "source.profile_id", "message": exc.message})
    else:
        active_module_ids = {
            str(item.get("module_id") or "")
            for item in runtime_registry.profile_lock.get("modules") or []
        }

    tool_names: list[str] = []
    for index, operation in enumerate(operations):
        validation = validate_agent_protocol_artifact(operation)
        for item in validation["violations"]:
            violations.append({**item, "path": f"operations.{index}.{item['path']}"})
        if operation.get("risk_level") != "read_only":
            violations.append(
                {
                    "code": "registry_operation_not_read_only",
                    "path": f"operations.{index}.risk_level",
                    "message": "this registry accepts read-only operations only",
                }
            )
        module_id = (operation.get("owner") or {}).get("module_id")
        if module_id is not None and module_id not in active_module_ids:
            violations.append(
                {
                    "code": "operation_owner_module_not_in_profile",
                    "path": f"operations.{index}.owner.module_id",
                    "message": f"module_id {module_id!r} is not active in the current Profile Lock",
                }
            )
        bindings = (operation.get("interface") or {}).get("bindings") or []
        cli_bindings = [binding for binding in bindings if binding.get("transport") == "cli"]
        mcp_bindings = [binding for binding in bindings if binding.get("transport") == "mcp"]
        if (
            len(bindings) != 2
            or len(cli_bindings) != 1
            or cli_bindings[0].get("status") != "active"
            or cli_bindings[0].get("executable") != ".venv/bin/python"
            or cli_bindings[0].get("arguments")
            != ["scripts/bizhub_mcp.py", "--profile", "live-readonly", "invoke-operation"]
            or cli_bindings[0].get("input_mode") != "stdin-json"
            or len(mcp_bindings) != 1
            or mcp_bindings[0].get("status") != "active"
        ):
            violations.append(
                {
                    "code": "registry_operation_binding_out_of_scope",
                    "path": f"operations.{index}.interface.bindings",
                    "message": "this phase requires one active shared-request CLI binding and one existing active MCP binding",
                }
            )
        elif mcp_bindings[0].get("tool_name"):
            tool_names.append(str(mcp_bindings[0]["tool_name"]))
        interface = operation.get("interface") or {}
        for field in ("input_data_schema_ref", "result_data_schema_ref"):
            if resolve_operation_data_schema(interface.get(field)) is None:
                violations.append(
                    {
                        "code": "operation_data_schema_unresolved",
                        "path": f"operations.{index}.interface.{field}",
                        "message": f"cannot resolve {interface.get(field)!r}",
                    }
                )
    if len(tool_names) != len(set(tool_names)):
        violations.append(
            {
                "code": "duplicate_mcp_tool_binding",
                "path": "operations",
                "message": "each MCP tool may be registered once",
            }
        )

    return {
        "schema_version": "bizhub.agent-operation-registry-validation.v1",
        "status": "ok" if not violations else "error",
        "violations": violations,
    }


def build_readonly_operation_registry(
    *,
    repo_root: Path,
    profile_id: str | None,
) -> dict[str, Any]:
    root = repo_root.resolve()
    try:
        profile_tools = RuntimeRegistry.load(root, files=registry_files(profile_id)).mcp_tool_declarations()
    except RuntimeRegistryError as exc:
        raise AgentOperationRegistryError(exc.code, exc.message) from exc
    specs = [spec for spec in OPERATION_PROJECTIONS if spec.tool_name in profile_tools]
    if not specs:
        raise AgentOperationRegistryError(
            PROFILE_WITHOUT_OPERATIONS,
            f"Profile {profile_id!r} enables no module declaring these read-only MCP tools",
        )
    service = BizhubMcpService(repo_root=root, profile="live-readonly")
    tools = {item["name"]: item for item in service.list_tools()}
    selected_tools: list[dict[str, Any]] = []
    operations: list[dict[str, Any]] = []
    for spec in specs:
        tool = tools.get(spec.tool_name)
        if tool is None:
            raise AgentOperationRegistryError(
                "operation_tool_missing",
                f"existing MCP tool is missing: {spec.tool_name}",
            )
        selected_tools.append(tool)
        operations.append(_build_descriptor(spec, tool))

    registry = {
        "schema_version": REGISTRY_SCHEMA_VERSION,
        "registry_version": REGISTRY_VERSION,
        "source": {
            "kind": "existing_mcp_projection",
            "profile_id": profile_id,
            "server_id": "bizhub-mcp",
            "descriptor_profile": "live-readonly",
            "tool_schema_version": TOOL_SCHEMA_VERSION,
            "selected_tool_digest": f"sha256:{digest_json(selected_tools)}",
            "operation_count": len(operations),
        },
        "operations": operations,
    }
    validation = validate_readonly_operation_registry(registry, repo_root=root)
    if validation["status"] != "ok":
        raise AgentOperationRegistryError(
            "operation_registry_invalid",
            json.dumps(validation["violations"], ensure_ascii=False, sort_keys=True),
        )
    return registry


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print the existing BizHub read-only Operation Registry as JSON.")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--profile", required=True, help="Profile id: backend/profiles/<id>.lock.json")
    args = parser.parse_args(argv)
    try:
        registry = build_readonly_operation_registry(repo_root=args.repo_root, profile_id=args.profile)
    except AgentOperationRegistryError as exc:
        print(
            json.dumps({"status": "error", "code": exc.code, "message": exc.message}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2
    print(json.dumps(registry, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
