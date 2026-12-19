"""Authoritative runtime manifest for generic inventory."""

from __future__ import annotations

from typing import Any


MODULE_ID = "inventory"
MODULE_VERSION = "0.1.0-cp3"
OWNER_REF = f"{MODULE_ID}:movement-owner"


def inventory_module_manifest(
    source_commit: str,
    migrations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _ = migrations
    return {
        "schema_version": "bizhub.runtime-module-manifest.v1",
        "module_id": MODULE_ID,
        "module_version": MODULE_VERSION,
        "source": {"kind": "generic", "commit": source_commit},
        "package": {
            "backend": "backend.modules.inventory",
            "public_api": "backend.modules.inventory.public:count_rows",
            "frontend_entry": None,
        },
        "dependencies": ["kernel.profile_registry", "master_data", "trade_core", "kernel.runtime", "platform.operations"],
        "capabilities": {
            "provides": ["inventory.movement", "inventory.balance", "inventory.stocktake"],
            "requires": ["kernel.profile-registry", "master-data.identity", "master-data.location-catalog"],
        },
        "surfaces": {
            "routes": [],
            "ui_routes": [],
            "jobs": [],
            "mcp_tools": [],
            "actions": [],
            "migrations": [],
        },
        "ownership": {
            "record_types": [],
            "tables": [],
        },
        "activation": {"mode": "build-time", "retains_existing_data_when_disabled": True},
    }
