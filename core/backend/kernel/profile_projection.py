"""Customer-neutral build-time Profile projections.

These helpers derive review/test Profiles from the formal Runtime Registry.
They never mutate a live registry, database, or deployment configuration.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from backend.kernel.profile_registry import validate_module_graph


def pretty_json(payload: Any) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode()


def _remove_manifest_surfaces(
    effective: dict[str, Any],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    projected = deepcopy(effective)
    surfaces = manifest.get("surfaces") or {}
    ownership = manifest.get("ownership") or {}
    route_refs = {
        f"{item['surface_id']}|{item['method']}|{item['path']}"
        for item in surfaces.get("routes") or []
    }
    ui_refs = {
        f"{item['surface_id']}|{item['path']}"
        for item in surfaces.get("ui_routes") or []
    }
    navigation_refs = {
        f"{item['surface_id']}|{item['navigation_key']}|{item['path']}"
        for item in surfaces.get("ui_routes") or []
        if item.get("navigation_key") is not None
    }
    background_task_refs = {
        str(item["runtime_ref"])
        for item in surfaces.get("jobs") or []
        if item.get("runtime_ref")
    }
    background_task_entrypoints = {
        (
            str(item["entrypoint"]).split(":", 1)[0].replace(".", "/") + ".py",
            str(item["entrypoint"]).split(":", 1)[1],
        )
        for item in surfaces.get("jobs") or []
        if ":" in str(item.get("entrypoint") or "")
    }
    action_ids = {
        str(item["action_id"]) for item in surfaces.get("actions") or []
    }
    record_types = {
        str(item["record_type"])
        for item in ownership.get("record_types") or []
    }
    tables = {
        str(item["table"]) for item in ownership.get("tables") or []
    }
    mcp_tool_ids = {
        str(item["tool_id"]) for item in surfaces.get("mcp_tools") or []
    }
    startup_hook_ids = {
        str(item["hook_id"]) for item in surfaces.get("startup_hooks") or []
    }

    projected["backend_routes"] = [
        item for item in projected.get("backend_routes") or [] if item not in route_refs
    ]
    projected["frontend_routes"] = [
        item for item in projected.get("frontend_routes") or [] if item not in ui_refs
    ]
    projected["frontend_navigation"] = [
        item
        for item in projected.get("frontend_navigation") or []
        if item not in navigation_refs
    ]
    projected["background_tasks"] = [
        item
        for item in projected.get("background_tasks") or []
        if item not in background_task_refs
        and not any(
            source_path in item and symbol in item
            for source_path, symbol in background_task_entrypoints
        )
    ]
    runtime_actions = projected.get("runtime_actions") or {}
    if runtime_actions.get("status") == "known":
        runtime_actions["items"] = [
            item
            for item in runtime_actions.get("items") or []
            if item.split("|", 1)[0] not in action_ids
        ]
    projected["record_type_owners"] = [
        item
        for item in projected.get("record_type_owners") or []
        if item.split("|", 1)[0] not in record_types
    ]
    projected["table_owners"] = [
        item
        for item in projected.get("table_owners") or []
        if item.split("|", 1)[0] not in tables
    ]
    projected["direct_sql_candidates"] = [
        item
        for item in projected.get("direct_sql_candidates") or []
        if len(item.split("|", 2)) < 2 or item.split("|", 2)[1] not in tables
    ]
    projected["mcp_tools"] = [
        item for item in projected.get("mcp_tools") or [] if item not in mcp_tool_ids
    ]
    projected["startup_hooks"] = [
        item
        for item in projected.get("startup_hooks") or []
        if startup_hook_ids.isdisjoint(item.split("|"))
    ]
    return projected


def build_disabled_module_profile(
    profile: dict[str, Any],
    registry: dict[str, Any],
    *,
    module_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Remove one module and its dependents from a copied build-time Profile."""

    projected_profile = deepcopy(profile)
    projected_registry = deepcopy(registry)
    modules = list(projected_registry.get("modules") or [])
    if sum(item.get("module_id") == module_id for item in modules) != 1:
        raise ValueError(f"runtime module missing or duplicated: {module_id}")

    removed_module_ids = {module_id}
    while True:
        dependent_ids = {
            str(item["module_id"])
            for item in modules
            if item.get("module_id") not in removed_module_ids
            and removed_module_ids.intersection(item.get("dependencies") or [])
        }
        if not dependent_ids:
            break
        removed_module_ids.update(dependent_ids)

    removed_manifests = [
        item for item in modules if item.get("module_id") in removed_module_ids
    ]
    projected_profile["modules"] = [
        item
        for item in projected_profile.get("modules") or []
        if item.get("module_id") not in removed_module_ids
    ]
    projected_registry["modules"] = [
        item for item in modules if item.get("module_id") not in removed_module_ids
    ]
    assembly = projected_registry["assembly"]
    assembly["backend_router_bindings"] = [
        item
        for item in assembly.get("backend_router_bindings") or []
        if item.get("module_id") not in removed_module_ids
    ]
    assembly["jobs"] = [
        item
        for item in assembly.get("jobs") or []
        if item.get("module_id") not in removed_module_ids
    ]
    assembly["startup_hooks"] = [
        item
        for item in assembly.get("startup_hooks") or []
        if item.get("module_id") not in removed_module_ids
    ]
    removed_tool_ids = {
        str(item["tool_id"])
        for manifest in removed_manifests
        for item in (manifest.get("surfaces") or {}).get("mcp_tools") or []
    }
    assembly["mcp_tool_ids"] = [
        item for item in assembly.get("mcp_tool_ids") or [] if item not in removed_tool_ids
    ]

    ui_paths = {
        str(item["path"])
        for manifest in removed_manifests
        for item in (manifest.get("surfaces") or {}).get("ui_routes") or []
    }
    for surface in (assembly.get("frontend_navigation_catalogs") or {}).values():
        for catalog_id, items in surface.items():
            surface[catalog_id] = [
                item for item in items if item.get("path") not in ui_paths
            ]

    effective = projected_registry["effective_system_map"]
    for manifest in removed_manifests:
        effective = _remove_manifest_surfaces(effective, manifest)
    projected_registry["effective_system_map"] = effective
    validate_module_graph(projected_registry["modules"])
    return projected_profile, projected_registry
