"""Validate vendor-neutral BizHub Agent Protocol artifacts.

This module validates design-time protocol artifacts only. It does not register a
daemon, grant authority, execute an operation, or change a running BizHub
instance.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker


REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "backend" / "contracts" / "bizhub_agent_protocol.v1.schema.json"
EXAMPLE_PATHS = (
    REPO_ROOT / "backend" / "contracts" / "bizhub_agent_handshake.v1.example.json",
    REPO_ROOT / "backend" / "contracts" / "bizhub_agent_operation.v1.example.json",
    REPO_ROOT / "backend" / "contracts" / "bizhub_agent_operation_request.v1.example.json",
    REPO_ROOT / "backend" / "contracts" / "bizhub_agent_operation_result.v1.example.json",
    REPO_ROOT / "backend" / "contracts" / "bizhub_agent_handoff.v1.example.json",
)

READBACK_RISKS = {"business_write", "ops_mutation", "deploy"}
SCOPED_MUTATION_RISKS = {"business_write", "ops_mutation", "deploy"}
IDEMPOTENCY_KEY_RISKS = {"derived_write", "business_write", "ops_mutation", "deploy"}
CONTRACTS_DIR = REPO_ROOT / "backend" / "contracts"


def _path(parts: Any) -> str:
    values = [str(part) for part in parts]
    return ".".join(values) if values else "$"


def _violation(code: str, *, path: str, message: str) -> dict[str, str]:
    return {"code": code, "path": path, "message": message}


def load_agent_protocol_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def _validate_handshake(payload: dict[str, Any], violations: list[dict[str, str]]) -> None:
    handoff = payload.get("handoff") or {}
    if handoff.get("supported") is True and handoff.get("schema_version") != "bizhub.agent-handoff.v1":
        violations.append(
            _violation(
                "supported_handoff_missing_schema",
                path="handoff.schema_version",
                message="a supported handoff implementation must declare its schema version",
            )
        )
    if handoff.get("supported") is False and handoff.get("schema_version") is not None:
        violations.append(
            _violation(
                "unsupported_handoff_claims_schema",
                path="handoff.schema_version",
                message="an unavailable handoff implementation must not claim an active schema",
            )
        )


def _require_controls(
    controls: set[str],
    required: set[str],
    *,
    risk_level: str,
    violations: list[dict[str, str]],
) -> None:
    missing = sorted(required - controls)
    if missing:
        violations.append(
            _violation(
                "operation_missing_risk_controls",
                path="safety.required_controls",
                message=f"{risk_level} operations require controls: {', '.join(missing)}",
            )
        )


def _validate_plan_binding(plan_binding: dict[str, Any], violations: list[dict[str, str]]) -> None:
    required = plan_binding.get("required")
    algorithm = plan_binding.get("digest_algorithm")
    expires = plan_binding.get("expires")
    if required is True and algorithm != "sha256":
        violations.append(
            _violation(
                "required_plan_missing_sha256",
                path="plan_binding.digest_algorithm",
                message="a required plan must use SHA-256 binding",
            )
        )
    if required is False and (algorithm != "not_applicable" or expires is not False):
        violations.append(
            _violation(
                "unused_plan_binding_not_disabled",
                path="plan_binding",
                message="an optional plan must use digest_algorithm=not_applicable and expires=false",
            )
        )


def _validate_operation(payload: dict[str, Any], violations: list[dict[str, str]]) -> None:
    risk_level = payload.get("risk_level")
    owner = payload.get("owner") or {}
    interface = payload.get("interface") or {}
    authorization = payload.get("authorization") or {}
    safety = payload.get("safety") or {}
    plan_binding = payload.get("plan_binding") or {}
    evidence = payload.get("evidence") or {}
    controls = set(safety.get("required_controls") or [])

    bindings = interface.get("bindings") or []
    transports = [str(item.get("transport") or "") for item in bindings]
    if len(transports) != len(set(transports)):
        violations.append(
            _violation(
                "duplicate_transport_binding",
                path="interface.bindings",
                message="each transport may be declared at most once",
            )
        )
    if not any(item.get("status") == "active" for item in bindings):
        violations.append(
            _violation(
                "operation_has_no_active_binding",
                path="interface.bindings",
                message="an operation descriptor requires at least one active binding",
            )
        )
    _validate_plan_binding(plan_binding, violations)

    if risk_level == "read_only":
        read_only_expectations = {
            "destructive": False,
            "idempotent": True,
        }
        for field, expected in read_only_expectations.items():
            if safety.get(field) is not expected:
                violations.append(
                    _violation(
                        "read_only_operation_not_safe",
                        path=f"safety.{field}",
                        message=f"read-only operations require {field}={expected!r}",
                    )
                )
        if controls:
            violations.append(
                _violation(
                    "read_only_operation_claims_mutation_controls",
                    path="safety.required_controls",
                    message="read-only operations must not claim mutation controls",
                )
            )
        if plan_binding.get("required") is not False:
            violations.append(
                _violation(
                    "read_only_operation_requires_plan",
                    path="plan_binding.required",
                    message="read-only operations must not require a mutating plan",
                )
            )
        if authorization.get("approval_mode") != "none":
            violations.append(
                _violation(
                    "read_only_operation_requires_approval",
                    path="authorization.approval_mode",
                    message="read-only operations must not claim mutation approval",
                )
            )

    if risk_level == "derived_write":
        if safety.get("idempotent") is not True:
            violations.append(
                _violation(
                    "derived_write_not_idempotent",
                    path="safety.idempotent",
                    message="derived writes must be idempotent",
                )
            )
        if evidence.get("audit_record_required") is not True:
            violations.append(
                _violation(
                    "derived_write_missing_audit",
                    path="evidence.audit_record_required",
                    message="derived writes require an audit record",
                )
            )

    if risk_level == "code_change":
        _require_controls(controls, {"diff", "tests"}, risk_level=risk_level, violations=violations)
        if safety.get("execution_mode") != "isolated_worktree":
            violations.append(
                _violation(
                    "code_change_not_isolated",
                    path="safety.execution_mode",
                    message="code changes must run in an isolated worktree",
                )
            )

    if risk_level == "business_write":
        _require_controls(controls, {"preview", "readback"}, risk_level=risk_level, violations=violations)
        if owner.get("delegation") != "required" or safety.get("execution_mode") != "owner_delegation":
            violations.append(
                _violation(
                    "business_write_not_owner_delegated",
                    path="owner.delegation",
                    message="business writes must delegate to the registered Owner",
                )
            )
        if evidence.get("source_refs_required") is not True:
            violations.append(
                _violation(
                    "business_write_missing_source_evidence",
                    path="evidence.source_refs_required",
                    message="business writes require source evidence references",
                )
            )
        if safety.get("idempotent") is not True:
            violations.append(
                _violation(
                    "business_write_not_idempotent",
                    path="safety.idempotent",
                    message="business writes require idempotent Owner apply semantics",
                )
            )

    if risk_level == "ops_mutation":
        _require_controls(controls, {"before_state", "readback"}, risk_level=risk_level, violations=violations)
        if safety.get("destructive") is True and plan_binding.get("required") is not True:
            violations.append(
                _violation(
                    "destructive_ops_missing_plan",
                    path="plan_binding.required",
                    message="destructive operations mutations require a bound plan",
                )
            )

    if risk_level == "deploy":
        _require_controls(
            controls,
            {"backup", "immutable_artifact", "health_check", "readback", "rollback"},
            risk_level=risk_level,
            violations=violations,
        )
        if plan_binding.get("required") is not True:
            violations.append(
                _violation(
                    "deploy_missing_plan_binding",
                    path="plan_binding.required",
                    message="deploy operations require a SHA-256-bound plan",
                )
            )
        if authorization.get("approval_mode") != "explicit":
            violations.append(
                _violation(
                    "deploy_missing_explicit_approval",
                    path="authorization.approval_mode",
                    message="deploy operations require explicit approval",
                )
            )

    if risk_level in SCOPED_MUTATION_RISKS:
        if not authorization.get("required_scopes"):
            violations.append(
                _violation(
                    "scoped_mutation_missing_scope",
                    path="authorization.required_scopes",
                    message=f"{risk_level} operations require at least one explicit scope",
                )
            )
        if authorization.get("approval_mode") == "none":
            violations.append(
                _violation(
                    "scoped_mutation_missing_approval_policy",
                    path="authorization.approval_mode",
                    message=f"{risk_level} operations require policy or explicit approval",
                )
            )

    if risk_level in {"business_write", "ops_mutation", "deploy"} and evidence.get("audit_record_required") is not True:
        violations.append(
            _violation(
                "governed_mutation_missing_audit",
                path="evidence.audit_record_required",
                message=f"{risk_level} operations require an audit record",
            )
        )


def resolve_operation_data_schema(schema_ref: Any) -> dict[str, Any] | None:
    reference = str(schema_ref or "")
    base_ref, separator, fragment = reference.partition("#")
    for schema_path in CONTRACTS_DIR.glob("*.schema.json"):
        candidate = json.loads(schema_path.read_text(encoding="utf-8"))
        if candidate.get("$id") != base_ref:
            continue
        schema: Any = candidate
        if separator:
            if not fragment.startswith("/"):
                return None
            for raw_part in fragment.removeprefix("/").split("/"):
                part = raw_part.replace("~1", "/").replace("~0", "~")
                if not isinstance(schema, dict) or part not in schema:
                    return None
                schema = schema[part]
        if isinstance(schema, dict):
            break
        return None
    else:
        return None
    return schema


def _validate_data_contract(
    payload: Any,
    schema_ref: Any,
    *,
    path: str,
    violations: list[dict[str, str]],
) -> None:
    schema = resolve_operation_data_schema(schema_ref)
    if schema is None:
        violations.append(
            _violation(
                "unresolved_operation_data_schema",
                path=path,
                message=f"the design-time validator cannot resolve operation data schema {schema_ref!r}",
            )
        )
        return
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    for error in sorted(validator.iter_errors(payload), key=lambda item: list(item.absolute_path)):
        suffix = _path(error.absolute_path)
        violations.append(
            _violation(
                "operation_data_schema_violation",
                path=path if suffix == "$" else f"{path}.{suffix}",
                message=error.message,
            )
        )


def validate_operation_request_for_descriptor(
    request: dict[str, Any],
    operation: dict[str, Any],
) -> dict[str, Any]:
    """Validate an invocation envelope against one operation descriptor.

    This remains a design-time helper. It resolves no credentials and invokes no
    operation; adapters must perform the same checks against the live registry.
    """

    violations = list(validate_agent_protocol_artifact(request)["violations"])
    operation_validation = validate_agent_protocol_artifact(operation)
    if operation_validation["status"] != "ok":
        violations.append(
            _violation(
                "invalid_operation_descriptor",
                path="operation",
                message="the operation descriptor must pass protocol validation before request binding",
            )
        )
    if request.get("operation_id") != operation.get("operation_id"):
        violations.append(
            _violation(
                "request_operation_mismatch",
                path="operation_id",
                message="the request operation_id does not match the descriptor",
            )
        )
    if request.get("operation_version") != operation.get("operation_version"):
        violations.append(
            _violation(
                "request_operation_version_mismatch",
                path="operation_version",
                message="the request operation_version does not match the descriptor",
            )
        )

    risk_level = operation.get("risk_level")
    authorization = operation.get("authorization") or {}
    safety = operation.get("safety") or {}
    controls = set(safety.get("required_controls") or [])
    plan_binding = operation.get("plan_binding") or {}

    if authorization.get("approval_mode") != "none" and not request.get("authorization_ref"):
        violations.append(
            _violation(
                "request_missing_authorization_ref",
                path="authorization_ref",
                message="this operation requires an authorization reference",
            )
        )
    if risk_level in IDEMPOTENCY_KEY_RISKS and not request.get("idempotency_key"):
        violations.append(
            _violation(
                "request_missing_idempotency_key",
                path="idempotency_key",
                message=f"{risk_level} requests require an idempotency key",
            )
        )
    if "preview" in controls and request.get("dry_run") is False and not request.get("preview_ref"):
        violations.append(
            _violation(
                "request_missing_preview_ref",
                path="preview_ref",
                message="an apply request for this operation must reference its preview",
            )
        )
    if plan_binding.get("required") is True and not request.get("plan_digest"):
        violations.append(
            _violation(
                "request_missing_plan_digest",
                path="plan_digest",
                message="this operation requires a SHA-256-bound plan digest",
            )
        )
    interface = operation.get("interface") or {}
    _validate_data_contract(
        request.get("input"),
        interface.get("input_data_schema_ref"),
        path="input",
        violations=violations,
    )

    return {
        "schema_version": "bizhub.agent-operation-request-binding-validation.v1",
        "operation_id": request.get("operation_id"),
        "status": "ok" if not violations else "error",
        "violations": violations,
    }


def validate_operation_result_for_descriptor(
    result: dict[str, Any],
    operation: dict[str, Any],
) -> dict[str, Any]:
    """Validate a result envelope and its operation-specific data payload."""

    violations = list(validate_agent_protocol_artifact(result)["violations"])
    operation_validation = validate_agent_protocol_artifact(operation)
    if operation_validation["status"] != "ok":
        violations.append(
            _violation(
                "invalid_operation_descriptor",
                path="operation",
                message="the operation descriptor must pass protocol validation before result binding",
            )
        )
    if result.get("operation_id") != operation.get("operation_id"):
        violations.append(
            _violation(
                "result_operation_mismatch",
                path="operation_id",
                message="the result operation_id does not match the descriptor",
            )
        )
    if result.get("operation_version") != operation.get("operation_version"):
        violations.append(
            _violation(
                "result_operation_version_mismatch",
                path="operation_version",
                message="the result operation_version does not match the descriptor",
            )
        )

    operation_risk = operation.get("risk_level")
    result_status = result.get("status")
    mutation = result.get("mutation")
    plan_binding = operation.get("plan_binding") or {}

    if operation_risk == "read_only" and mutation is not None:
        violations.append(
            _violation(
                "read_only_operation_result_has_mutation",
                path="mutation",
                message="a read-only operation result must set mutation=null",
            )
        )
    if operation_risk != "read_only" and result_status == "ok" and mutation is None:
        violations.append(
            _violation(
                "successful_operation_missing_mutation",
                path="mutation",
                message=f"a successful {operation_risk} result requires a mutation record",
            )
        )
    if mutation is not None and mutation.get("risk_level") != operation_risk:
        violations.append(
            _violation(
                "result_mutation_risk_mismatch",
                path="mutation.risk_level",
                message="result mutation risk must match the operation descriptor risk",
            )
        )
    if (
        result_status == "ok"
        and operation_risk in READBACK_RISKS
        and mutation is not None
        and mutation.get("readback_status") != "verified"
    ):
        violations.append(
            _violation(
                "successful_mutation_missing_verified_readback",
                path="mutation.readback_status",
                message=f"a successful {operation_risk} result requires verified readback",
            )
        )
    if result_status == "planned" and plan_binding.get("required") is True:
        if mutation is None:
            violations.append(
                _violation(
                    "planned_result_missing_mutation",
                    path="mutation",
                    message="a plan-required operation must return its mutation plan metadata",
                )
            )
        elif not mutation.get("plan_digest"):
            violations.append(
                _violation(
                    "planned_result_missing_plan_digest",
                    path="mutation.plan_digest",
                    message="a plan-required operation must return its bound plan digest",
                )
            )
    interface = operation.get("interface") or {}
    _validate_data_contract(
        result.get("data"),
        interface.get("result_data_schema_ref"),
        path="data",
        violations=violations,
    )
    return {
        "schema_version": "bizhub.agent-operation-result-binding-validation.v1",
        "operation_id": result.get("operation_id"),
        "status": "ok" if not violations else "error",
        "violations": violations,
    }


def _validate_handoff(payload: dict[str, Any], violations: list[dict[str, str]]) -> None:
    changes = payload.get("changes") or {}
    if changes.get("working_tree_dirty") and not changes.get("changed_files"):
        violations.append(
            _violation(
                "dirty_handoff_missing_changed_files",
                path="changes.changed_files",
                message="a dirty worktree handoff must enumerate changed files",
            )
        )

    for index, mutation in enumerate(payload.get("mutations") or []):
        risk_level = mutation.get("risk_level")
        if (
            mutation.get("status") == "applied"
            and risk_level in READBACK_RISKS
            and mutation.get("readback_status") != "verified"
        ):
            violations.append(
                _violation(
                    "applied_handoff_mutation_missing_readback",
                    path=f"mutations.{index}.readback_status",
                    message=f"an applied {risk_level} mutation must carry verified readback before handoff",
                )
            )
        if risk_level == "deploy" and not mutation.get("plan_digest"):
            violations.append(
                _violation(
                    "deploy_handoff_mutation_missing_plan",
                    path=f"mutations.{index}.plan_digest",
                    message="a deploy mutation must carry its bound plan digest",
                )
            )

    data_handling = payload.get("data_handling") or {}
    if data_handling.get("full_production_database_exported") and not (
        data_handling.get("authorization_ref") and data_handling.get("cleanup_readback_ref")
    ):
        violations.append(
            _violation(
                "production_database_export_missing_governance",
                path="data_handling",
                message="an authorized full production database export requires authority and cleanup readback",
            )
        )

    for index, action in enumerate(payload.get("next_actions") or []):
        if action.get("risk_level") in SCOPED_MUTATION_RISKS and not action.get("required_scope"):
            violations.append(
                _violation(
                    "mutating_next_action_missing_scope",
                    path=f"next_actions.{index}.required_scope",
                    message=f"a {action.get('risk_level')} next action requires an explicit scope",
                )
            )


def validate_agent_protocol_artifact(payload: dict[str, Any]) -> dict[str, Any]:
    violations: list[dict[str, str]] = []
    validator = Draft202012Validator(load_agent_protocol_schema(), format_checker=FormatChecker())
    for error in sorted(validator.iter_errors(payload), key=lambda item: list(item.absolute_path)):
        violations.append(
            _violation(
                "schema_violation",
                path=_path(error.absolute_path),
                message=error.message,
            )
        )

    schema_version = payload.get("schema_version")
    if schema_version == "bizhub.agent-handshake.v1":
        _validate_handshake(payload, violations)
    elif schema_version == "bizhub.agent-operation.v1":
        _validate_operation(payload, violations)
    elif schema_version == "bizhub.agent-handoff.v1":
        _validate_handoff(payload, violations)

    return {
        "schema_version": "bizhub.agent-protocol-validation.v1",
        "artifact_schema_version": schema_version,
        "status": "ok" if not violations else "error",
        "violations": violations,
    }


def validate_agent_protocol_examples() -> dict[str, Any]:
    results = []
    for path in EXAMPLE_PATHS:
        payload = json.loads(path.read_text(encoding="utf-8"))
        results.append({"path": str(path.relative_to(REPO_ROOT)), **validate_agent_protocol_artifact(payload)})
    return {
        "schema_version": "bizhub.agent-protocol-example-suite.v1",
        "status": "ok" if all(item["status"] == "ok" for item in results) else "error",
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate BizHub Agent Protocol v1 artifacts.")
    parser.add_argument("paths", nargs="*", type=Path, help="JSON artifacts to validate")
    parser.add_argument("--examples", action="store_true", help="Validate the canonical synthetic examples")
    args = parser.parse_args()

    if args.examples or not args.paths:
        report = validate_agent_protocol_examples()
    else:
        results = []
        for path in args.paths:
            payload = json.loads(path.read_text(encoding="utf-8"))
            results.append({"path": str(path), **validate_agent_protocol_artifact(payload)})
        report = {
            "schema_version": "bizhub.agent-protocol-validation-suite.v1",
            "status": "ok" if all(item["status"] == "ok" for item in results) else "error",
            "results": results,
        }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
