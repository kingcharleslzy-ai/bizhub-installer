"""Runtime manifest for customer-neutral sales."""

from __future__ import annotations

from typing import Any


MODULE_ID = "sales"
MODULE_VERSION = "0.5.0-settlement-retired"
OWNER_REF = f"{MODULE_ID}:order-owner"


def sales_module_manifest(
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
            "backend": "backend.modules.sales",
            "public_api": "backend.modules.sales.public:calculate_segmented_pricing",
            "frontend_entry": None,
        },
        "dependencies": [
            "kernel.profile_registry",
            "trade_core",
            "master_data",
            "inventory",
            "kernel.runtime",
            "procurement",
            "platform.operations",
        ],
        "capabilities": {
            "provides": ["sales.order", "sales.fulfillment", "sales.return", "sales.return-case"],
            "requires": [
                "kernel.profile-registry",
                "trade.order-lifecycle",
                "master-data.identity",
                "inventory.movement",
            ],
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
