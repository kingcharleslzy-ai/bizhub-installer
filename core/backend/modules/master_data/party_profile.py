"""Audited owner and shared presentation labels for formal business parties."""

from __future__ import annotations

from collections import defaultdict
import json
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from . import commands, lookup
from .installed import installed_master_data_policy
from .matching import normalize_identity as normalize_master_text
from .public import MasterDataError
from .session_entry import run_standard_read, run_standard_write
from .source import master_source


BUSINESS_PARTY_PROFILE_CONTRACT_VERSION = "bizhub-business-party-profile.v3"


def _clean_text(value: Any, *, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _party_ref_id(value: str) -> int:
    prefix, separator, raw_id = str(value or "").partition(":")
    if prefix != "party" or separator != ":" or not raw_id.isdigit():
        raise ValueError("party canonical reference is invalid")
    return int(raw_id)


def _display_label(canonical_name: str, contacts: Iterable[Any]) -> str:
    canonical = str(canonical_name or "").strip()
    ordered = sorted(
        (
            row
            for row in contacts
            if row.status == "active" and str(row.contact_name or "").strip()
        ),
        key=lambda row: (
            0 if "经理" in str(row.contact_role or "") else 1,
            int(row.id or 0),
        ),
    )
    if not ordered:
        return canonical
    contact = str(ordered[0].contact_name).strip()
    if normalize_master_text(contact) in normalize_master_text(canonical):
        return canonical
    return f"{canonical} · {contact}"


async def load_party_display_labels(
    db: AsyncSession,
    party_ids: Iterable[int | None],
) -> dict[int, str]:
    """Return the one customer-facing label derived from the formal party row."""

    clean_ids = sorted({int(value) for value in party_ids if value not in (None, "")})
    if not clean_ids:
        return {}

    def read(connection) -> dict[int, str]:
        # 经主档取数口，不直读老表；联系人一次取齐再按往来方分（逐家问在全量历史站上一家一趟 ERPNext）。
        source, contacts = master_source(connection), defaultdict(list)
        for contact in source.active_contacts():
            contacts[int(contact["party_id"] or 0)].append(SimpleNamespace(**contact))
        return {
            int(party["id"]): _display_label(party["canonical_name"], contacts.get(int(party["id"]), []))
            for party in source.rows_by_ids("business_parties", clean_ids)
        }

    return await run_standard_read(db, read)


async def load_party_alias_canonical_map(db: AsyncSession) -> dict[str, int]:
    """Map every formal party wording onto its party id (the shared strict index).

    Keys are the master-data format key of the canonical name, legal name and
    every confirmed alias of an active party; a wording two parties share is
    left out, so a caller never folds an ambiguous wording onto one party and
    keeps its own comparison for anything the formal tables do not close.
    """

    index = await run_standard_read(db, lambda connection: lookup.party_name_ids(connection))
    return {key: next(iter(ids)) for key, ids in index.items() if len(ids) == 1}


async def load_party_name_index(db: AsyncSession) -> list[dict[str, Any]]:
    """Every active party with its roles and the names it is spoken by.

    ``names`` are the canonical name and every confirmed alias, as written
    (the caller normalizes); an alias names the party in every role.
    The Director Dock caches this list to open a named customer's page.
    """

    def read(connection):
        source = master_source(connection)
        return (
            sorted((row for row in source.parties() if row["status"] == "active"), key=lambda row: row["id"]),
            source.party_roles(),
            source.aliases("party", ("confirmed",)),
        )

    party_rows, role_rows, alias_rows = await run_standard_read(db, read)
    parties = [SimpleNamespace(**row) for row in party_rows]
    roles: dict[int, set[str]] = {}
    for item in role_rows:
        roles.setdefault(int(item["party_id"]), set()).add(str(item["role_key"]))
    names: dict[int, list[str]] = {}
    # 只认已确认写法（与严格写法索引同一口径）；待定写法不能把总监带到某一家。
    for alias in alias_rows:
        names.setdefault(int(alias["entity_id"] or 0), []).append(str(alias["alias_name"] or "").strip())
    return [
        {
            "party_id": int(party.id),
            "canonical_name": str(party.canonical_name or "").strip(),
            "roles": sorted(roles.get(int(party.id), set())),
            "names": [name for name in names.get(int(party.id), []) if name],
        }
        for party in parties
        if str(party.canonical_name or "").strip()
    ]


async def load_party_role_scoped_name(
    db: AsyncSession,
    party_id: int | None,
    *,
    role_scope: str,
) -> str:
    """Return the formal name one party is written under for one business role.

    A confirmed alias recorded with that role as its ``role_hint`` is the
    registered business wording for the role; without one the canonical name
    is the formal answer.  Callers use
    this instead of repeating a customer literal in a written business field.
    """

    if party_id in (None, ""):
        return ""
    target_id = int(party_id)
    scope = str(role_scope or "").strip()

    def read(connection) -> str:
        source = master_source(connection)
        if scope:
            for alias in source.aliases("party", ("confirmed",)):
                if int(alias["entity_id"] or 0) != target_id:
                    continue
                try:
                    role_hint = json.loads(alias["evidence_json"] or "{}").get("role_hint")
                except (TypeError, ValueError, AttributeError):
                    role_hint = None
                if role_hint == scope and str(alias["alias_name"] or "").strip():
                    return str(alias["alias_name"]).strip()
        row = source.entity("business_parties", target_id)
        return str(row["canonical_name"] or "").strip() if row is not None and row["status"] == "active" else ""

    return await run_standard_read(db, read)


def _profile_change(
    *, party_canonical_ref: str, canonical_name: str, legal_name: str, aliases: Iterable[str], contact_name: str,
    contact_role: str, business_role: str, previous_name_disposition: str, identifiers: Iterable[dict[str, Any]],
    reviewer: str = "management_preview", review_note: str = "",
) -> commands.MasterDataChange:
    # 预览口令只认改什么，不认谁来改：预览和执行前核对都用同一个占位复核人。
    if _clean_text(business_role, limit=40) not in {"customer", "supplier"}:
        raise ValueError("business role must be customer or supplier")
    return commands.MasterDataChange("party_profile", {
        "party_id": _party_ref_id(party_canonical_ref), "canonical_name": canonical_name, "legal_name": legal_name,
        "aliases": list(aliases), "contact_name": contact_name, "contact_role": contact_role,
        "business_role": business_role, "previous_name_disposition": previous_name_disposition,
        "identifiers": [{"identifier_type": item.get("identifierType") or item.get("identifier_type"),
                         "value": item.get("value")} for item in identifiers],
    }, reviewer=reviewer, review_note=review_note)


async def preview_business_party_profile_update(
    db: AsyncSession, *, party_canonical_ref: str, business_role: str = "customer",
    previous_name_disposition: str = "confirmed_alias", identifiers: Iterable[dict[str, Any]] = (), **fields: Any,
) -> dict[str, Any]:
    """Preview one management-confirmed party profile correction (通用主数据处理命令 party_profile)."""

    change = _profile_change(party_canonical_ref=party_canonical_ref, business_role=business_role,
                             previous_name_disposition=previous_name_disposition, identifiers=identifiers, **fields)
    policy = installed_master_data_policy()
    try:
        preview = await run_standard_read(
            db, lambda connection: commands.preview_change_in_transaction(connection, change, policy=policy))
    except MasterDataError as exc:
        raise ValueError(str(exc)) from exc
    return {"contractVersion": BUSINESS_PARTY_PROFILE_CONTRACT_VERSION, "previewToken": preview.preview_digest,
            "partyCanonicalRef": party_canonical_ref, "before": preview.plan["before"], "after": preview.plan["after"],
            "ops": list(preview.plan["ops"])}


async def apply_business_party_profile_update(
    db: AsyncSession, *, party_canonical_ref: str, preview_token: str, reviewer: str, review_note: str,
    business_role: str = "customer", previous_name_disposition: str = "confirmed_alias",
    identifiers: Iterable[dict[str, Any]] = (), commit: bool = True, **fields: Any,
) -> dict[str, Any]:
    """Apply the previewed correction; a change since the preview is refused."""

    identifiers = list(identifiers)
    shape = dict(party_canonical_ref=party_canonical_ref, business_role=business_role,
                 previous_name_disposition=previous_name_disposition, identifiers=identifiers, **fields)
    policy = installed_master_data_policy()

    def work(connection):
        if commands.preview_change_in_transaction(connection, _profile_change(**shape), policy=policy).preview_digest != preview_token:
            raise MasterDataError("master_data_state_generation_drift", "party profile changed after preview")
        change = _profile_change(**shape, reviewer=reviewer, review_note=str(review_note or ""))
        return commands.apply_change_in_transaction(
            connection, commands.preview_change_in_transaction(connection, change, policy=policy), policy=policy)

    try:
        result = await run_standard_write(db, work)
        if commit:
            await db.commit()
        else:
            await db.flush()
    except MasterDataError as exc:
        if commit:
            await db.rollback()
        raise ValueError(str(exc)) from exc
    labels = await load_party_display_labels(db, [_party_ref_id(party_canonical_ref)])
    return {"contractVersion": BUSINESS_PARTY_PROFILE_CONTRACT_VERSION, "actionKey": result.get("action_key"),
            "status": result["disposition"], "partyCanonicalRef": party_canonical_ref,
            "displayLabel": labels.get(_party_ref_id(party_canonical_ref), fields.get("canonical_name")),
            "businessRole": business_role, "previousNameDisposition": previous_name_disposition,
            "identifierCount": len(identifiers), "projectionUnchanged": True}
