"""Invoke one registered read-only Agent Operation through existing BizHub tools.

The invocation layer validates the shared Operation Request, resolves the
existing MCP binding from the Operation Registry, delegates to the existing
``BizhubMcpService`` implementation, and returns the shared Operation Result.
It does not add business logic, a tool, a writer, or another authority.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.architecture.agent_operation_registry import (
    AgentOperationRegistryError,
    build_readonly_operation_registry,
)
from backend.architecture.agent_protocol_contract import (
    validate_operation_request_for_descriptor,
    validate_operation_result_for_descriptor,
)
from backend.architecture.runtime_startup import declared_profile_id
from backend.modules.platform.agent_interface.bizhub_mcp_service import BizhubMcpService


MCP_OPERATION_REQUEST_META_KEY = "bizhub/operationRequest"


class AgentOperationInvocationError(RuntimeError):
    """Fail-closed error raised before or during a registered invocation."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "bizhub.agent-operation-invocation-error.v1",
            "status": "error",
            "code": self.code,
            "message": self.message,
        }


def _resolve_operation(
    request: dict[str, Any],
    *,
    repo_root: Path,
    profile_id: str | None,
) -> dict[str, Any]:
    try:
        registry = build_readonly_operation_registry(
            repo_root=repo_root,
            profile_id=profile_id,
        )
    except AgentOperationRegistryError as exc:
        raise AgentOperationInvocationError(exc.code, exc.message) from exc

    matches = [
        operation
        for operation in registry["operations"]
        if operation.get("operation_id") == request.get("operation_id")
    ]
    if len(matches) != 1:
        raise AgentOperationInvocationError(
            "operation_not_registered",
            f"operation_id {request.get('operation_id')!r} is not registered exactly once",
        )
    return matches[0]


def _active_mcp_tool_name(operation: dict[str, Any]) -> str:
    bindings = [
        binding
        for binding in (operation.get("interface") or {}).get("bindings") or []
        if binding.get("transport") == "mcp" and binding.get("status") == "active"
    ]
    if len(bindings) != 1 or not bindings[0].get("tool_name"):
        raise AgentOperationInvocationError(
            "operation_mcp_binding_invalid",
            "registered operation must have exactly one active MCP tool binding",
        )
    return str(bindings[0]["tool_name"])


def build_readonly_operation_result(
    request: dict[str, Any],
    operation: dict[str, Any],
    tool_payload: Any,
) -> dict[str, Any]:
    """Wrap existing tool data in the transport-neutral Result envelope."""

    result = {
        "schema_version": "bizhub.agent-operation-result.v1",
        "operation_id": operation["operation_id"],
        "operation_version": operation["operation_version"],
        "trace_id": request["trace_id"],
        "status": "ok",
        "data": tool_payload,
        "evidence_refs": [],
        "diagnostics": [],
        "mutation": None,
    }
    validation = validate_operation_result_for_descriptor(result, operation)
    if validation["status"] != "ok":
        raise AgentOperationInvocationError(
            "operation_result_invalid",
            json.dumps(validation["violations"], ensure_ascii=False, sort_keys=True),
        )
    return result


def invoke_readonly_operation(
    request: dict[str, Any],
    *,
    repo_root: Path,
    service: BizhubMcpService | None = None,
    profile_id: str | None = None,
    expected_mcp_tool_name: str | None = None,
) -> dict[str, Any]:
    """Validate and invoke one read-only operation through its existing tool."""

    root = repo_root.resolve()
    operation = _resolve_operation(request, repo_root=root, profile_id=profile_id or declared_profile_id())
    validation = validate_operation_request_for_descriptor(request, operation)
    if validation["status"] != "ok":
        raise AgentOperationInvocationError(
            "operation_request_invalid",
            json.dumps(validation["violations"], ensure_ascii=False, sort_keys=True),
        )

    tool_name = _active_mcp_tool_name(operation)
    if expected_mcp_tool_name is not None and expected_mcp_tool_name != tool_name:
        raise AgentOperationInvocationError(
            "operation_mcp_tool_mismatch",
            f"request resolves to {tool_name!r}, not {expected_mcp_tool_name!r}",
        )

    active_service = service or BizhubMcpService(repo_root=root, profile="live-readonly")
    if active_service.profile != "live-readonly":
        raise AgentOperationInvocationError(
            "operation_service_profile_invalid",
            "read-only Agent Operations require the live-readonly MCP profile",
        )
    tool_payload = active_service.call_tool(tool_name, request["input"])
    return build_readonly_operation_result(request, operation, tool_payload)
