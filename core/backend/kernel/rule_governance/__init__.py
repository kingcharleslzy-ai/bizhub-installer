"""Build-time rule placement, catalog, and surface ownership governance.

The generated indexes in this module are deliberately outside Runtime.  They
project existing immutable Profile/Registry manifests, reconcile the frozen
MCL transition surface, and provide one read-only answer for Skills, CLI, MCP,
and submit guardrails.  They never load a database or apply a business fact.
"""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from jsonschema import Draft202012Validator

from backend.kernel.profile_registry import (
    RuntimeRegistryError,
    module_contract_payload,
    validate_module_graph,
    verify_profile_lock,
)


MANIFEST_V2_SCHEMA_VERSION = "bizhub.runtime-module-manifest.v2"
CATALOG_SCHEMA_VERSION = "bizhub.repository-manifest-catalog.v1"
SURFACE_INDEX_SCHEMA_VERSION = "bizhub.surface-ownership-index.v1"
RULE_CHANGE_PLAN_SCHEMA_VERSION = "bizhub.rule-change-plan.v1"

MANIFEST_V2_SCHEMA_PATH = Path(
    "backend/contracts/bizhub_runtime_module_manifest.v2.schema.json"
)
MANIFEST_V1_SCHEMA_PATH = Path(
    "backend/contracts/bizhub_runtime_module_manifest.v1.schema.json"
)
FORMAL_MANIFEST_DIRECTORY = Path("backend/architecture/formal_manifests")
RULE_CHANGE_PLAN_SCHEMA_PATH = Path(
    "backend/contracts/bizhub_rule_change_plan.v1.schema.json"
)
EDGE_ADAPTER_SCHEMA_PATH = Path(
    "backend/contracts/bizhub_edge_adapter_contract.v1.schema.json"
)
GENERATED_DIRECTORY = Path("backend/generated/rule_governance")
CATALOG_PATH = GENERATED_DIRECTORY / "repository_manifest_catalog.v1.json"
SURFACE_INDEX_PATH = GENERATED_DIRECTORY / "surface_ownership_index.v1.json"
# The two indexes above cover the whole repository, customer layers included,
# and ship with the customer layer.  The deployment base ships these
# projections instead: the same indexes with everything customer-owned removed.
BASE_CATALOG_PATH = GENERATED_DIRECTORY / "base_repository_manifest_catalog.v1.json"
BASE_SURFACE_INDEX_PATH = GENERATED_DIRECTORY / "base_surface_ownership_index.v1.json"
_BASE_INDEX_PATHS = {
    CATALOG_PATH: BASE_CATALOG_PATH,
    SURFACE_INDEX_PATH: BASE_SURFACE_INDEX_PATH,
}

_BINDING_KIND = {
    "route": "router_provider",
    "ui_route": "frontend_entry",
    "job": "job_factory",
    "startup_hook": "startup_provider",
    "mcp_tool": "mcp_tool_provider",
    "agent_tool": "agent_tool_runner",
    "action": "action_owner",
    "execution_entrypoint": "execution_provider",
    "migration": "migration_lineage",
    "model": "model_catalog",
    "table": "table_lineage",
    "record_type": "record_type_owner",
}


class RuleGovernanceError(RuntimeError):
    """Fail-closed error raised by RG-1 build-time governance."""


def canonical_json_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")


