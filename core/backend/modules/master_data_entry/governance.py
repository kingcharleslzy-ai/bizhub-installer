"""往来方合并与已确认产品别名变更预览。

往来方合并：单据都在 ERPNext，由主档写口在一个请求里原生合并客户、供应商（单据链接随之迁），
并掉的老编号挂进继任那家的老主档编号子表（总管 11-25 定 E）。老库单据冻结，不再改挂、不再数老表。
"""

from __future__ import annotations

from backend.modules.platform.agent_runtime.public import require_core_business_modules

import hashlib
import json
import uuid
from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.master_data.public import (
    MasterDataError,
    installed_master_data_policy,
    master_source,
    normalize_identity as normalize_master_text,
    run_standard_read,
    run_standard_write,
    writes as standard_writes,
)

from .policy import master_data_entry_policy


HISTORICAL_GOVERNANCE_CONTRACT_VERSION = "bizhub-master-data-historical-governance.v1"


def _preview_token(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _merge_plan(source_canonical_ref: str, target_canonical_ref: str, remember_source_as_alias: bool):
    source_id = _party_id(source_canonical_ref)
    target_id = _party_id(target_canonical_ref)

    def plan(connection) -> dict[str, Any]:
        return standard_writes.merge_party_plan(
            connection, source_party_id=source_id, target_party_id=target_id,
            remember_source_as_alias=bool(remember_source_as_alias))

    return plan


def _party_id(canonical_ref: str) -> int:
    prefix, separator, raw_id = str(canonical_ref or "").partition(":")
    if prefix != "party" or separator != ":" or not raw_id.isdigit():
        raise ValueError("party canonical reference is invalid")
    return int(raw_id)


async def preview_business_party_merge(
    db: AsyncSession,
    *,
    source_canonical_ref: str,
    target_canonical_ref: str,
    remember_source_as_alias: bool = True,
) -> dict[str, Any]:
    """Preview one formal party merge without relying on raw-name similarity (ERPNext native merge)."""

    try:
        plan = await run_standard_read(db, _merge_plan(source_canonical_ref, target_canonical_ref, remember_source_as_alias))
    except MasterDataError as exc:
        raise ValueError(exc.message) from exc
    return {
        "contractVersion": HISTORICAL_GOVERNANCE_CONTRACT_VERSION,
        "previewToken": _preview_token(plan),
        "sourceCanonicalRef": source_canonical_ref,
        "sourceCanonicalLabel": plan["source"]["canonical_name"],
        "targetCanonicalRef": target_canonical_ref,
        "targetCanonicalLabel": plan["target"]["canonical_name"],
        "referenceCounts": {},
        "affectedBusinessRowCount": 0,
        "aliasCount": len(plan["alias_moves"]),
        "contactMoves": plan["contact_moves"],
        "rolesAdded": plan["roles_added"],
        "rememberSourceAsAlias": bool(remember_source_as_alias),
        "sourceNameDisposition": "confirmed_alias" if remember_source_as_alias else "rejected_erroneous_name",
        "projectionBefore": {},
        "writeBoundary": "ERPNext native customer/supplier merge with the merged party id kept on the successor",
    }


async def apply_business_party_merge(
    db: AsyncSession,
    *,
    source_canonical_ref: str,
    target_canonical_ref: str,
    remember_source_as_alias: bool = True,
    preview_token: str,
    reviewer: str,
    review_note: str,
    commit: bool = True,
) -> dict[str, Any]:
    """原生合并一次交 ERPNext（要么全成要么全不成）；``commit`` 只是旧调用方的写法，本地不写一行。"""

    require_core_business_modules(master_data_entry_policy().required_business_modules)
    action_key = f"mdg-{uuid.uuid4().hex}"
    plan_of = _merge_plan(source_canonical_ref, target_canonical_ref, remember_source_as_alias)

    def merge_master_data(connection) -> dict[str, Any]:
        plan = plan_of(connection)
        if _preview_token(plan) != preview_token:
            raise ValueError("party references changed after preview; refresh before applying")
        standard_writes.merge_party_master_data(
            connection, plan, reviewer=reviewer, review_note=review_note, policy=installed_master_data_policy())
        standard_writes.record_governance_action(
            connection, action_key=action_key, source_kind="business_parties", source_field="canonical_ref",
            domain="party", raw_text=plan["source"]["canonical_name"],
            normalized_text=normalize_master_text(plan["source"]["canonical_name"]),
            canonical_ref=target_canonical_ref, entity_id=int(plan["target"]["id"]),
            label=plan["target"]["canonical_name"], affected_rows=[int(plan["source"]["id"])],
            before={"source": plan["source"]}, after={"target": plan["target"]}, reviewer=reviewer,
            review_note=review_note)
        return plan

    try:
        await run_standard_write(db, merge_master_data)
    except MasterDataError as exc:
        raise ValueError(exc.message) from exc
    return {
        "contractVersion": HISTORICAL_GOVERNANCE_CONTRACT_VERSION,
        "actionKey": action_key,
        "status": "applied",
        "sourceCanonicalRef": source_canonical_ref,
        "targetCanonicalRef": target_canonical_ref,
        "affectedBusinessRowCount": 0,
        "rememberSourceAsAlias": bool(remember_source_as_alias),
        "projectionUnchanged": True,
    }


async def preview_confirmed_product_alias_change(
    db: AsyncSession,
    *,
    raw_text: str,
    action: str,
    selected_canonical_ref: str | None = None,
) -> dict[str, Any]:
    action = str(action or "").strip().casefold()
    if action not in {"reassign", "deprecate"}:
        raise ValueError("confirmed product alias action must be reassign or deprecate")
    normalized = normalize_master_text(raw_text)
    if not normalized:
        raise ValueError("confirmed product alias text is required")
    prefix, separator, raw_id = str(selected_canonical_ref or "").partition(":")

    def read(connection):
        # 别名、产品都从主档取数口读（ERPNext）。
        catalog = master_source(connection)
        rows = sorted((SimpleNamespace(**row) for row in catalog.aliases("product", ("confirmed",))
                       if row["normalized_alias"] == normalized), key=lambda row: int(row.id))
        owners = sorted({int(row.entity_id) for row in rows})
        found = catalog.standard_resource("products", owners[0]) if len(owners) == 1 else None
        wanted = catalog.standard_resource("products", int(raw_id)) if raw_id.isdigit() else None
        return (rows, owners, None if found is None else SimpleNamespace(**dict(found)),
                None if wanted is None else SimpleNamespace(**dict(wanted)))

    aliases, source_ids, source, target = await run_standard_read(db, read)
    if not aliases:
        raise ValueError("confirmed product alias was not found")
    if len(source_ids) != 1:
        raise ValueError("confirmed product alias has multiple current owners")
    if source is None:
        raise ValueError("confirmed product alias owner is missing")
    if action != "reassign":
        target = None
    else:
        if prefix != "product" or separator != ":" or not raw_id.isdigit():
            raise ValueError("target product canonical reference is invalid")
        if target is None or target.status != "active" or target.id == source.id:
            raise ValueError("target product must be a different active product")
    token_payload = {
        "normalized": normalized,
        "action": action,
        "aliasRows": [
            {"id": int(row.id), "productId": int(row.entity_id), "status": row.alias_status}
            for row in aliases
        ],
        "targetId": int(target.id) if target else None,
    }
    return {
        "contractVersion": HISTORICAL_GOVERNANCE_CONTRACT_VERSION,
        "previewToken": _preview_token(token_payload),
        "rawText": raw_text,
        "normalizedText": normalized,
        "action": action,
        "sourceCanonicalRef": f"product:{source.id}",
        "sourceCanonicalLabel": source.canonical_name,
        "selectedCanonicalRef": f"product:{target.id}" if target else None,
        "selectedCanonicalLabel": target.canonical_name if target else "",
        "affectedAliasIds": [int(row.id) for row in aliases],
        "writeBoundary": "confirmed product alias ownership only",
    }
