"""Formal procurement invoices, supplier payments, and invoice-line reconciliation."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, ROUND_HALF_EVEN
from typing import Any, Iterable
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import DecimalSpec, canonical_invoice_number, quantize_decimal
from backend.modules.master_data.public import entity_record
from backend.modules.master_data.public import normalize_identity as normalize_master_text
from .policy import procurement_settlement_policy as _policy
from backend.modules.sales_settlement.public import (
    parse_money,
)

_NUMERIC_SCALE_2_EVEN = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_EVEN, signed_zero=True)
_NUMERIC_SCALE_2_UP = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_UP, signed_zero=True)


TAX_CLASSIFICATION_PREFIX_RE = re.compile(r"^(?:\*[^*]+\*)+")


def _routed_actions() -> dict[str, str]:
    """转给客户模块的发票路由：路由名 → 落账动作 ``routed_<路由名>``。"""

    return {route: f"routed_{route}" for route in _policy().invoice_route_targets}


def manual_business_classification_actions() -> dict[str, str]:
    return {"ordinary": "classified_ordinary", "expense": "non_procurement", **_routed_actions()}


def _procurement_unit_word_lists() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Inner/package word lists for the three regexes below.

    Always the reviewed constants in ``master_data_extensions``
    (``_REVIEWED_INNER_UNITS``/``_REVIEWED_PACKAGE_UNITS``, byte-for-byte in
    their declared order). These are a *parsing* vocabulary -- which strings a
    workshop note may use as an inner/package unit -- not the unit table's
    dimension classification. Deriving them from the published
    ``measurement_units`` snapshot (W4b-B, retired 2026-09-19) broke live
    procurement amount checks once PR-b0 warmed the snapshot up: the table's
    pre-existing rows are authoritative, and there "卷"/"桶" resolve to
    ``material-*`` codes under ``dimension="material_package"``, so they fell
    out of the package group and "100米一卷" stopped matching. The snapshot
    keeps serving canonicalization/factors elsewhere; it never feeds these
    regexes again.
    """

    return _policy().unit_word_lists()


_PROCUREMENT_PACKAGE_REGEX_CACHE: dict[str, tuple[re.Pattern, re.Pattern, re.Pattern]] = {}


def _procurement_package_regexes() -> tuple[re.Pattern, re.Pattern, re.Pattern]:
    """Compile the forward/reverse/price-basis regexes, cached by exact word lists.

    Template bytes and ``re.IGNORECASE`` are byte-for-byte the same as the
    retired module-level constants; only which words populate
    ``inner``/``outer`` is now call-time (see ``_procurement_unit_word_lists``).
    """

    inner, package = _procurement_unit_word_lists()
    cache_key = "|".join(inner) + "##" + "|".join(package)
    cached = _PROCUREMENT_PACKAGE_REGEX_CACHE.get(cache_key)
    if cached is not None:
        return cached
    forward_re = re.compile(
        rf"(?P<factor>[0-9]+(?:\.[0-9]+)?)\s*"
        rf"(?P<inner>{'|'.join(inner)})\s*"
        rf"(?:[/／]|每|一)\s*(?P<outer>{'|'.join(package)})",
        re.IGNORECASE,
    )
    reverse_re = re.compile(
        rf"(?:每|一)\s*(?P<outer>{'|'.join(package)})\s*"
        rf"(?:含|装)?\s*(?P<factor>[0-9]+(?:\.[0-9]+)?)\s*"
        rf"(?P<inner>{'|'.join(inner)})",
        re.IGNORECASE,
    )
    price_basis_re = re.compile(
        rf"(?:[/／]|每)\s*(?P<unit>{'|'.join(inner)})",
        re.IGNORECASE,
    )
    compiled = (forward_re, reverse_re, price_basis_re)
    # A single-entry cache: the snapshot changes at most once per apply, so
    # there is never a reason to keep more than the current word lists' regex.
    _PROCUREMENT_PACKAGE_REGEX_CACHE.clear()
    _PROCUREMENT_PACKAGE_REGEX_CACHE[cache_key] = compiled
    return compiled


class ProcurementSettlementError(ValueError):
    """A procurement settlement operation failed a formal owner gate."""


def _money(value: Any, *, field: str, allow_zero: bool = False) -> Decimal:
    return parse_money(
        value,
        field=field,
        error_type=ProcurementSettlementError,
        allow_zero=allow_zero,
    )