def render_json(value: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def digest_json(value: Any) -> str:
    return sha256_bytes(canonical_json_bytes(value))


def _read_json(root: Path, relative_path: Path) -> dict[str, Any]:
    try:
        value = json.loads((root / relative_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuleGovernanceError(f"cannot read {relative_path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuleGovernanceError(f"{relative_path} must contain one JSON object")
    return value


def _source_identity(root: Path, relative_path: Path) -> dict[str, Any]:
    path = root / relative_path
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise RuleGovernanceError(f"cannot read {relative_path}: {exc}") from exc
    return {"path": relative_path.as_posix(), "sha256": sha256_bytes(payload)}


def _registry_files(root: Path) -> list[Path]:
    paths = sorted(
        path.relative_to(root)
        for path in (root / "backend/generated").glob("*_runtime_registry.v1.json")
    )
    if not paths:
        raise RuleGovernanceError("no generated Runtime Registry found")
    return paths


def _profile_lock_files(root: Path) -> list[Path]:
    return sorted(
        path.relative_to(root)
        for path in (root / "backend/profiles").glob("*.lock.json")
    )


def _profile_lock_path(root: Path, profile_id: str) -> Path:
    if not profile_id or "/" in profile_id or ".." in profile_id or Path(profile_id).is_absolute():
        raise RuleGovernanceError(f"unsupported Profile Lock: {profile_id}")
    candidate = Path("backend/profiles") / f"{profile_id}.lock.json"
    if candidate not in _profile_lock_files(root):
        raise RuleGovernanceError(f"unsupported Profile Lock: {profile_id}")
    return candidate


def load_formal_runtime_manifests(
    root: Path,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Load the union of immutable Registry manifests and verify their locks."""

    root = root.resolve()
    manifests: dict[str, dict[str, Any]] = {}
    profiles: dict[str, dict[str, Any]] = {}
    sources: list[dict[str, Any]] = []
    for registry_path in _registry_files(root):
        registry = _read_json(root, registry_path)
        profile_id = str(registry.get("profile_id") or "")
        lock_path = _profile_lock_path(root, profile_id)
        lock = _read_json(root, lock_path)
        modules = list(registry.get("modules") or [])
        validate_module_graph(modules)
        try:
            verify_profile_lock(lock, modules)
        except RuntimeRegistryError as exc:
            raise RuleGovernanceError(f"Profile Lock drift ({exc.code}): {profile_id}") from exc
        for manifest in modules:
            module_id = str(manifest["module_id"])
            previous = manifests.get(module_id)
            if previous is not None and digest_json(previous) != digest_json(manifest):
                raise RuleGovernanceError(
                    f"shared formal module differs across Profiles: {module_id}"
                )
            manifests[module_id] = manifest
        profiles[profile_id] = registry
        # Registry and Lock rows are verified above (drift raises).  They are
        # deliberately excluded from `sources`: catalog "sources" pins build-time
        # source-of-truth bytes for downstream indexes, not other generated
        # artifacts.  Pinning generated bytes here made every unrelated Registry
        # regeneration force a catalog/CP-5/blueprint re-sign cascade (W0-2 R1).
    formal_directory = root / FORMAL_MANIFEST_DIRECTORY
    if formal_directory.is_dir():
        for path in sorted(formal_directory.glob("*.runtime-module-manifest.v1.json")):
            relative_path = path.relative_to(root)
            manifest = _read_json(root, relative_path)
            _validate_schema(root, MANIFEST_V1_SCHEMA_PATH, manifest)
            module_id = str(manifest["module_id"])
            if module_id in manifests:
                if module_contract_payload(manifests[module_id]) != module_contract_payload(manifest):
                    raise RuleGovernanceError(
                        f"formal source differs from Runtime projection: {module_id}"
                    )
            else:
                manifests[module_id] = manifest
            sources.append(_source_identity(root, relative_path))
    known_ids = set(manifests)
    for module_id, manifest in manifests.items():
        missing = sorted(set(map(str, manifest.get("dependencies") or [])) - known_ids)
        if missing:
            raise RuleGovernanceError(
                f"formal module {module_id} has missing dependencies: {missing}"
            )
    return manifests, profiles, sorted(sources, key=lambda item: item["path"])


def _ref_path(reference: str) -> Path | None:
    module_or_path = str(reference).split(":", 1)[0]
    if not module_or_path:
        return None
    if module_or_path.endswith(".py") or "/" in module_or_path:
        return Path(module_or_path)
    return Path(*module_or_path.split(".")).with_suffix(".py")


def _fingerprints(manifest: Mapping[str, Any]) -> list[dict[str, str]]:
    """Bind the projection to its formal manifest, not to incidental source bytes.

    Profile Locks and artifact manifests already bind governed runtime source trees.
    Repeating every referenced file hash here made build-time ownership projections
    change for implementation-only edits without adding another authorization check.
    """

    module_id = str(manifest["module_id"])
    return [
        {
            "kind": "runtime_manifest",
            "ref": f"module://{module_id}/runtime-manifest.v1",
            "sha256": digest_json(manifest),
        }
    ]


def _activation(module_id: str) -> str:
    return "mandatory_substrate" if module_id == "kernel.profile_registry" else "profile_selected"


def _surface_binding(
    manifest: Mapping[str, Any],
    *,
    kind: str,
    ref: str,
    target_ref: str,
    source_ref: str | None = None,
    surface_key: str | None = None,
) -> dict[str, Any]:
    module_id = str(manifest["module_id"])
    source_kind = str((manifest.get("source") or {}).get("kind") or "")
    return {
        "surface_key": surface_key or sha256_bytes(
            canonical_json_bytes({"module_id": module_id, "kind": kind, "ref": ref})
        ),
        "kind": kind,
        "ref": ref,
        "source_ref": source_ref
        or str((manifest.get("package") or {}).get("public_api")),
        "surface_owner_module_id": module_id,
        "mechanism_module_id": module_id if source_kind != "customer-private" else None,
        "mechanism_public_api": (
            str((manifest.get("package") or {}).get("public_api"))
            if source_kind != "customer-private"
            else None
        ),
        "customer_provider_module_id": module_id if source_kind == "customer-private" else None,
        "target_binding_kind": _BINDING_KIND[kind],
        "target_binding_ref": target_ref,
        "activation": _activation(module_id),
        "placement_status": "formal",
    }


def _canonical_code_ref(reference: str) -> str:
    source, separator, symbol = str(reference).partition(":")
    normalized_source = source.removesuffix(".py").replace("/", ".")
    return f"{normalized_source}:{symbol}" if separator else normalized_source


def _canonical_writer_owners(
    manifests: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[str]]:
    owners: dict[str, set[str]] = defaultdict(set)
    for module_id, manifest in manifests.items():
        for entry in (manifest.get("ownership") or {}).get("record_types") or []:
            writer = entry.get("canonical_writer")
            if not writer:
                continue
            canonical = _canonical_code_ref(str(writer))
            owners[canonical].add(module_id)
    return {key: sorted(value) for key, value in owners.items()}


def _explicit_surface_bindings(
    manifest: Mapping[str, Any],
    *,
    canonical_writer_owners: Mapping[str, Sequence[str]] | None = None,
) -> list[dict[str, Any]]:
    package = manifest.get("package") or {}
    public_api = str(package.get("public_api") or "")
    frontend_entry = str(package.get("frontend_entry") or public_api)
    surfaces = manifest.get("surfaces") or {}
    rows: list[dict[str, Any]] = []
    for entry in surfaces.get("routes") or []:
        ref = f"{entry['surface_id']}|{entry['method']}|{entry['path']}"
        rows.append(_surface_binding(manifest, kind="route", ref=ref, target_ref=public_api))
    for entry in surfaces.get("ui_routes") or []:
        ref = f"{entry['surface_id']}|{entry['path']}"
        rows.append(
            _surface_binding(
                manifest,
                kind="ui_route",
                ref=ref,
                target_ref=str(entry.get("frontend_entry") or frontend_entry),
            )
        )
    for entry in surfaces.get("jobs") or []:
        rows.append(
            _surface_binding(
                manifest,
                kind="job",
                ref=str(entry["job_id"]),
                target_ref=str(entry["entrypoint"]),
                source_ref=str(entry.get("runtime_ref") or entry["entrypoint"]),
            )
        )
    for entry in surfaces.get("startup_hooks") or []:
        ref = (
            f"{entry['profile_scope']}|{entry['hook_id']}|{entry['factory']}|"
            f"profile_scope={entry['profile_scope']}"
        )
        rows.append(
            _surface_binding(
                manifest,
                kind="startup_hook",
                ref=ref,
                target_ref=str(entry["factory"]),
            )
        )
    for entry in surfaces.get("mcp_tools") or []:
        tool_id = str(entry.get("tool_id") or entry.get("tool_name") or "")
        rows.append(
            _surface_binding(
                manifest,
                kind="mcp_tool",
                ref=tool_id,
                target_ref=str(entry["entrypoint"]),
            )
        )
    for entry in surfaces.get("agent_tools") or []:
        rows.append(
            _surface_binding(
                manifest,
                kind="agent_tool",
                ref=str(entry["tool_id"]),
                target_ref=str(entry["runner_ref"]),
            )
        )
    for entry in surfaces.get("actions") or []:
        rows.append(
            _surface_binding(
                manifest,
                kind="action",
                ref=str(entry["action_id"]),
                target_ref=str(entry["owner_ref"]),
            )
        )
    for entry in surfaces.get("execution_entrypoints") or []:
        canonical_owners = list((canonical_writer_owners or {}).get(
            _canonical_code_ref(str(entry["ref"]))
        ) or [])
        if (
            entry.get("kind") == "canonical_service_writer"
            and len(canonical_owners) == 1
            and canonical_owners[0] != manifest["module_id"]
        ):
            continue
        rows.append(
            _surface_binding(
                manifest,
                kind="execution_entrypoint",
                ref=f"{entry['kind']}|{entry['ref']}",
                target_ref=str(entry["ref"]),
                source_ref=str(entry["ref"]),
            )
        )
    for entry in surfaces.get("migrations") or []:
        rows.append(
            _surface_binding(
                manifest,
                kind="migration",
                ref=str(entry["migration_id"]),
                target_ref=str(entry["lineage_id"]),
            )
        )
    ownership = manifest.get("ownership") or {}
    for entry in ownership.get("models") or []:
        rows.append(
            _surface_binding(
                manifest,
                kind="model",
                ref=str(entry["model"]),
                target_ref=str(entry["source_ref"]),
                source_ref=str(entry["source_ref"]),
            )
        )
    for entry in ownership.get("tables") or []:
        rows.append(
            _surface_binding(
                manifest,
                kind="table",
                ref=str(entry["table"]),
                target_ref=str(entry.get("canonical_writer") or entry["owner_ref"]),
            )
        )
    for entry in ownership.get("record_types") or []:
        rows.append(
            _surface_binding(
                manifest,
                kind="record_type",
                ref=str(entry["record_type"]),
                target_ref=str(entry.get("canonical_writer") or entry["owner_ref"]),
            )
        )
    unique = {str(item["surface_key"]): item for item in rows}
    return sorted(unique.values(), key=lambda item: (item["kind"], item["ref"], item["surface_key"]))


def build_manifest_v2(
    root: Path,
    manifest: Mapping[str, Any],
    *,
    canonical_writer_owners: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    surfaces = manifest.get("surfaces") or {}
    ownership = manifest.get("ownership") or {}
    policy_refs = {
        str(entry["owner_ref"])
        for bucket in (surfaces.get("actions") or [], ownership.get("record_types") or [])
        for entry in bucket
        if entry.get("owner_ref")
    }
    compiler_refs = {
        str(entry["runner_ref"])
        for entry in surfaces.get("agent_tools") or []
        if entry.get("runner_ref")
    }
    compiler_refs.update(
        str(entry["ref"])
        for entry in surfaces.get("execution_entrypoints") or []
        if str(entry.get("kind") or "").startswith("agent_")
    )
    module_id = str(manifest["module_id"])
    capabilities = manifest.get("capabilities") or {}
    namespaces = {module_id, *(str(item) for item in capabilities.get("provides") or [])}
    payload = {
        "schema_version": MANIFEST_V2_SCHEMA_VERSION,
        "lifecycle": "formal",
        "module_id": module_id,
        "module_version": str(manifest["module_version"]),
        "source_kind": str((manifest.get("source") or {})["kind"]),
        "source_commit": str((manifest.get("source") or {})["commit"]),
        "package": {
            "backend": str((manifest.get("package") or {})["backend"]),
            "public_api": str((manifest.get("package") or {})["public_api"]),
            "frontend_entry": (manifest.get("package") or {}).get("frontend_entry"),
            **({"source_paths": sorted(map(str, (manifest.get("package") or {})["source_paths"]))}
               if (manifest.get("package") or {}).get("source_paths") else {}),
        },
        "dependencies": sorted(map(str, manifest.get("dependencies") or [])),
        "capabilities": {
            "provides": sorted(map(str, capabilities.get("provides") or [])),
            "requires": sorted(map(str, capabilities.get("requires") or [])),
        },
        "rule_ownership": {
            "rule_namespaces": sorted(namespaces),
            "policy_owner_refs": sorted(policy_refs),
            "public_rule_apis": [
                str((manifest.get("package") or {})["public_api"])
            ],
            "compiler_entrypoints": sorted(compiler_refs),
            "prompt_contracts": [],
            "mapping_packages": [],
            "deterministic_fingerprints": _fingerprints(manifest),
        },
        "surface_bindings": _explicit_surface_bindings(
            manifest,
            canonical_writer_owners=canonical_writer_owners,
        ),
        "runtime_manifest_sha256": digest_json(manifest),
    }
    _validate_schema(root, MANIFEST_V2_SCHEMA_PATH, payload)
    return payload


def _validate_schema(root: Path, schema_path: Path, payload: Mapping[str, Any]) -> None:
    schema = _read_json(root, schema_path)
    Draft202012Validator.check_schema(schema)
    errors = sorted(
        Draft202012Validator(schema).iter_errors(payload),
        key=lambda item: list(item.absolute_path),
    )
    if errors:
        rendered = "; ".join(
            f"{'.'.join(map(str, error.absolute_path)) or '$'}: {error.message}"
            for error in errors
        )
        raise RuleGovernanceError(f"schema validation failed for {schema_path}: {rendered}")


def build_repository_manifest_catalog(root: Path) -> dict[str, Any]:
    root = root.resolve()
    manifests, profiles, sources = load_formal_runtime_manifests(root)
    canonical_writer_owners = _canonical_writer_owners(manifests)
    projected = {
        module_id: build_manifest_v2(
            root,
            manifest,
            canonical_writer_owners=canonical_writer_owners,
        )
        for module_id, manifest in sorted(manifests.items())
    }
    namespace_claims: dict[str, list[str]] = defaultdict(list)
    for module_id, manifest in projected.items():
        for namespace in manifest["rule_ownership"]["rule_namespaces"]:
            namespace_claims[str(namespace)].append(module_id)
    conflicts = [
        {"namespace": namespace, "module_ids": sorted(module_ids)}
        for namespace, module_ids in sorted(namespace_claims.items())
        if len(set(module_ids)) > 1
    ]
    if conflicts:
        raise RuleGovernanceError(f"formal rule namespace conflict: {conflicts}")
    module_profiles = {
        module_id: sorted(
            profile_id
            for profile_id, registry in profiles.items()
            if module_id in {str(item["module_id"]) for item in registry.get("modules") or []}
        )
        for module_id in projected
    }
    return {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "status": "ready",
        "runtime_authority": False,
        "manual_entries_allowed": False,
        "manifest_schema_version": MANIFEST_V2_SCHEMA_VERSION,
        "sources": sources,
        "profiles": sorted(profiles),
        "formal_modules": [
            {**manifest, "available_in_profiles": module_profiles[module_id]}
            for module_id, manifest in projected.items()
        ],
        "candidate_manifests": [],
        "conflicts": [],
        "summary": {
            "formal_module_count": len(projected),
            "candidate_manifest_count": 0,
            "profile_count": len(profiles),
            "conflict_count": 0,
        },
    }


def build_surface_ownership_index(
    root: Path,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    # Deferred on purpose: the repository source walk (and its scripts/ import)
    # belongs to build time only. Importing it here would put it on the import
    # graph of every serving process that reads a generated governance index.
    from backend.kernel.rule_governance.build_time import discover_source_build_surfaces

    root = root.resolve()
    catalog_payload = dict(catalog or build_repository_manifest_catalog(root))
    manifests, profiles, _ = load_formal_runtime_manifests(root)
    canonical_writer_owners = _canonical_writer_owners(manifests)
    entries: list[dict[str, Any]] = []
    formal_by_identity: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for module in catalog_payload["formal_modules"]:
        for binding in module["surface_bindings"]:
            formal_by_identity[(str(binding["kind"]), str(binding["ref"]))].append(binding)
    formal_jobs = [
        binding
        for bindings in formal_by_identity.values()
        for binding in bindings
        if binding["kind"] == "job"
    ]
    table_owners = {
        str(binding["ref"]): {
            str(item["surface_owner_module_id"])
            for bindings in formal_by_identity.values()
            for item in bindings
            if item["kind"] == "table" and str(item["ref"]) == str(binding["ref"])
        }
        for bindings in formal_by_identity.values()
        for binding in bindings
        if binding["kind"] == "table"
    }
    discovered = discover_source_build_surfaces(root, profiles)
    profile_module_ids = {
        profile_id: {str(item["module_id"]) for item in registry.get("modules") or []}
        for profile_id, registry in profiles.items()
    }
    covered_identities: set[tuple[str, str]] = set()
    for observation in discovered:
        entry_key = str(observation["surface_key"])
        normalized_kind = str(observation["kind"])
        identity = (normalized_kind, str(observation["ref"]))
        explicit_claims = sorted(
            {
                str(item["surface_owner_module_id"])
                for item in formal_by_identity.get(identity, [])
            }
        )
        source_ref = str(observation["source"])
        if source_ref.startswith("profile-build://"):
            build_profile_id = source_ref.removeprefix("profile-build://")
            explicit_claims = [
                module_id
                for module_id in explicit_claims
                if module_id in profile_module_ids.get(build_profile_id, set())
            ]
        else:
            source_claims = {
                str(item["surface_owner_module_id"])
                for item in formal_by_identity.get(identity, [])
                if source_ref
                in {
                    str(item.get("source_ref") or ""),
                    str(item.get("target_binding_ref") or ""),
                }
            }
            if source_claims:
                explicit_claims = sorted(source_claims)
        if normalized_kind == "ui_route" and observation.get("route_ref"):
            explicit_claims.extend(
                str(item["surface_owner_module_id"])
                for item in formal_by_identity.get(
                    ("ui_route", str(observation["route_ref"])), []
                )
            )
            covered_identities.add(("ui_route", str(observation["route_ref"])))
        if normalized_kind == "job":
            target = str(observation["ref"]).split("|", 2)[-1]
            matched_jobs = [
                item
                for item in formal_jobs
                if (
                    str(item["target_binding_ref"]).partition(":")[2]
                    and str(item["target_binding_ref"]).partition(":")[2] in target
                )
                or str(item.get("source_ref") or "") == str(observation["ref"])
            ]
            if not explicit_claims:
                explicit_claims.extend(
                    str(item["surface_owner_module_id"]) for item in matched_jobs
                )
            covered_identities.update(
                ("job", str(item["ref"])) for item in matched_jobs
            )
        if normalized_kind == "model" and not explicit_claims:
            explicit_claims.extend(table_owners.get(str(observation.get("table")), set()))
        if normalized_kind == "table":
            model_claims = {
                str(item["surface_owner_module_id"])
                for item in formal_by_identity.get(
                    ("model", str(observation.get("model") or "")), []
                )
                if source_ref
                in {
                    str(item.get("source_ref") or ""),
                    str(item.get("target_binding_ref") or ""),
                }
            }
            if model_claims:
                explicit_claims = sorted(model_claims)
        owner_ids = sorted(set(explicit_claims))
        observed_ref = str(observation["ref"])
        candidate_writer_ref = observed_ref.rsplit("|", 1)[-1]
        canonical_writer_owner_ids = canonical_writer_owners.get(
            _canonical_code_ref(candidate_writer_ref)
        ) or []
        if len(canonical_writer_owner_ids) == 1:
            owner_ids = list(canonical_writer_owner_ids)
        if len(owner_ids) > 1:
            status = "owner_conflict"
        elif len(owner_ids) == 1:
            status = "owned"
        else:
            status = "unowned_surface"
        entries.append(
            {
                "surface_key": entry_key,
                "kind": normalized_kind,
                "ref": str(observation["ref"]),
                "source": str(observation["source"]),
                "discovery": str(observation["discovery"]),
                "owner_module_id": owner_ids[0] if len(owner_ids) == 1 else None,
                "owner_count": len(owner_ids),
                "status": status,
                "transition_only": status != "owned",
            }
        )
        covered_identities.add(identity)
    for identity, bindings in sorted(formal_by_identity.items()):
        if identity[0] not in {
            "route",
            "ui_route",
            "job",
            "mcp_tool",
            "action",
            "startup_hook",
            "model",
            "table",
        }:
            continue
        if identity in covered_identities:
            continue
        for binding in bindings:
            module_id = str(binding["surface_owner_module_id"])
            profile_ids = sorted(
                profile_id
                for profile_id, registry in profiles.items()
                if module_id
                in {str(item["module_id"]) for item in registry.get("modules") or []}
            )
            entries.append(
                {
                    "surface_key": str(binding["surface_key"]),
                    "kind": str(binding["kind"]),
                    "ref": str(binding["ref"]),
                    "source": str(binding["source_ref"]),
                    "discovery": "formal_declaration_not_independently_discoverable",
                    "owner_module_id": module_id,
                    "owner_count": 1,
                    "status": "declared_not_independently_discoverable",
                    "transition_only": False,
                    "profiles": profile_ids,
                }
            )
    status_counts = Counter(str(item["status"]) for item in entries)
    owner_conflicts = [item for item in entries if item["status"] == "owner_conflict"]
    unresolved = [item for item in entries if item["status"] == "unowned_surface"]
    if owner_conflicts:
        examples = [
            f"{item['kind']}:{item['ref']}" for item in owner_conflicts[:20]
        ]
        raise RuleGovernanceError(
            "surface ownership audit failed: "
            f"conflicts={len(owner_conflicts)}; examples={examples}"
        )
    if unresolved:
        examples = [
            f"{item['kind']}:{item['ref']}" for item in unresolved[:20]
        ]
        raise RuleGovernanceError(
            "surface ownership audit failed: "
            f"unowned={len(unresolved)}; "
            f"examples={examples}"
        )
    declaration_only = status_counts["declared_not_independently_discoverable"]
    return {
        "schema_version": SURFACE_INDEX_SCHEMA_VERSION,
        "status": "declaration_gap" if declaration_only else "ready",
        "runtime_authority": False,
        "manual_entries_allowed": False,
        "invariant": (
            "every_source_or_build_surface_has_exactly_one_formal_owner"
        ),
        "entries": sorted(entries, key=lambda item: (item["surface_key"], item["kind"])),
        "summary": {
            "surface_count": len(entries),
            "owned_count": status_counts["owned"],
            "declared_not_independently_discoverable_count": status_counts[
                "declared_not_independently_discoverable"
            ],
            "owner_conflict_count": 0,
            "unresolved_count": len(unresolved),
        },
    }


def _base_index_projections(
    catalog: Mapping[str, Any], surface_index: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Drop customer modules, their Profiles and whatever names either one."""

    customer_modules = [
        module
        for module in catalog["formal_modules"]
        if str(module["module_id"]).startswith("customer.")
    ]
    customer_profiles = {
        str(profile_id)
        for module in customer_modules
        for profile_id in module["available_in_profiles"]
    }
    customer_names = customer_profiles | {
        str(module["module_id"]).split(".")[1] for module in customer_modules
    }

    def names_customer(value: Any) -> bool:
        text = json.dumps(value, ensure_ascii=False).lower()
        return any(name.lower() in text for name in customer_names)

    modules = [
        {
            **module,
            "available_in_profiles": [
                profile_id
                for profile_id in module["available_in_profiles"]
                if profile_id not in customer_profiles
            ],
            "surface_bindings": [
                binding
                for binding in module["surface_bindings"]
                if not names_customer(binding)
            ],
        }
        for module in catalog["formal_modules"]
        if module not in customer_modules
    ]
    profiles = [
        profile_id for profile_id in catalog["profiles"] if profile_id not in customer_profiles
    ]
    entries = [
        entry
        for entry in surface_index["entries"]
        if not str(entry.get("owner_module_id") or "").startswith("customer.")
        and not names_customer(entry)
    ]
    status_counts = Counter(str(item["status"]) for item in entries)
    return (
        {
            **catalog,
            "sources": [item for item in catalog["sources"] if not names_customer(item)],
            "profiles": profiles,
            "formal_modules": modules,
            "summary": {
                **catalog["summary"],
                "formal_module_count": len(modules),
                "profile_count": len(profiles),
            },
        },
        {
            **surface_index,
            "entries": entries,
            "summary": {
                **surface_index["summary"],
                "surface_count": len(entries),
                "owned_count": status_counts["owned"],
                "declared_not_independently_discoverable_count": status_counts[
                    "declared_not_independently_discoverable"
                ],
            },
        },
    )


def build_all_indexes(root: Path) -> dict[Path, dict[str, Any]]:
    root = root.resolve()
    catalog = build_repository_manifest_catalog(root)
    surface_index = build_surface_ownership_index(root, catalog=catalog)
    base_catalog, base_surface_index = _base_index_projections(catalog, surface_index)
    return {
        CATALOG_PATH: catalog,
        SURFACE_INDEX_PATH: surface_index,
        BASE_CATALOG_PATH: base_catalog,
        BASE_SURFACE_INDEX_PATH: base_surface_index,
    }


def read_generated_index(root: Path, relative_path: Path) -> dict[str, Any]:
    # Currentness is the generator's --check (regeneration equality); no
    # whole-file digest sidecar, which every independent change would rewrite.
    root = root.resolve()
    if not (root / relative_path).is_file():
        # A deployment without a customer layer carries only the base projection.
        relative_path = _BASE_INDEX_PATHS.get(relative_path, relative_path)
    return _read_json(root, relative_path)


def _active_profile_modules(
    root: Path,
    *,
    profile_id: str,
    catalog: Mapping[str, Any],
) -> tuple[Path, dict[str, dict[str, Any]]]:
    """Resolve one Profile directly from its formal lock and the global Catalog."""

    if profile_id not in set(map(str, catalog.get("profiles") or [])):
        raise RuleGovernanceError(f"unknown profile: {profile_id}")
    profile_path = _profile_lock_path(root, profile_id)
    lock = _read_json(root, profile_path)
    if str(lock.get("profile_id") or "") != profile_id:
        raise RuleGovernanceError(f"Profile Lock identity drift: {profile_id}")

    catalog_modules = {
        str(item["module_id"]): item for item in catalog.get("formal_modules") or []
    }
    lock_rows = list(lock.get("modules") or [])
    lock_ids = [str(item.get("module_id") or "") for item in lock_rows]
    if not lock_ids or any(not module_id for module_id in lock_ids):
        raise RuleGovernanceError(f"Profile Lock has invalid module identity: {profile_id}")
    if len(lock_ids) != len(set(lock_ids)):
        raise RuleGovernanceError(f"Profile Lock has duplicate modules: {profile_id}")

    catalog_profile_ids = {
        module_id
        for module_id, module in catalog_modules.items()
        if profile_id in set(map(str, module.get("available_in_profiles") or []))
    }
    if set(lock_ids) != catalog_profile_ids:
        raise RuleGovernanceError(f"Profile Lock and Catalog module set drift: {profile_id}")

    for row in lock_rows:
        module_id = str(row["module_id"])
        module = catalog_modules[module_id]
        expected_identity = {
            "module_version": str(module["module_version"]),
            "source_commit": str(module["source_commit"]),
            "module_manifest_sha256": str(module["runtime_manifest_sha256"]),
        }
        actual_identity = {
            key: str(row.get(key) or "") for key in expected_identity
        }
        if actual_identity != expected_identity:
            raise RuleGovernanceError(
                f"Profile Lock module identity drift: {profile_id}/{module_id}"
            )

    missing_dependencies = sorted(
        {
            f"{module_id}->{dependency}"
            for module_id in lock_ids
            for dependency in catalog_modules[module_id].get("dependencies") or []
            if str(dependency) not in catalog_profile_ids
        }
    )
    if missing_dependencies:
        raise RuleGovernanceError(
            f"Profile dependency closure is incomplete: {missing_dependencies}"
        )
    return profile_path, {
        module_id: catalog_modules[module_id] for module_id in lock_ids
    }


def module_source_paths(module: dict[str, Any]) -> tuple[str, ...]:
    """一个模块认领的源码位置：它的后端代码目录，加上清单 ``package.source_paths`` 写明的目录或单个文件
    （如 ERPNext 扩展包里归它的那几块）。在这些位置里的文件就归这个模块，和“后端代码目录归本模块”同一条规则。"""

    package = module.get("package") or {}
    backend = str(package.get("backend") or "").replace(".", "/")
    return tuple(value for value in (backend, *map(str, package.get("source_paths") or ())) if value)


def source_path_owner(modules: Iterable[dict[str, Any]], path: str) -> str | None:
    """文件按所在位置归哪个模块：认领位置嵌套时最具体的那个胜出（扩展包整体归平台、其中一个文件归销售结算这种）；
    后端代码目录互不嵌套，结果和原来“在哪个后端代码目录里”一样。"""

    best: tuple[int, str] | None = None
    for module in modules:
        for prefix in module_source_paths(module):
            if path == prefix or path.startswith(f"{prefix}/"):
                if best is None or len(prefix) > best[0]:
                    best = (len(prefix), str(module["module_id"]))
    return best[1] if best else None


def plan_rule_change(
    root: Path,
    *,
    profile_id: str,
    paths: Sequence[str] = (),
    symbols: Sequence[str] = (),
    rule_namespace: str | None = None,
    business_fact: str | None = None,
) -> dict[str, Any]:
    root = root.resolve()
    try:
        catalog = read_generated_index(root, CATALOG_PATH)
        surfaces = read_generated_index(root, SURFACE_INDEX_PATH)
        profile_path, active_modules = _active_profile_modules(
            root,
            profile_id=profile_id,
            catalog=catalog,
        )
    except RuleGovernanceError as exc:
        payload = {
            "schema_version": RULE_CHANGE_PLAN_SCHEMA_VERSION,
            "status": "blocked_stale_indexes",
            "read_only": True,
            "profile_id": profile_id,
            "request": {
                "paths": sorted(set(paths)),
                "symbols": sorted(set(symbols)),
                "rule_namespace": rule_namespace,
                "business_fact": business_fact,
            },
            "placement": {"reason": str(exc)},
            "matched_surfaces": [],
            "checks": [{"check": "generated_indexes_current", "passed": False}],
            "authority": {
                "ownership_and_source": CATALOG_PATH.as_posix(),
                "semantic_decision": "policy_owner_ref_or_compiler_entrypoint",
                "business_fact": "typed_preview_single_owner_apply_readback",
            },
        }
        _validate_schema(root, RULE_CHANGE_PLAN_SCHEMA_PATH, payload)
        return payload
    active_ids = set(active_modules)
    catalog_modules = {
        str(item["module_id"]): item for item in catalog["formal_modules"]
    }
    repository_build_ids = {
        module_id
        for module_id, module in catalog_modules.items()
        if module.get("source_kind") == "kernel"
        and module.get("available_in_profiles") == []
    }
    applicable_ids = active_ids | repository_build_ids
    path_set = {str(item) for item in paths if str(item)}
    symbol_set = {str(item) for item in symbols if str(item)}
    missing_paths = sorted(
        path for path in path_set if not (root / path).exists()
    )
    existing_path_set = path_set - set(missing_paths)
    matches = []
    for item in surfaces["entries"]:
        source = str(item.get("source") or "")
        ref = str(item.get("ref") or "")
        path_matches = (
            source in existing_path_set
            or any(
                source.startswith(f"{path.rstrip('/')}/")
                for path in existing_path_set
            )
        )
        symbol_matches = any(symbol in ref for symbol in symbol_set)
        if (
            (existing_path_set and symbol_set and path_matches and symbol_matches)
            or (existing_path_set and not symbol_set and path_matches)
            or (not path_set and symbol_set and symbol_matches)
        ):
            matches.append(item)
    namespace_matches = []
    if rule_namespace:
        namespace_matches = [
            module
            for module in catalog["formal_modules"]
            if rule_namespace in module["rule_ownership"]["rule_namespaces"]
            or rule_namespace == module["module_id"]
        ]
    for module in [
        *active_modules.values(),
        *(catalog_modules[module_id] for module_id in sorted(repository_build_ids)),
    ]:
        for binding in module["surface_bindings"]:
            binding_refs = {
                str(binding.get("ref") or ""),
                str(binding.get("source_ref") or ""),
                str(binding.get("target_binding_ref") or ""),
            }
            binding_paths = {
                path.as_posix()
                for reference in binding_refs
                if (path := _ref_path(reference)) is not None
            }
            if not (binding_paths & existing_path_set):
                continue
            if symbol_set and not any(
                symbol in reference
                for symbol in symbol_set
                for reference in binding_refs
            ):
                continue
            matches.append(
                {
                    "surface_key": str(binding["surface_key"]),
                    "kind": str(binding["kind"]),
                    "ref": str(binding["ref"]),
                    "source": str(binding["source_ref"]),
                    "discovery": "formal_manifest_binding",
                    "owner_module_id": str(binding["surface_owner_module_id"]),
                    "owner_count": 1,
                    "status": "owned",
                    "transition_only": False,
                }
            )
    owner_ids = {
        str(item["owner_module_id"])
        for item in matches
        if item.get("owner_module_id")
        and str(item["owner_module_id"]) in applicable_ids
    }
    # A namespace can locate a module, but cannot prove ownership of requested code.
    if not path_set and not symbol_set:
        owner_ids.update(
            str(item["module_id"])
            for item in namespace_matches
            if str(item["module_id"]) in applicable_ids
        )
    applicable_modules = dict(active_modules)
    applicable_modules.update(
        {
            module_id: catalog_modules[module_id]
            for module_id in repository_build_ids
        }
    )
    package_symbols: dict[str, set[str]] = {}
    if symbol_set:
        for path in existing_path_set:
            if Path(path).suffix == ".py" and (root / path).is_file():
                try:
                    tree = ast.parse((root / path).read_text(encoding="utf-8"))
                except (OSError, SyntaxError, UnicodeError):
                    continue
                package_symbols[path] = {
                    node.name for node in ast.walk(tree)
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                }
    for path in existing_path_set:
        module_id = source_path_owner(applicable_modules.values(), path)
        if module_id is not None and (not symbol_set or symbol_set <= package_symbols.get(path, set())):
            owner_ids.add(module_id)
    for module in applicable_modules.values():
        package_prefix = str(module["package"]["backend"]).replace(".", "/")
        public_symbol = str(module["package"]["public_api"]).partition(":")[2]
        if f"{package_prefix}.py" in existing_path_set and (not symbol_set or public_symbol in symbol_set):
            owner_ids.add(str(module["module_id"]))
    pending_matches = [item for item in matches if not item.get("owner_module_id")]
    if missing_paths:
        status = "blocked_missing_owner"
        placement = {
            "candidate_module_ids": [],
            "reason": (
                "Requested repository path does not exist: "
                + ", ".join(missing_paths)
            ),
        }
    elif len(owner_ids) == 1 and not (pending_matches and not symbol_set):
        status = "ready"
        module_id = next(iter(owner_ids))
        module = applicable_modules[module_id]
        placement = {
            "module_id": module_id,
            "source_kind": module["source_kind"],
            "public_api": module["package"]["public_api"],
            "policy_owner_refs": module["rule_ownership"]["policy_owner_refs"],
            "compiler_entrypoints": module["rule_ownership"]["compiler_entrypoints"],
            "placement_scope": (
                "profile" if module_id in active_ids else "repository_build_time"
            ),
            "change_mode_required": "reuse_merge_replace_or_add_must_be_declared",
            "flat_compatibility_source_allowed": False,
        }
    elif len(owner_ids) > 1 or (owner_ids and pending_matches):
        status = "blocked_ambiguous_owner"
        placement = {
            "candidate_module_ids": sorted(owner_ids),
            "reason": "Path-level evidence crosses owned and migration-pending surfaces; provide the exact symbol.",
        }
    else:
        status = "blocked_missing_owner"
        placement = {
            "candidate_module_ids": [],
            "reason": (
                "No active formal owner matches the requested path, symbol, or namespace; "
                "do not add a long-lived rule to a flat compatibility source."
            ),
        }
    payload = {
        "schema_version": RULE_CHANGE_PLAN_SCHEMA_VERSION,
        "status": status,
        "read_only": True,
        "profile_id": profile_id,
        "request": {
            "paths": sorted(path_set),
            "symbols": sorted(symbol_set),
            "rule_namespace": rule_namespace,
            "business_fact": business_fact,
        },
        "placement": placement,
        "matched_surfaces": sorted(
            {str(item["surface_key"]): item for item in matches}.values(),
            key=lambda item: str(item["surface_key"]),
        ),
        "checks": [
            {"check": "generated_indexes_current", "passed": True},
            {
                "check": "exactly_one_applicable_formal_owner",
                "passed": status == "ready" and len(owner_ids) == 1,
            },
            {
                "check": "flat_compatibility_source_absent",
                "passed": True,
            },
        ],
        "authority": {
            "ownership_and_source": CATALOG_PATH.as_posix(),
            "profile_projection": profile_path.as_posix(),
            "surface_audit": SURFACE_INDEX_PATH.as_posix(),
            "semantic_decision": "policy_owner_ref_or_compiler_entrypoint",
            "business_fact": "typed_preview_single_owner_apply_readback",
        },
    }
    _validate_schema(root, RULE_CHANGE_PLAN_SCHEMA_PATH, payload)
    return payload


__all__ = [
    "CATALOG_PATH",
    "RULE_CHANGE_PLAN_SCHEMA_VERSION",
    "RuleGovernanceError",
    "SURFACE_INDEX_PATH",
    "build_all_indexes",
    "build_manifest_v2",
    "build_repository_manifest_catalog",
    "build_surface_ownership_index",
    "module_source_paths",
    "plan_rule_change",
    "render_json",
    "sha256_bytes",
    "source_path_owner",
]
