"""Deterministic business closures for issued tax-office invoices."""

from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.master_data.public import master_source, run_standard_read
from backend.modules.trade_core.public import tax_invoice_is_effective

from .party_lookup import is_own_company_identity, normalize_identity, party_name_ids
from .policy import finance_evidence_policy


def _normalized_identifier(value: Any) -> str:
    return "".join(character for character in str(value or "").upper() if character.isalnum())


async def build_issued_tax_invoice_resolution_map(
    db: AsyncSession,
    invoices: Iterable[Any],
) -> dict[int, dict[str, Any]]:
    """Return formal non-order closure reasons keyed by tax invoice id.

    A closure is intentionally not a sales-order allocation. It records why an
    issued invoice is business-complete without guessing a specific order.
    """

    policy = finance_evidence_policy()
    rows = list(invoices)
    resolutions: dict[int, dict[str, Any]] = {}
    dedicated_candidates: list[Any] = []
    for invoice in rows:
        invoice_id = int(invoice.id)
        if not tax_invoice_is_effective(invoice, direction="issued"):
            resolutions[invoice_id] = {
                "kind": "ineffective_invoice",
                "reason": "not_effective_positive",
                "note": "红冲、负票或失效发票已闭合，不参与销售匹配",
            }
            continue
        buyer_name = str(invoice.buyer_legal_name or "").strip()
        buyer_tax_id = str(invoice.buyer_tax_id or "").strip()
        if is_own_company_identity(buyer_name) or is_own_company_identity(buyer_tax_id):
            resolutions[invoice_id] = {
                "kind": "own_company_counterparty",
                "reason": "own_company_counterparty",
                "note": "公司内部往来已闭合，不匹配外部销售",
            }
            continue
        if buyer_name in policy.management_ignored_tax_invoice_customers:
            resolutions[invoice_id] = {
                "kind": "management_ignored_customer",
                "reason": "management_ignored_customer",
                "note": "管理确认排除，已闭合且不参与销售匹配",
            }
            continue
        dedicated_candidates.append(invoice)

    if not dedicated_candidates:
        return resolutions
    dedicated_party_ids = await policy.sales_customer_party_ids_with_role(
        db,
        policy.dedicated_reconciliation_role,
    )
    if not dedicated_party_ids:
        return resolutions

    name_party_ids = await party_name_ids(db, party_ids=dedicated_party_ids)

    identifier_party_ids: dict[str, set[int]] = {}
    identifier_rows = await run_standard_read(
        db,
        lambda connection: [
            (int(row["party_id"]), row.get("normalized_value") or row.get("display_value"))
            for pid in dedicated_party_ids
            for row in master_source(connection).party_identifiers(int(pid))
            if str(row.get("status") or "active") == "active"
        ],
    )
    for party_id, identifier in identifier_rows:
        normalized = _normalized_identifier(identifier)
        if normalized:
            identifier_party_ids.setdefault(normalized, set()).add(int(party_id))

    for invoice in dedicated_candidates:
        buyer_tax_id = _normalized_identifier(invoice.buyer_tax_id)
        candidates = set(name_party_ids.get(normalize_identity(invoice.buyer_legal_name), set()))
        if buyer_tax_id:
            candidates.update(identifier_party_ids.get(buyer_tax_id, set()))
        if len(candidates) != 1:
            continue
        party_id = next(iter(candidates))
        resolutions[int(invoice.id)] = {
            "kind": "dedicated_reconciliation_customer",
            "reason": "dedicated_reconciliation_customer",
            "note": "专属客户对账已闭合，不匹配具体销售单",
            "customer_party_id": party_id,
        }
    return resolutions
