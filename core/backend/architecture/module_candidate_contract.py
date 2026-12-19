"""Validate an Agent-generated BizHub module candidate before any build or install."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator


MODULE_CANDIDATE_SCHEMA_VERSION = "bizhub.module-candidate.v1"
REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = REPO_ROOT / "backend" / "contracts" / "bizhub_module_candidate.v1.schema.json"

READ_ONLY_REQUIRED_TESTS = frozenset(
    {"manifest", "dependency", "synthetic_success", "authorization", "readback", "disabled_boot"}
)
WRITER_REQUIRED_TESTS = frozenset(
    {
        *READ_ONLY_REQUIRED_TESTS,
        "replay",
        "tamper",
        "concurrency",
        "migration",
        "backup_restore",
        "rollback",
    }
)


def _path(parts: Any) -> str:
    values = [str(part) for part in parts]
    return ".".join(values) if values else "$"


def _violation(code: str, *, path: str, message: str) -> dict[str, str]:
    return {"code": code, "path": path, "message": message}


def load_module_candidate_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def validate_module_candidate(payload: dict[str, Any]) -> dict[str, Any]:
    violations: list[dict[str, str]] = []
    validator = Draft202012Validator(load_module_candidate_schema())
    for error in sorted(validator.iter_errors(payload), key=lambda item: list(item.absolute_path)):
        violations.append(
            _violation(
                "schema_violation",
                path=_path(error.absolute_path),
                message=error.message,
            )
        )

    manifest = payload.get("module_manifest") or {}
    package = payload.get("package") or {}
    ownership = payload.get("ownership") or {}
    action_contracts = payload.get("action_contracts") or []
    tests = payload.get("tests") or {}
    governance = manifest.get("governance") or {}
    module_id = manifest.get("module_id")

    package_id = package.get("package_id")
    if package_id:
        if manifest.get("source") == "customer_private" and isinstance(module_id, str):
            expected_backend = f"backend.modules.{module_id}"
        else:
            expected_backend = f"backend.modules.{package_id}"
        expected_public = f"{expected_backend}.public"
        if package.get("backend_package") != expected_backend:
            violations.append(
                _violation(
                    "backend_package_mismatch",
                    path="package.backend_package",
                    message=f"expected {expected_backend}",
                )
            )
        if package.get("public_api") != expected_public:
            violations.append(
                _violation(
                    "public_api_mismatch",
                    path="package.public_api",
                    message=f"expected {expected_public}",
                )
            )

    dependencies = set(manifest.get("dependencies") or [])
    if module_id and module_id in dependencies:
        violations.append(
            _violation(
                "self_dependency",
                path="module_manifest.dependencies",
                message="a module cannot depend on itself",
            )
        )

    manifest_actions = [str(item.get("action_id") or "") for item in manifest.get("actions") or []]
    contract_actions = [str(item.get("action_id") or "") for item in action_contracts]
    if len(manifest_actions) != len(set(manifest_actions)):
        violations.append(
            _violation(
                "duplicate_manifest_action",
                path="module_manifest.actions",
                message="action ids must be unique",
            )
        )
    if len(contract_actions) != len(set(contract_actions)):
        violations.append(
            _violation(
                "duplicate_action_contract",
                path="action_contracts",
                message="action contract ids must be unique",
            )
        )
    if set(manifest_actions) != set(contract_actions):
        violations.append(
            _violation(
                "action_contract_mismatch",
                path="action_contracts",
                message="manifest actions and typed action contracts must match exactly",
            )
        )

    writer = governance.get("formal_writer")
    owned_tables = ownership.get("tables") or []
    owned_record_types = ownership.get("record_types") or []
    if writer == "none" and (owned_tables or owned_record_types or action_contracts):
        violations.append(
            _violation(
                "read_only_module_claims_writer_assets",
                path="ownership",
                message="a read-only module cannot own tables, formal record types, or actions",
            )
        )
    if writer in {"module_owner", "delegated_owner"} and not (
        owned_tables and owned_record_types and action_contracts
    ):
        violations.append(
            _violation(
                "writer_module_missing_owner_contract",
                path="ownership",
                message="a writer module requires tables, record types, and typed action contracts",
            )
        )

    declared_tests = set(tests.get("categories") or [])
    required_tests = READ_ONLY_REQUIRED_TESTS if writer == "none" else WRITER_REQUIRED_TESTS
    missing_tests = sorted(required_tests - declared_tests)
    if missing_tests:
        violations.append(
            _violation(
                "required_test_category_missing",
                path="tests.categories",
                message=f"missing required categories: {', '.join(missing_tests)}",
            )
        )

    return {
        "schema_version": "bizhub.module-candidate-validation.v1",
        "candidate_schema_version": payload.get("schema_version"),
        "module_id": module_id,
        "status": "ok" if not violations else "error",
        "violations": violations,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    payload = json.loads(args.candidate.read_text(encoding="utf-8"))
    result = validate_module_candidate(payload)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 1 if args.check and result["status"] != "ok" else 0


if __name__ == "__main__":
    raise SystemExit(main())