def _signed_money(value: Any, *, field: str, allow_zero: bool = False) -> Decimal:
    try:
        parsed = quantize_decimal(Decimal(str(value)), _NUMERIC_SCALE_2_UP)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ProcurementSettlementError(f"{field}_invalid") from exc
    if parsed is None or (parsed == 0 and not allow_zero):
        raise ProcurementSettlementError(f"{field}_must_be_nonzero")
    return parsed


parse_procurement_money = _money
parse_procurement_signed_money = _signed_money


def _normalized_procurement_unit(value: Any) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or "")).strip().casefold()
    # Master Data owns confirmed unit equivalence. Unknown spellings remain
    # distinct; this does not add package syntax or infer conversions.
    return _policy().unit_code(normalized) or normalized


# ------------------------------------------------------------------ 通用结算写入（迁移第 3 步）
# 分摊、冲销经通用采购的写入原语在本会话事务里落到标准表；企业模块只提供采购行事实
# （采购行金额、供应方是否已确认）和企业专属的拦截（税票作废、来源供应方匹配）。


def procurement_amount_candidates(
    *,
    unit_price: Any,
    quantity: Any,
    quantity_unit: Any,
    notes: Any = "",
    price_expression: Any = "",
) -> tuple[Decimal, ...]:
    """Return only unit-compatible amount candidates for one procurement row.

    The direct candidate covers price and quantity expressed in the same unit:
    a price expression whose basis is another unit (``11元/米`` against 卷)
    never yields price × quantity.  A package candidate is added only when the
    source notes declare an exact inner-unit/package conversion such as
    ``100米一卷`` or ``每箱装20瓶``, and its inner unit must match that basis.
    No compatible candidate means the source does not close the amount.
    """

    try:
        price = Decimal(str(unit_price))
        purchase_quantity = Decimal(str(quantity))
    except (InvalidOperation, TypeError, ValueError):
        return ()
    if not price.is_finite() or not purchase_quantity.is_finite():
        return ()

    quantity_unit_normalized = _normalized_procurement_unit(quantity_unit)
    evidence_text = unicodedata.normalize(
        "NFKC",
        f"{notes or ''} {price_expression or ''}",
    )
    forward_re, reverse_re, price_basis_re = _procurement_package_regexes()
    basis_match = price_basis_re.search(
        unicodedata.normalize("NFKC", str(price_expression or ""))
    )
    price_basis = (
        _normalized_procurement_unit(basis_match.group("unit"))
        if basis_match
        else ""
    )
    candidates = [price * purchase_quantity] if not price_basis or price_basis == quantity_unit_normalized else []
    for pattern in (forward_re, reverse_re):
        for match in pattern.finditer(evidence_text):
            outer_unit = _normalized_procurement_unit(match.group("outer"))
            inner_unit = _normalized_procurement_unit(match.group("inner"))
            if outer_unit != quantity_unit_normalized:
                continue
            if price_basis and price_basis != inner_unit:
                continue
            factor = Decimal(match.group("factor"))
            if factor <= 0:
                continue
            candidate = price * purchase_quantity * factor
            if candidate not in candidates:
                candidates.append(candidate)
    return tuple(candidates)


def normalize_procurement_invoice_number(value: Any, *, allow_empty: bool = False) -> str:
    normalized = canonical_invoice_number(value)
    if normalized is not None:
        return normalized
    # Nothing invoice-like survives the grammar: with ``allow_empty`` that is an
    # unnumbered invoice, without it an invalid number.
    if allow_empty and not re.search(r"[0-9A-Z]", str(value or "").strip().upper()):
        return f"UNNUMBERED-{uuid4().hex.upper()}"
    raise ProcurementSettlementError("invoice_number_invalid")


