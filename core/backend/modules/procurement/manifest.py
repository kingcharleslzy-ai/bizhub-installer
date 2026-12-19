"""Runtime manifest for customer-neutral procurement."""

from __future__ import annotations

from typing import Any


MODULE_ID = "procurement"
MODULE_VERSION = "0.2.0-settlement-retired"
OWNER_REF = f"{MODULE_ID}:order-owner"


def procurement_module_manifest(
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
            "backend": "backend.modules.procurement",
            "public_api": "backend.modules.procurement.public:settlement_state",
            "frontend_entry": None,
        },
        "dependencies": [
            "kernel.profile_registry",
            "kernel.numeric",
            "platform.agent_attention",
            "trade_core",
            "master_data",
            "inventory",
        ],
        "capabilities": {
            "provides": ["procurement.order", "procurement.receiving", "procurement.receipt-inspection",
                         "attention.policy.procurement"],
            "requires": [
                "kernel.profile-registry",
                "kernel.numeric",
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
