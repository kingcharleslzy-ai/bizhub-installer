"""Enforce the incremental BizHub modular-monolith dependency boundary."""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
from pathlib import Path
from typing import Any, Iterable

from backend.architecture.document_ledger_guard import check_document_ledger_guards

MODULE_DEPENDENCY_BOUNDARY_SCHEMA_VERSION = "module_dependency_boundary.v1"

# Import prefixes that resolve to a formal module package boundary.
AUDITED_MODULE_IMPORT_PREFIXES = ("backend.modules.", "backend.kernel.")

# Kernel targets were audited in stages.  The declared-dependency rule landed
# first; the public-surface rule is now enforced for kernel targets too, after
# the kernel packages grew a complete public surface and every consumer was
# rewritten onto it.  Kernel and ``backend.modules`` targets are audited
# identically from here on.

# CP-6A reuses only the customer-neutral typed command/preview definitions from
# the inactive generic Trade modules.  Keep those two imports explicit and
# exact: this is not a runtime module dependency and must never admit either
# module's public Owner facade or any other implementation path.
CONTRACT_ONLY_MODULE_IMPORTS: dict[str, frozenset[str]] = {}

# Enterprise extension modules (``customer.<profile>.<suffix>``) reuse only pure
# contract definitions from generic modules; no Owner facade or other
# implementation path may be admitted.
_CUSTOMER_EXTENSION_CONTRACT_IMPORTS = {
    "master_data_extensions": frozenset(
        {
            "backend.modules.master_data.matching",
            # 2.1: its extension of the standard master-data tables is
            # declared against the pure table-shape contract.
            "backend.modules.master_data.schema",
            # 2.2a: the hook contract its standard-flow rules are declared on.
            "backend.modules.master_data.policy",
        }
    ),
}


def _contract_only_imports(source_id: str) -> frozenset[str]:
    direct = CONTRACT_ONLY_MODULE_IMPORTS.get(source_id)
    if direct is not None:
        return direct
    parts = source_id.split(".")
    if len(parts) == 3 and parts[0] == "customer":
        return _CUSTOMER_EXTENSION_CONTRACT_IMPORTS.get(parts[2], frozenset())
    return frozenset()


def _module_name(path: Path, repo_root: Path) -> str:
    return ".".join(path.relative_to(repo_root).with_suffix("").parts)


