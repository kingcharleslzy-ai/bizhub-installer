"""Read-only preflight for this module's existing formal Owner."""
from __future__ import annotations

from typing import Any

from backend.modules.platform.agent_runtime.public import (
    MODULE_OWNER_PREVIEW_SCHEMA_VERSION, first_owner_preview_context_value,
)


def readonly_logistics_recheck(*, waybill_no: str) -> dict[str, Any]:
    """按运单号只读回看 ERPNext 运单和业务单据上记的同号运单。"""
    from backend.modules.platform.operations.public import ErpClient, LedgerError, LedgerUnavailable

    payload: dict[str, Any] = {
        "executed": False,
        "status": "unavailable",
        "tables": ["Shipment", "Delivery Note", "Purchase Receipt", "Stock Entry"],
        "waybill_no": waybill_no,
        "shipment_match_count": 0,
        "source_link_match_count": 0,
        "business_fact_write_enabled": False,
        "direct_sql_writer_enabled": False,
    }
    if not waybill_no:
        payload["reason"] = "missing_waybill_no"
        return payload

    async def readback():
        from .logistics_service import read_waybill_owner_matches

        return await read_waybill_owner_matches(None, waybill_no=waybill_no, limit=20)

    try:
        facts = ErpClient.office_readback_sync(readback())
        found = bool(facts["shipment"])
        payload.update(executed=True, status="matched" if found else "not_found",
                       shipment_match_count=int(found), source_link_match_count=len(facts["source_links"]))
    except (LedgerError, LedgerUnavailable, ValueError) as exc:
        payload.update(status="error", error=str(exc))
    return payload


def preview_module_action(
    *,
    record_type: str,
    action: dict[str, Any],
    formal_apply_owner: str,
) -> dict[str, Any] | None:
    if record_type != "logistics_shipment":
        return None
    waybill_no = str(
        first_owner_preview_context_value(action, "waybill_no", "waybill", "tracking_no", "mailno") or ""
    ).strip()
    missing_context: list[dict[str, Any]] = []
    if not waybill_no:
        missing_context.append(
            {
                "field": "waybill_no",
                "reason": "logistics shipment preview needs waybill_no/tracking_no to recheck existing shipment and source-link state",
            }
        )

    readback = readonly_logistics_recheck(waybill_no=waybill_no)
    already_imported = bool(readback.get("shipment_match_count"))
    owner_decision = "blocked_missing_context"
    if not missing_context:
        owner_decision = (
            "blocked_readback_unavailable" if not readback["executed"] else
            "review_existing_waybill_before_import" if already_imported else "ready_for_existing_owner_dry_run"
        )

    return {
        "schema_version": MODULE_OWNER_PREVIEW_SCHEMA_VERSION,
        "status": "missing_context" if missing_context else "real_owner_preview",
        "preview_executed": True,
        "adapter": "backend/modules/logistics/action_preview.py:preview_module_action",
        "record_type": record_type,
        "owner_decision": owner_decision,
        "owner_reasons": ["missing_context"] if missing_context else ["logistics_readback_recheck_ready"],
        "candidate_actions": [
            {
                "action": "delegate_to_upsert_sf_laas_orders",
                "enabled_in_preview": False,
                "formal_apply_owner": formal_apply_owner,
                "requires_owner_authorization": True,
            }
        ],
        "impact_tables": ["Shipment", "BizHub Shipment Route"],
        "readback_sources": [
            {"kind": "erpnext", "path": "/api/resource/Shipment", "field": "awb_number"},
            {"kind": "api", "path": "/api/logistics/anomalies"},
            {"kind": "erpnext", "tables": readback["tables"], "mode": "read_only"},
        ],
        "missing_context": missing_context,
        "readonly_db_checks": {"logistics_recheck": readback},
        "duplicate_risk": {
            "status": "possible_existing_waybill" if already_imported else "ok",
            "duplicate_count": int(readback.get("shipment_match_count") or 0),
            "source_link_match_count": int(readback.get("source_link_match_count") or 0),
        },
        "readback_paths": [
            "/api/resource/Shipment",
            "/api/logistics/anomalies",
            "/logistics/anomalies",
        ],
        "execution_enabled": False,
        "business_fact_write_enabled": False,
        "direct_mcp_sql_writer_enabled": False,
        "write_performed": False,
        "note": "Logistics owner preview only runs a read-only ERPNext waybill recheck; it does not call upsert_sf_laas_orders.",
    }