def normalize_procurement_payment_reference(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
    return re.sub(r"\s+", "", text)


def _normalized_item_name(value: Any) -> str:
    raw = TAX_CLASSIFICATION_PREFIX_RE.sub("", str(value or "").strip())
    return normalize_master_text(raw)


def _line_key(invoice_id: int, index: int, item: dict[str, Any]) -> str:
    stable = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(stable.encode("utf-8")).hexdigest()[:16]
    return f"{index}:{digest}"


def _candidate_key(invoice_id: int, line_key: str) -> str:
    return f"tax_invoice:{int(invoice_id)}:line:{line_key}"


def _tax_invoice_auto_effective(invoice: Any) -> bool:
    return _policy().tax_invoice_is_effective(invoice, direction="received")


def _tax_invoice_signed_total(invoice: Any) -> Decimal:
    raw = quantize_decimal(Decimal(str(invoice.total_amount or 0)), _NUMERIC_SCALE_2_EVEN)
    if invoice.positive_flag == "negative":
        return -abs(raw)
    if invoice.positive_flag == "positive":
        return abs(raw)
    return raw


def parse_received_invoice_lines(invoice: Any) -> list[dict[str, Any]]:
    try:
        raw_items = json.loads(invoice.line_items_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        raw_items = []
    if not isinstance(raw_items, list):
        raw_items = []
    output: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or raw.get("item_name") or "").strip()
        if not name:
            continue
        amount = Decimal(str(raw.get("amount") or 0))
        tax_amount = Decimal(str(raw.get("tax_amount") or 0))
        gross = quantize_decimal(amount + tax_amount, _NUMERIC_SCALE_2_EVEN)
        if invoice.positive_flag == "negative":
            gross = -abs(gross)
        normalized_name = _normalized_item_name(name)
        is_discount_line = (
            invoice.positive_flag == "positive"
            and gross < 0
            and not str(raw.get("spec") or "").strip()
            and not str(raw.get("unit") or "").strip()
            and not str(raw.get("quantity") or "").strip()
        )
        if is_discount_line:
            parent = next(
                (
                    item
                    for item in reversed(output)
                    if item["normalized_name"] == normalized_name
                    and Decimal(str(item["gross_amount"])) > 0
                ),
                None,
            )
            if parent is not None:
                parent["amount_without_tax"] = quantize_decimal(Decimal(str(parent["amount_without_tax"])) + amount, _NUMERIC_SCALE_2_EVEN)
                parent["tax_amount"] = quantize_decimal(Decimal(str(parent["tax_amount"])) + tax_amount, _NUMERIC_SCALE_2_EVEN)
                parent["gross_amount"] = quantize_decimal(Decimal(str(parent["gross_amount"])) + gross, _NUMERIC_SCALE_2_EVEN)
                parent["_source_items"].append(raw)
                merged_line_key = _line_key(
                    int(invoice.id),
                    int(parent["line_index"]),
                    {"merged_items": parent["_source_items"]},
                )
                parent["line_key"] = merged_line_key
                parent["candidate_key"] = _candidate_key(
                    int(invoice.id), merged_line_key
                )
                continue
        line_key = _line_key(int(invoice.id), index, raw)
        output.append(
            {
                "line_key": line_key,
                "candidate_key": _candidate_key(int(invoice.id), line_key),
                "line_index": index,
                "name": TAX_CLASSIFICATION_PREFIX_RE.sub("", name).strip(),
                "normalized_name": normalized_name,
                "spec": str(raw.get("spec") or "").strip(),
                "unit": str(raw.get("unit") or "").strip(),
                "quantity": raw.get("quantity"),
                "unit_price": raw.get("unit_price"),
                "amount_without_tax": quantize_decimal(amount, _NUMERIC_SCALE_2_EVEN),
                "tax_amount": quantize_decimal(tax_amount, _NUMERIC_SCALE_2_EVEN),
                "gross_amount": gross,
                "_source_items": [raw],
            }
        )
    if not output and _tax_invoice_signed_total(invoice) != 0:
        line_key = _line_key(
            int(invoice.id),
            1,
            {"name": "整张发票", "total_amount": str(invoice.total_amount)},
        )
        output.append(
            {
                "line_key": line_key,
                "candidate_key": _candidate_key(int(invoice.id), line_key),
                "line_index": 1,
                "name": "整张发票",
                "normalized_name": "",
                "spec": "",
                "unit": "",
                "quantity": None,
                "unit_price": None,
                "amount_without_tax": Decimal(str(invoice.amount_without_tax or 0)),
                "tax_amount": Decimal(str(invoice.tax_amount or 0)),
                "gross_amount": _tax_invoice_signed_total(invoice),
            }
        )
    for item in output:
        item.pop("_source_items", None)
    return output


async def _resolve_material_exact(
    db: AsyncSession, raw_name: Any
) -> tuple[Any | None, str]:
    """发票行品名 → 唯一物料（统一查找：只认完全一致的正式名或已确认写法）。"""

    text = TAX_CLASSIFICATION_PREFIX_RE.sub("", str(raw_name or "").strip())
    found = await _policy().resolve_master_data(db, "material", text)
    if not found.resolved or found.entity_id is None:
        return None, ""
    return await entity_record(db, "material", int(found.entity_id)), found.method


async def _resolve_unit_exact(
    db: AsyncSession, raw_unit: Any
) -> tuple[Any | None, str]:
    """发票行单位 → 唯一计量单位（统一查找：代码、名称或已确认写法完全一致）。"""

    found = await _policy().resolve_master_data(db, "unit", str(raw_unit or "").strip())
    if not found.resolved or found.entity_id is None:
        return None, ""
    return await entity_record(db, "unit", int(found.entity_id)), found.method


async def build_procurement_invoice_reconciliation_plan(
    db: AsyncSession,
    *,
    year: int | None = None,
    candidate_keys: Iterable[str] = (),
    tax_invoice_ids: Iterable[int] = (),
) -> dict[str, Any]:
    _ = (db, year)
    selected_candidate_keys = {
        str(value).strip() for value in candidate_keys if str(value).strip()
    }
    selected_tax_invoice_ids = {
        int(value) for value in tax_invoice_ids
    }
    tax_rows: list[Any] = []
    resolutions: dict[str, Any] = {}
    allocations: dict[int, list[dict[str, Any]]] = {}
    items: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for invoice in tax_rows:
        invoice_lines = parse_received_invoice_lines(invoice)
        invoice_allocations = allocations.get(int(invoice.id), ())
        allocated = sum((row["allocated_amount"] for row in invoice_allocations), Decimal(0))
        for line in invoice_lines:
            candidate_key = str(line["candidate_key"])
            current_resolution = resolutions.get(candidate_key)
            if (
                current_resolution is not None
                and current_resolution.action != "classified_ordinary"
            ):
                skipped.append(
                    {
                        "tax_invoice_id": int(invoice.id),
                        "candidate_key": candidate_key,
                        "reason": f"resolved:{current_resolution.action}",
                    }
                )
                continue
            if invoice_allocations and allocated == _tax_invoice_signed_total(invoice):
                skipped.append({
                    "tax_invoice_id": int(invoice.id),
                    "candidate_key": candidate_key,
                    "reason": "already_fully_allocated",
                })
                continue
            items.append(
                {
                    "candidate_key": candidate_key,
                    "tax_invoice_id": int(invoice.id),
                    "invoice_number": invoice.invoice_number,
                    "invoice_date": invoice.invoice_date,
                    "invoice_total_amount": _tax_invoice_signed_total(invoice),
                    "invoice_status": invoice.invoice_status,
                    "positive_flag": invoice.positive_flag,
                    "seller_legal_name": invoice.seller_legal_name,
                    "seller_tax_id": invoice.seller_tax_id,
                    "buyer_legal_name": invoice.buyer_legal_name,
                    "buyer_tax_id": invoice.buyer_tax_id,
                    "supplier_name": invoice.seller_legal_name,
                    "line": line,
                    "classification": (
                        "ordinary"
                        if current_resolution is not None
                        and current_resolution.action == "classified_ordinary"
                        else "unclassified"
                    ),
                    "action": "review",
                    "target_procurement_id": None,
                    "reason": (
                        "management_classified_ordinary"
                        if current_resolution is not None
                        and current_resolution.action == "classified_ordinary"
                        else "agent_review_required"
                    ),
                }
            )
    if selected_candidate_keys or selected_tax_invoice_ids:
        items = [
            item
            for item in items
            if (
                not selected_candidate_keys
                or item["candidate_key"] in selected_candidate_keys
            )
            and (
                not selected_tax_invoice_ids
                or int(item["tax_invoice_id"]) in selected_tax_invoice_ids
            )
        ]
        skipped = [
            item
            for item in skipped
            if (
                not selected_candidate_keys
                or item["candidate_key"] in selected_candidate_keys
            )
            and (
                not selected_tax_invoice_ids
                or int(item["tax_invoice_id"]) in selected_tax_invoice_ids
            )
        ]
    return {
        "schema_version": "procurement_invoice_reconciliation.v1",
        "year": year,
        "selection": {
            "candidate_keys": sorted(selected_candidate_keys),
            "tax_invoice_ids": sorted(selected_tax_invoice_ids),
        },
        "items": items,
        "skipped": skipped,
        "bucket_counts": {
            classification: sum(
                1
                for item in items
                if item["classification"] == classification
            )
            for classification in (
                "unclassified",
                "ordinary",
            )
        },
        "link_count": 0,
        "create_count": 0,
        "review_count": sum(1 for item in items if item["action"] == "review"),
        "ordinary_review_count": 0,
        "routed_count": 0,
    }


async def list_invoice_derived_candidates(
    db: AsyncSession,
    *,
    year: int | None = None,
    tax_invoice_ids: Iterable[int] = (),
) -> dict[str, Any]:
    selected_tax_invoice_ids = {
        int(value) for value in tax_invoice_ids
    }
    plan = await build_procurement_invoice_reconciliation_plan(
        db,
        year=year,
        tax_invoice_ids=selected_tax_invoice_ids,
    )
    items = [
        {
            **item,
            "status": "needs_agent",
        }
        for item in plan["items"]
    ]
    resolved_items: list[dict[str, Any]] = []
    for resolution, invoice in ():
        line = next(
            (
                item
                for item in parse_received_invoice_lines(invoice)
                if str(item["line_key"]) == str(resolution.invoice_line_key)
            ),
            None,
        )
        resolved_items.append(
            {
                "candidate_key": resolution.candidate_key,
                "tax_invoice_id": int(invoice.id),
                "invoice_number": invoice.invoice_number,
                "invoice_date": invoice.invoice_date,
                "supplier_name": invoice.seller_legal_name,
                "line": line or {"name": "发票行", "gross_amount": None},
                "action": resolution.action,
                "classification": {
                    "classified_ordinary": "ordinary",
                    "non_procurement": "expense",
                    **{routed: route for route, routed in _routed_actions().items()},
                    "rejected_for_procurement": (
                        "red_invoice"
                        if "route:red_invoice" in str(resolution.notes or "")
                        else "ordinary"
                    ),
                }.get(resolution.action, "ordinary"),
                "procurement_id": resolution.procurement_id,
                "target_owner": resolution.target_owner,
                "notes": resolution.notes,
                "resolved_by": resolution.resolved_by,
                "resolved_at": resolution.resolved_at,
            }
        )
    return {
        "schema_version": plan["schema_version"],
        "year": year,
        "items": items,
        "resolved_items": resolved_items,
        "count": len(items),
        "resolved_count": len(resolved_items),
        "bucket_counts": plan["bucket_counts"],
        "ready_auto_count": 0,
        "ready_route_count": 0,
        "review_count": len(items),
    }


def validate_received_tax_invoice_business_classification(state: dict[str, Any]) -> None:
    from types import SimpleNamespace

    facts = state["facts"]
    invoice = SimpleNamespace(**facts["invoice"])
    if invoice.direction != "received" or facts["return"] or not _tax_invoice_auto_effective(invoice):
        raise ProcurementSettlementError("tax_invoice_classification_locked_by_tax_status")
    if facts["allocations"] or any(row["action"] in {"created_procurement", "linked_existing"}
                                   for row in facts["resolutions"]):
        raise ProcurementSettlementError("invoice_business_classification_locked_by_allocation")
    if not facts["line_items"]:
        raise ProcurementSettlementError("tax_invoice_face_lines_missing")


async def set_received_tax_invoice_business_classification(entries, states, receipt):
    """一次事务写全部已预览税票的标签和答复回执；版本由 Frappe 保存单据时在锁内复核。"""
    from .erpnext_ledger import ErpClient

    actions = []
    for entry in entries:
        name, label = entry["tax_invoice_id"], entry["classification"]
        state = states[name]
        validate_received_tax_invoice_business_classification(state)
        if label not in manual_business_classification_actions() or not state["modified"] or state["name"] != name:
            raise ProcurementSettlementError("invoice_business_classification_invalid")
        if state["classification"] != label:
            actions.append({"op": "set", "doctype": "VAT Invoice", "name": name,
                            "values": {"bizhub_business_classification": label, "modified": state["modified"]}})
        actions.append({"op": "comment", "doctype": "VAT Invoice", "name": name, "note": receipt})
    erp = ErpClient.from_settings()
    try:
        return await erp.apply(actions)
    finally:
        await erp.close()