def _python_imports(path: Path, *, module_name: str) -> list[tuple[str, int]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    current_package = module_name.rsplit(".", 1)[0]
    imports: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((alias.name, node.lineno) for alias in node.names)
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            relative_name = "." * node.level + (node.module or "")
            imported_base = importlib.util.resolve_name(relative_name, current_package)
        else:
            imported_base = node.module or ""
        for alias in node.names:
            imported_name = imported_base if alias.name == "*" else f"{imported_base}.{alias.name}"
            imports.append((imported_name.strip("."), node.lineno))
    return imports


def _strongly_connected_components(graph: dict[str, set[str]]) -> list[frozenset[str]]:
    index = 0
    indices: dict[str, int] = {}
    low_links: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[frozenset[str]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = index
        low_links[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)

        for target in sorted(graph.get(node, ())):
            if target not in indices:
                visit(target)
                low_links[node] = min(low_links[node], low_links[target])
            elif target in on_stack:
                low_links[node] = min(low_links[node], indices[target])

        if low_links[node] != indices[node]:
            return
        component: set[str] = set()
        while stack:
            member = stack.pop()
            on_stack.remove(member)
            component.add(member)
            if member == node:
                break
        components.append(frozenset(component))

    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return components


def _cyclic_components(graph: dict[str, set[str]]) -> list[frozenset[str]]:
    return [
        component
        for component in _strongly_connected_components(graph)
        if len(component) > 1 or any(node in graph.get(node, set()) for node in component)
    ]


def _load_active_runtime_manifests(repo_root: Path) -> dict[str, dict[str, Any]]:
    governance = repo_root / "backend/generated/rule_governance"
    catalog_path = governance / "repository_manifest_catalog.v1.json"
    if not catalog_path.is_file():
        # A deployment without a customer layer carries only the base projection.
        catalog_path = governance / "base_repository_manifest_catalog.v1.json"
    if catalog_path.is_file():
        try:
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"cannot load Repository Manifest Catalog: {catalog_path}: {exc}"
            ) from exc
        return {
            str(manifest["module_id"]): dict(manifest)
            for manifest in catalog.get("formal_modules") or []
        }
    generated_dir = repo_root / "backend/generated"
    registries = sorted(generated_dir.glob("*_runtime_registry.v1.json")) if generated_dir.is_dir() else []
    registry_path = next(
        (path for path in registries if path.name != "generic_runtime_registry.v1.json"),
        registries[0] if registries else None,
    )
    if registry_path is None or not registry_path.is_file():
        return {}
    try:
        payload = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load active Runtime Registry: {registry_path}: {exc}") from exc
    return {
        str(manifest["module_id"]): dict(manifest)
        for manifest in payload.get("modules") or []
    }


def _validate_target_manifest_graph(
    repo_root: Path,
) -> tuple[dict[str, set[str]], list[dict[str, Any]]]:
    manifests = _load_active_runtime_manifests(repo_root)
    graph: dict[str, set[str]] = {module_id: set() for module_id in manifests}
    violations: list[dict[str, Any]] = []
    for module_id, manifest in manifests.items():
        package = manifest.get("package") or {}
        target_package = str(package.get("backend") or "")
        public_api = str(package.get("public_api") or "").split(":", 1)[0]
        if not target_package or not public_api.startswith(target_package):
            violations.append(
                {
                    "code": "invalid_module_public_boundary",
                    "module_id": module_id,
                    "target_package": target_package,
                    "public_api": public_api,
                }
            )
        for dependency in manifest.get("dependencies") or []:
            dependency_id = str(dependency)
            if dependency_id == module_id:
                violations.append(
                    {"code": "self_module_dependency", "module_id": module_id}
                )
            elif dependency_id not in manifests:
                violations.append(
                    {
                        "code": "unknown_module_dependency",
                        "module_id": module_id,
                        "dependency": dependency_id,
                    }
                )
            else:
                graph[module_id].add(dependency_id)
    for component in _cyclic_components(graph):
        violations.append(
            {
                "code": "target_module_dependency_cycle",
                "modules": sorted(component),
            }
        )
    return graph, violations


def _iter_module_python_files(modules_dir: Path) -> Iterable[Path]:
    if not modules_dir.exists():
        return ()
    return sorted(path for path in modules_dir.rglob("*.py") if path.name != "__init__.py")


def _iter_kernel_python_files(kernel_dir: Path) -> Iterable[Path]:
    """Kernel package sources, including ``__init__.py``.

    ``backend/modules`` keeps its convention of skipping re-export ``__init__``
    shims.  Kernel packages put implementation in ``__init__.py`` instead
    (``kernel.rule_governance`` is the whole package body), so skipping them
    would leave the largest kernel source file unaudited.
    """

    if not kernel_dir.exists():
        return ()
    return sorted(kernel_dir.rglob("*.py"))


def _active_runtime_package_boundaries(repo_root: Path) -> dict[str, dict[str, Any]]:
    """Load package boundaries from the generated Profile Registry when present.

    The old explanatory manifest service does not contain the RG-2 platform
    modules.  Import auditing must consume the same active Runtime manifests as
    Profile assembly, otherwise a nested package such as
    ``backend.modules.platform.agent_runtime`` is incorrectly collapsed to an
    unowned top-level ``platform`` package.
    """

    boundaries: dict[str, dict[str, Any]] = {}
    for manifest in _load_active_runtime_manifests(repo_root).values():
        module_id = str(manifest.get("module_id") or "")
        package = manifest.get("package") or {}
        target_package = str(package.get("backend") or "")
        public_api = str(package.get("public_api") or "").split(":", 1)[0]
        if not module_id or not target_package or not public_api:
            raise ValueError(
                f"active Runtime manifest has incomplete package boundary: {module_id!r}"
            )
        boundaries[module_id] = {
            "target_package": target_package,
            "public_api": public_api,
            "allowed_module_dependencies": set(manifest.get("dependencies") or []),
        }
    return boundaries


def _module_package_boundaries(repo_root: Path) -> dict[str, dict[str, Any]]:
    return _active_runtime_package_boundaries(repo_root)


def _package_boundary(module_name: str, boundaries: dict[str, dict[str, Any]]) -> str | None:
    matches = [
        module_id
        for module_id, boundary in boundaries.items()
        if module_name == boundary["target_package"]
        or module_name.startswith(f"{boundary['target_package']}.")
    ]
    return max(matches, key=lambda module_id: len(boundaries[module_id]["target_package"])) if matches else None


def _validate_module_package_imports(repo_root: Path) -> tuple[int, list[dict[str, Any]]]:
    boundaries = _module_package_boundaries(repo_root)
    files = [
        *_iter_module_python_files(repo_root / "backend" / "modules"),
        *_iter_kernel_python_files(repo_root / "backend" / "kernel"),
    ]
    violations: list[dict[str, Any]] = []
    for path in files:
        source_module = _module_name(path, repo_root)
        source_id = _package_boundary(source_module, boundaries)
        relative_path = path.relative_to(repo_root)
        if source_id is None:
            violations.append(
                {
                    "code": "module_package_without_manifest",
                    "module_id": relative_path.parts[2],
                    "path": str(relative_path),
                }
            )
            continue
        allowed_dependencies = boundaries[source_id]["allowed_module_dependencies"]
        for imported_name, line in _python_imports(path, module_name=source_module):
            if not imported_name.startswith(AUDITED_MODULE_IMPORT_PREFIXES):
                continue
            target_id = _package_boundary(imported_name, boundaries)
            if target_id == source_id:
                continue
            contract_import_allowed = any(
                imported_name == allowed
                or imported_name.startswith(f"{allowed}.")
                for allowed in _contract_only_imports(source_id)
            )
            if contract_import_allowed:
                continue
            if target_id is None:
                violations.append(
                    {
                        "code": "unknown_cross_module_import",
                        "source_module": source_id,
                        "target_module": imported_name,
                        "path": str(relative_path),
                        "line": line,
                    }
                )
                continue
            if target_id not in allowed_dependencies:
                violations.append(
                    {
                        "code": "undeclared_cross_module_dependency",
                        "source_module": source_id,
                        "target_module": target_id,
                        "path": str(relative_path),
                        "line": line,
                    }
                )
            public_api = str(boundaries[target_id]["public_api"])
            if imported_name != public_api and not imported_name.startswith(f"{public_api}."):
                violations.append(
                    {
                        "code": "non_public_cross_module_import",
                        "source_module": source_id,
                        "target_module": target_id,
                        "imported_name": imported_name,
                        "expected_public_api": public_api,
                        "path": str(relative_path),
                        "line": line,
                    }
                )
    return len(files), violations


def check_module_dependency_boundaries(repo_root: str | Path) -> dict[str, Any]:
    root = Path(repo_root).resolve()
    target_graph, target_violations = _validate_target_manifest_graph(root)
    module_file_count, module_import_violations = _validate_module_package_imports(root)
    document_ledger_violations = check_document_ledger_guards(root)
    violations = [*target_violations, *module_import_violations, *document_ledger_violations]
    return {
        "schema_version": MODULE_DEPENDENCY_BOUNDARY_SCHEMA_VERSION,
        "status": "ok" if not violations else "error",
        "repo_root": str(root),
        "module_count": len(target_graph),
        "target_dependency_edge_count": sum(len(edges) for edges in target_graph.values()),
        "module_package_file_count": module_file_count,
        "violations": violations,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--check", action="store_true", help="Return non-zero when a boundary violation exists.")
    args = parser.parse_args()
    repo_root = Path(args.repo).resolve()
    payload = check_module_dependency_boundaries(repo_root)
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    if args.check and payload["status"] != "ok":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
