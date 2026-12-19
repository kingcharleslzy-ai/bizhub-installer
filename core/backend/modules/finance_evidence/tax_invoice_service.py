"""Owner and read projections for official tax-office invoice archives."""

from __future__ import annotations

from backend.modules.platform.agent_runtime.public import require_core_business_modules
from .public import (
    require_finance_evidence_module_enabled,
)
from backend.modules.trade_core.public import tax_invoice_is_effective
from .document_owner import tax_invoice_key_facts

import hashlib
import json
import mimetypes
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.sales.public import InvoiceShipmentCoverage

from backend.timeutils import utc_now
from backend.modules.platform.evidence.public import (
    normalize_managed_sales_storage_key,
    resolve_managed_sales_storage_key,
)
from .issued_invoice_resolution import build_issued_tax_invoice_resolution_map
from .policy import finance_evidence_policy
from backend.kernel.runtime.public import canonical_invoice_number
from backend.modules.platform.operations.public import (
    DIRECTION,
    ErpClient,
    LedgerUnavailable,
    current_amendment,
    invoice_key,
    record_live_data_correction_workflow,
)

from backend.kernel.runtime.public import DecimalSpec, quantize_decimal

_NUMERIC_SCALE_2_UP = DecimalSpec("scale_2", 2, rounding=ROUND_HALF_UP, signed_zero=True)


ARCHIVE_SCHEMA_VERSION = "tax_invoice_archive.v1"
DATE_CORRECTION_SCHEMA_VERSION = "tax_invoice_date_correction.v1"
_ARCHIVE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{5,159}$")
_DIRECTIONS = {"issued", "received"}
_POSITIVE_FLAGS = {"positive", "negative", "unknown"}
# 发票从哪里采集来只是来源：税局导出、好会计同步、我们发出/收到的发票邮件。
_SOURCE_KINDS = {"tax_office_export", "chanjet_openapi", "mail"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class TaxInvoiceArchiveError(ValueError):
    def __init__(self, message: str = "", *, risk_code: str | None = None) -> None:
        super().__init__(message)
        # 写入程序自报的审核原因，接住异常转成结果的地方原样带出（不再按错误字眼归类）。
        self.risk_code = risk_code


def normalize_tax_invoice_date_correction(payload: Any) -> dict[str, Any]:
    """Validate one exact, source-backed Chanjet calendar-date correction."""

    if not isinstance(payload, dict):
        raise TaxInvoiceArchiveError("date_correction_payload_invalid")
    if str(payload.get("schema_version") or "") != DATE_CORRECTION_SCHEMA_VERSION:
        raise TaxInvoiceArchiveError(
            f"schema_version_must_be:{DATE_CORRECTION_SCHEMA_VERSION}"
        )
    correction_ref = _text(
        payload.get("correction_ref"),
        field="correction_ref",
        required=True,
    )
    if not _ARCHIVE_REF_RE.fullmatch(correction_ref):
        raise TaxInvoiceArchiveError("correction_ref_invalid")
    actor = _text(payload.get("actor"), field="actor", required=True)
    reason = _text(payload.get("reason"), field="reason", required=True)
    if len(reason) < 10:
        raise TaxInvoiceArchiveError("date_correction_reason_too_short")
    source_metadata_sha256 = _text(
        payload.get("source_metadata_sha256"),
        field="source_metadata_sha256",
        required=True,
    ).casefold()
    if not _SHA256_RE.fullmatch(source_metadata_sha256):
        raise TaxInvoiceArchiveError("source_metadata_sha256_invalid")
    source_metadata_ref = _text(
        payload.get("source_metadata_ref"),
        field="source_metadata_ref",
        required=True,
    )
    raw_corrections = payload.get("corrections")
    if not isinstance(raw_corrections, list) or not raw_corrections:
        raise TaxInvoiceArchiveError("date_corrections_invalid")

    corrections: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    seen_identities: set[tuple[str, str, str]] = set()
    for raw in raw_corrections:
        if not isinstance(raw, dict):
            raise TaxInvoiceArchiveError("date_correction_row_invalid")
        try:
            invoice_id = int(raw.get("invoice_id"))
        except (TypeError, ValueError) as exc:
            raise TaxInvoiceArchiveError("date_correction_invoice_id_invalid") from exc
        if invoice_id <= 0 or invoice_id in seen_ids:
            raise TaxInvoiceArchiveError("date_correction_invoice_id_duplicate")
        direction = _text(raw.get("direction"), field="direction", required=True)
        if direction not in _DIRECTIONS:
            raise TaxInvoiceArchiveError("date_correction_direction_invalid", risk_code="business_direction_conflict")
        own_company_tax_id = _text(
            raw.get("own_company_tax_id"),
            field="own_company_tax_id",
            required=True,
        )
        normalized_invoice_number = normalize_tax_invoice_number(
            raw.get("normalized_invoice_number")
        )
        identity = (
            own_company_tax_id,
            direction,
            normalized_invoice_number,
        )
        if identity in seen_identities:
            raise TaxInvoiceArchiveError("date_correction_identity_duplicate")
        before_date = _date(raw.get("before_date"))
        after_date = _date(raw.get("after_date"))
        if after_date - before_date != timedelta(days=1):
            raise TaxInvoiceArchiveError("date_correction_must_be_plus_one_day")
        source_ref = _text(
            raw.get("source_ref"),
            field="source_ref",
            required=True,
        )
        if not source_ref.startswith("chanjet:"):
            raise TaxInvoiceArchiveError("date_correction_source_ref_invalid")
        corrections.append(
            {
                "invoice_id": invoice_id,
                "own_company_tax_id": own_company_tax_id,
                "direction": direction,
                "normalized_invoice_number": normalized_invoice_number,
                "source_ref": source_ref,
                "before_date": before_date,
                "after_date": after_date,
            }
        )
        seen_ids.add(invoice_id)
        seen_identities.add(identity)

    return {
        "schema_version": DATE_CORRECTION_SCHEMA_VERSION,
        "correction_ref": correction_ref,
        "actor": actor,
        "reason": reason,
        "source_metadata_sha256": source_metadata_sha256,
        "source_metadata_ref": source_metadata_ref,
        "corrections": corrections,
    }


async def build_tax_invoice_date_correction_plan(
    db: AsyncSession,
    *,
    payload: Any,
) -> dict[str, Any]:
    _ = (db, payload)
    raise TaxInvoiceArchiveError("legacy_tax_invoice_store_retired")


async def apply_tax_invoice_date_correction(
    db: AsyncSession,
    *,
    payload: Any,
    environment: str = "local",
    backup_ref: str = "",
    commit_short: str | None = None,
) -> dict[str, Any]:
    """旧 SQLite 税票归档表已封存停用，不再支持旧表日期更正。"""
    _ = (db, payload, environment, backup_ref, commit_short)
    raise TaxInvoiceArchiveError("legacy_tax_invoice_store_retired")


TAX_INVOICE_NUMBER_MAX_LENGTH = 80


def normalize_tax_invoice_number(value: Any) -> str:
    # Tax-archive policy strips separators like the sales/procurement rules
    # (the pre-#746 behavior) and allows 8-80 characters.
    normalized = canonical_invoice_number(value)
    if normalized is None or len(normalized) > TAX_INVOICE_NUMBER_MAX_LENGTH:
        raise TaxInvoiceArchiveError("invoice_number_invalid")
    return normalized


def _money(value: Any, *, field: str) -> Decimal:
    try:
        result = quantize_decimal(Decimal(str(value)), _NUMERIC_SCALE_2_UP)
        if result is None:
            raise ValueError("nonfinite_money")
        return result
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise TaxInvoiceArchiveError(f"{field}_invalid") from exc


def _date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()[:10]
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise TaxInvoiceArchiveError("invoice_date_invalid") from exc


def _text(value: Any, *, field: str, required: bool = False) -> str:
    normalized = str(value or "").strip()
    if required and not normalized:
        raise TaxInvoiceArchiveError(f"{field}_missing")
    return normalized


def _normalize_line_items(value: Any) -> list[dict[str, Any]]:
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise TaxInvoiceArchiveError("line_items_invalid")
    output: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            raise TaxInvoiceArchiveError("line_item_invalid")
        output.append(
            {
                "name": _text(raw.get("name"), field="line_item_name"),
                "spec": _text(raw.get("spec"), field="line_item_spec"),
                "unit": _text(raw.get("unit"), field="line_item_unit"),
                "quantity": _text(raw.get("quantity"), field="line_item_quantity"),
                "unit_price": _text(raw.get("unit_price"), field="line_item_unit_price"),
                "amount": _text(raw.get("amount"), field="line_item_amount"),
                "tax_rate": _text(raw.get("tax_rate"), field="line_item_tax_rate"),
                "tax_amount": _text(
                    raw.get("tax_amount"),
                    field="line_item_tax_amount",
                ),
            }
        )
        metadata = raw.get("source_metadata", {})
        if not isinstance(metadata, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in metadata.items()):
            raise TaxInvoiceArchiveError("line_item_source_metadata_invalid")
        if metadata:
            output[-1]["source_metadata"] = dict(metadata)
    return output


def _normalize_pdf(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise TaxInvoiceArchiveError("pdf_missing")
    storage_key = normalize_managed_sales_storage_key(
        _text(raw.get("storage_key"), field="pdf_storage_key", required=True)
    )
    path = resolve_managed_sales_storage_key(storage_key)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    declared_digest = _text(raw.get("sha256"), field="pdf_sha256").casefold()
    if declared_digest and declared_digest != digest:
        raise TaxInvoiceArchiveError(f"pdf_sha256_mismatch:{storage_key}")
    filename = _text(raw.get("filename"), field="pdf_filename") or path.name
    media_type = (
        _text(raw.get("media_type"), field="pdf_media_type")
        or mimetypes.guess_type(filename)[0]
        or "application/pdf"
    )
    if media_type != "application/pdf" and path.suffix.casefold() != ".pdf":
        raise TaxInvoiceArchiveError(f"pdf_media_type_invalid:{storage_key}")
    return {
        "storage_key": storage_key,
        "filename": filename,
        "media_type": "application/pdf",
        "sha256": digest,
    }


def _normalize_source_attachments(value: Any) -> list[dict[str, Any]]:
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise TaxInvoiceArchiveError("source_attachments_invalid")
    output: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict) or not str(raw.get("mail_attachment_id") or "").isdigit():
            raise TaxInvoiceArchiveError("source_attachment_invalid")
        output.append(
            {
                "mail_attachment_id": int(raw["mail_attachment_id"]),
                "filename": _text(raw.get("filename"), field="source_attachment_filename"),
                "sha256": _text(raw.get("sha256"), field="source_attachment_sha256").casefold(),
            }
        )
    return output


def _normalize_detail_lines(value: Any) -> list[dict[str, Any]]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise TaxInvoiceArchiveError("detail_lines_invalid")
    return [dict(item) for item in value]


def _normalize_invoice(raw: Any, *, archive_ref: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise TaxInvoiceArchiveError("invoice_row_invalid")
    invoice_number = _text(
        raw.get("invoice_number"),
        field="invoice_number",
        required=True,
    )
    normalized_number = normalize_tax_invoice_number(invoice_number)
    direction = _text(raw.get("direction"), field="direction", required=True)
    if direction not in _DIRECTIONS:
        raise TaxInvoiceArchiveError(f"direction_invalid:{invoice_number}", risk_code="business_direction_conflict")
    positive_flag = (
        _text(raw.get("positive_flag"), field="positive_flag") or "unknown"
    )
    if positive_flag not in _POSITIVE_FLAGS:
        raise TaxInvoiceArchiveError(f"positive_flag_invalid:{invoice_number}")

    seller_name = _text(
        raw.get("seller_legal_name"),
        field="seller_legal_name",
        required=True,
    )
    seller_tax_id = _text(raw.get("seller_tax_id"), field="seller_tax_id")
    buyer_name = _text(
        raw.get("buyer_legal_name"),
        field="buyer_legal_name",
        required=True,
    )
    buyer_tax_id = _text(raw.get("buyer_tax_id"), field="buyer_tax_id")
    own_company_name = _text(
        raw.get("own_company_legal_name"),
        field="own_company_legal_name",
        required=True,
    )
    own_company_tax_id = _text(
        raw.get("own_company_tax_id"),
        field="own_company_tax_id",
        required=True,
    )
    expected_name = seller_name if direction == "issued" else buyer_name
    expected_tax_id = seller_tax_id if direction == "issued" else buyer_tax_id
    if own_company_name != expected_name or own_company_tax_id != expected_tax_id:
        raise TaxInvoiceArchiveError(f"own_company_direction_conflict:{invoice_number}")

    amount_without_tax = _money(
        raw.get("amount_without_tax"),
        field="amount_without_tax",
    )
    tax_amount = _money(raw.get("tax_amount"), field="tax_amount")
    total_amount = _money(raw.get("total_amount"), field="total_amount")
    if abs(amount_without_tax + tax_amount - total_amount) > Decimal("0.02"):
        raise TaxInvoiceArchiveError(f"invoice_total_conflict:{invoice_number}")
    source_kind = (
        _text(raw.get("source_kind"), field="source_kind")
        or "tax_office_export"
    )
    if source_kind not in _SOURCE_KINDS:
        raise TaxInvoiceArchiveError(f"source_kind_invalid:{invoice_number}")

    opening_settled = raw.get("opening_settled", False)
    if not isinstance(opening_settled, bool) or (opening_settled and direction != "issued"):
        raise TaxInvoiceArchiveError("opening_settled_invalid")
    coverage = raw.get("shipment_coverage", [])
    if not isinstance(coverage, list):
        raise TaxInvoiceArchiveError("shipment_coverage_invalid")
    coverage = [InvoiceShipmentCoverage.from_dict(item).to_dict() for item in coverage]
    if len({item["coverage_id"] for item in coverage}) != len(coverage):
        raise TaxInvoiceArchiveError("shipment_coverage_duplicate")
    if opening_settled and raw.get("detail_lines"):
        raise TaxInvoiceArchiveError("opening_settled_header_only")
    return {
        "invoice_number": invoice_number,
        "normalized_invoice_number": normalized_number,
        "direction": direction,
        "own_company_legal_name": own_company_name,
        "own_company_tax_id": own_company_tax_id,
        "seller_legal_name": seller_name,
        "seller_tax_id": seller_tax_id,
        "buyer_legal_name": buyer_name,
        "buyer_tax_id": buyer_tax_id,
        "invoice_date": _date(raw.get("invoice_date")),
        "amount_without_tax": amount_without_tax,
        "tax_amount": tax_amount,
        "total_amount": total_amount,
        "currency": "CNY",
        "invoice_type": _text(raw.get("invoice_type"), field="invoice_type"),
        "invoice_status": _text(
            raw.get("invoice_status"),
            field="invoice_status",
        ),
        "positive_flag": positive_flag,
        "risk_level": _text(raw.get("risk_level"), field="risk_level"),
        "source_kind": source_kind,
        "source_ref": (
            _text(raw.get("source_ref"), field="source_ref")
            or (
                f"{archive_ref}:{own_company_tax_id}:"
                f"{direction}:{normalized_number}"
            )
        ),
        "line_items": _normalize_line_items(raw.get("line_items")),
        "opening_settled": opening_settled,
        "shipment_coverage_json": json.dumps(coverage, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        "notes": _text(raw.get("notes"), field="notes"),
        "pdf": (
            None
            if raw.get("pdf") is None
            and (
                source_kind == "mail"
                or (source_kind == "chanjet_openapi" and raw.get("original_status") == "missing")
            )
            else _normalize_pdf(raw.get("pdf"))
        ),
        # 邮件来源：发票在哪封邮件的哪个附件里（来源轨迹，不是受管原件）。
        "source_attachments": _normalize_source_attachments(raw.get("source_attachments")),
        # 来源带来的开票明细（客户订单号、运单号、收货日、数量、含税金额），分到销售单用。
        "detail_lines": _normalize_detail_lines(raw.get("detail_lines")),
    }


def normalize_tax_invoice_archive(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TaxInvoiceArchiveError("archive_payload_invalid")
    if str(payload.get("schema_version") or "") != ARCHIVE_SCHEMA_VERSION:
        raise TaxInvoiceArchiveError(
            f"schema_version_must_be:{ARCHIVE_SCHEMA_VERSION}"
        )
    archive_ref = _text(
        payload.get("archive_ref"),
        field="archive_ref",
        required=True,
    )
    if not _ARCHIVE_REF_RE.fullmatch(archive_ref):
        raise TaxInvoiceArchiveError("archive_ref_invalid")
    actor = _text(payload.get("actor"), field="actor", required=True)
    raw_invoices = payload.get("invoices")
    if not isinstance(raw_invoices, list):
        raise TaxInvoiceArchiveError("invoices_invalid")
    invoices = [
        _normalize_invoice(item, archive_ref=archive_ref) for item in raw_invoices
    ]
    identities = [
        (
            str(item["own_company_tax_id"]),
            str(item["direction"]),
            str(item["normalized_invoice_number"]),
        )
        for item in invoices
    ]
    if len(identities) != len(set(identities)):
        raise TaxInvoiceArchiveError("duplicate_invoice_identity_in_archive")
    return {
        "schema_version": ARCHIVE_SCHEMA_VERSION,
        "archive_ref": archive_ref,
        "actor": actor,
        "invoices": invoices,
    }


def _row_values(record: Any) -> dict[str, Any]:
    return {
        name: getattr(record, name)
        for name in (
            "invoice_date",
            "seller_legal_name",
            "buyer_legal_name",
            "amount_without_tax",
            "tax_amount",
            "total_amount",
        )
    }


def _invoice_identity(
    item: Any,
) -> tuple[str, str, str]:
    if isinstance(item, dict):
        return (
            str(item["own_company_tax_id"]),
            str(item["direction"]),
            str(item["normalized_invoice_number"]),
        )
    return (
        str(item.own_company_tax_id),
        str(item.direction),
        str(item.normalized_invoice_number),
    )


async def _existing_invoices(
    db: AsyncSession, items: list[dict[str, Any]]
) -> dict[tuple[str, str, str], Any]:
    _ = (db, items)
    return {}


async def build_tax_invoice_archive_plan(
    db: AsyncSession,
    *,
    payload: Any,
) -> dict[str, Any]:
    normalized = normalize_tax_invoice_archive(payload)
    _ = db
    return {
        "schema_version": ARCHIVE_SCHEMA_VERSION,
        "archive_ref": normalized["archive_ref"],
        "actor": normalized["actor"],
        "invoice_count": len(normalized["invoices"]),
        "created": len(normalized["invoices"]),
        "deduplicated": 0,
        "conflicts": [],
        "normalized": normalized,
    }


async def _archive_invoice_through_kernel(
    db: AsyncSession,
    *,
    normalized: dict[str, Any],
    item: dict[str, Any],
) -> tuple[Any, bool]:
    _ = (db, normalized, item)
    raise TaxInvoiceArchiveError("legacy_tax_invoice_store_retired")


# 来源记录：同一张票每个来源（第一次记账的邮件、后到核对的好会计/税局/邮件）各留一份
# “这个来源怎么说”，对不上的就是待所有者定的那一份。只读来源轨迹，不是发票原件。
SOURCE_CLAIM_SCHEMA = "tax_invoice_source_claim.v1"
SOURCE_CLAIM_KEY_PREFIX = "tax-invoice:claim:v1:"
SOURCE_LABELS_ZH = {
    "chanjet_openapi": "好会计同步的",
    "tax_office_export": "税局导出的",
    "mail": "开票邮件里的",
}
# 选哪边为准时排第一的建议：税局数据（好会计、税局导出）先于我们自己的邮件。
_OFFICIAL_SOURCE_KINDS = frozenset({"chanjet_openapi", "tax_office_export"})
_REGISTRATION_FILL_FIELDS = (
    "seller_tax_id",
    "buyer_tax_id",
    "invoice_type",
    "invoice_status",
    "risk_level",
)


def source_claim_key(item: dict[str, Any]) -> str:
    source_digest = hashlib.sha256(str(item["source_ref"]).encode("utf-8")).hexdigest()[:20]
    return (
        f"{SOURCE_CLAIM_KEY_PREFIX}{item['own_company_tax_id']}:{item['direction']}:"
        f"{item['normalized_invoice_number']}:{source_digest}"
    )


def _claim_invoice_payload(item: dict[str, Any]) -> dict[str, Any]:
    return json.loads(
        json.dumps(
            {key: value for key, value in item.items() if key not in {"pdf", "detail_lines"}},
            ensure_ascii=False,
            default=str,
        )
    )


async def _record_source_claim(
    db: AsyncSession,
    *,
    invoice: Any,
    item: dict[str, Any],
    archive_ref: str,
    outcome: str,
) -> bool:
    _ = (db, invoice, item, archive_ref, outcome)
    return False


def _fill_missing_registration(invoice: Any, item: dict[str, Any]) -> bool:
    """后到的来源只补先到的没有的登记信息（税号、票种、状态、明细），有的不改。"""

    filled = False
    for name in _REGISTRATION_FILL_FIELDS:
        if not str(getattr(invoice, name) or "").strip() and str(item.get(name) or "").strip():
            setattr(invoice, name, str(item[name]))
            filled = True
    if json.loads(invoice.line_items_json or "[]") == [] and item.get("line_items"):
        invoice.line_items_json = json.dumps(
            item["line_items"], ensure_ascii=False, separators=(",", ":")
        )
        filled = True
    return filled


async def apply_tax_invoice_archive(
    db: AsyncSession,
    *,
    payload: Any,
    commit: bool = True,
) -> dict[str, Any]:
    """旧 SQLite 税票归档写入已封存停用，请走 ERPNext 原生 VAT Invoice 入口。"""
    _ = (db, payload, commit)
    raise TaxInvoiceArchiveError("legacy_tax_invoice_store_retired")


async def _issued_tax_invoice_resolution_map(
    db: AsyncSession,
    invoices: Iterable[Any],
) -> dict[int, dict[str, Any]]:
    """Merge finance-owner effectiveness with existing sales closure reasons."""

    rows = list(invoices)
    resolutions = await build_issued_tax_invoice_resolution_map(db, rows)
    for row in rows:
        if row.opening_settled:
            resolutions[int(row.id)] = {"kind": "opening_settled", "reason": "opening_settled_header_only",
                                        "note": "期初已结清，仅记录票头覆盖范围，不分销售单或回款"}
            continue
        if not tax_invoice_is_effective(row, direction="issued"):
            resolutions[int(row.id)] = {
                "kind": "ineffective_invoice",
                "reason": "not_effective_positive",
                "note": "红冲、负票或失效发票已闭合，不参与销售匹配",
            }
    return resolutions


async def _exact_sales_invoice_rows(
    db: AsyncSession,
    identities: Iterable[tuple[str, str]],
) -> dict[tuple[str, str], dict[str, Any]]:
    normalized_identities = {
        (str(number), str(issuer_tax_id))
        for number, issuer_tax_id in identities
        if str(number) and str(issuer_tax_id)
    }
    if not normalized_identities:
        return {}
    # 开票单据和挂到哪些销售单，读单据内核里的开票和挂接决定（旧开票表、挂单表已冻结，切换后的不在里面）。
    from backend.modules.sales_settlement.public import read_sales_invoice_matches

    matches = await read_sales_invoice_matches(db, normalized_identities)
    return matches


def _procurement_resolution_classification(
    resolution: Any | None,
) -> str:
    if resolution is None:
        return "unclassified"
    if resolution.action in {
        "classified_ordinary",
        "created_procurement",
        "linked_existing",
    }:
        return "ordinary"
    if resolution.action == "non_procurement":
        return "expense"
    if resolution.action == "routed_platinum":
        return "platinum"
    if resolution.action == "routed_processing":
        return "processing"
    if resolution.action == "rejected_for_procurement":
        return (
            "red_invoice"
            if "route:red_invoice" in str(resolution.notes or "")
            or "tax_red_invoice" in str(resolution.notes or "")
            else "unclassified"
        )
    if resolution.action == "ignored":
        return "ignored"
    return "unclassified"


def _received_invoice_is_classification_editable(invoice: Any) -> bool:
    return tax_invoice_is_effective(invoice, direction="received")


async def _procurement_tax_invoice_rows(
    db: AsyncSession,
    invoices: Iterable[Any],
) -> dict[int, dict[str, Any]]:
    _ = db
    received = [row for row in invoices if row.direction == "received"]
    if not received:
        return {}
    from backend.modules.procurement_settlement.public import received_vat_allocations

    allocations_by_tax_id = await received_vat_allocations(received)
    fully_allocated = set()
    for invoice in received:
        allocations = allocations_by_tax_id.get(int(invoice.id), [])
        covered = sum((row["allocated_amount"] for row in allocations), Decimal(0))
        if allocations and abs(covered) == abs(Decimal(str(invoice.total_amount or 0))):
            fully_allocated.add(int(invoice.id))
    resolutions_by_invoice: dict[int, dict[str, Any]] = {}

    from backend.modules.procurement_settlement.public import parse_received_invoice_lines

    output: dict[int, dict[str, Any]] = {}
    for invoice in received:
        allocations = allocations_by_tax_id.get(int(invoice.id), [])
        whole_invoice_allocated = int(invoice.id) in fully_allocated
        resolutions = resolutions_by_invoice.get(int(invoice.id), {})
        status = str(invoice.invoice_status or "").upper()
        if (
            invoice.positive_flag == "negative"
            or Decimal(str(invoice.total_amount or 0)) < 0
            or "红字" in status
        ):
            classifications = ["red_invoice"]
        elif "红冲" in status or "CHARGE_OFF" in status:
            classifications = ["written_off"]
        else:
            classifications = []
            for line in parse_received_invoice_lines(invoice):
                line_key = str(line["line_key"])
                if whole_invoice_allocated:
                    classifications.append("ordinary")
                    continue
                classifications.append(
                    _procurement_resolution_classification(
                        resolutions.get(line_key)
                    )
                )
            if not classifications:
                classifications = ["ordinary" if allocations else "unclassified"]
        unique_classifications = list(dict.fromkeys(classifications))
        business_classification = (
            unique_classifications[0]
            if len(unique_classifications) == 1
            else "mixed"
        )
        matched_count = len({item["purchase_invoice"] for item in allocations})
        unresolved = "unclassified" in unique_classifications
        classified = any(
            item not in {"unclassified", "ordinary", "written_off"}
            for item in unique_classifications
        )
        match_status = (
            "partial"
            if allocations and (unresolved or classified)
            else "matched"
            if allocations
            else "partial"
            if unresolved and len(unique_classifications) > 1
            else "categorized"
            if not unresolved
            else "unmatched"
        )
        output[int(invoice.id)] = {
            "procurement_invoice_id": allocations[0]["vat_invoice"] if allocations else None,
            "allocations": allocations,
            "links": [],
            "matched_procurement_count": matched_count,
            "procurement_match_status": match_status,
            "procurement_match_status_label": (
                f"已匹配 {matched_count} 笔采购" if match_status == "matched"
                else "部分匹配" if match_status == "partial"
                else "已归类，未关联采购" if match_status == "categorized"
                else "采购待匹配"
            ),
            "business_classification": business_classification,
            "business_classifications": unique_classifications,
            "classification_editable": (
                _received_invoice_is_classification_editable(invoice)
                and not allocations
                and not any(
                    row.action in {"linked_existing", "created_procurement"}
                    for row in resolutions.values()
                )
            ),
        }
    return output


async def _evidence_assets(
    db: AsyncSession,
    invoice_ids: Iterable[int],
) -> dict[int, list[dict[str, Any]]]:
    _ = db
    return {int(value): [] for value in invoice_ids}


@dataclass(frozen=True)
class MigratedTaxInvoice:
    invoice: Any | None = None
    current: dict[str, Any] | None = None


async def read_migrated_tax_invoice(
    invoice_id: int, *, include_current: bool = False, current_hint: Any | None = None,
) -> MigratedTaxInvoice:
    """Read the exact migrated tax-office row and, for a decision, its live ERPNext revision."""
    try:
        erp = ErpClient.from_settings()
    except LedgerUnavailable:
        return MigratedTaxInvoice()
    key = f"tax_invoices:{invoice_id}"
    source_key = f"opening:{key}"
    try:
        targets = await erp.lookup_legacy_reference(table="tax_invoices", legacy_id=invoice_id)
        names = sorted({row["name"] for row in targets if row["doctype"] == "VAT Invoice"})
        current = None
        if include_current and names:
            references = [await current_amendment(erp, ("VAT Invoice",), name) for name in names]
            if None in references or len(set(references)) != 1:
                raise TaxInvoiceArchiveError("migrated_tax_invoice_current_not_unique")
            doctype, name = references[0]
            current = await erp.get(doctype, name, live=True)
            if current.get("name") != name or current.get("docstatus") != 1:
                raise TaxInvoiceArchiveError("migrated_tax_invoice_current_not_submitted")
        elif include_current and current_hint is not None:
            current = await _read_current_vat_by_identity(erp, current_hint)
        if not names:
            return MigratedTaxInvoice(current=current)
        files = await erp.list("File", fields=["file_url", "bizhub_source_key"], filters=[
            ["attached_to_doctype", "=", "VAT Invoice"], ["attached_to_name", "in", names],
            ["is_private", "=", 1], ["file_name", "in", [
                f"legacy-tax_invoices-{invoice_id}.json", f"legacy-tax_invoices-{invoice_id}-source-file.json",
            ]],
        ])
        if any(row.get("bizhub_source_key") not in (source_key, None, "") for row in files):
            raise TaxInvoiceArchiveError("migrated_tax_invoice_source_mismatch")
        originals = []
        for file_url in sorted({str(row.get("file_url") or "") for row in files}):
            content = await erp.read_private_file(file_url)
            if content is None:
                raise TaxInvoiceArchiveError("migrated_tax_invoice_file_missing")
            payload = json.loads(content)
            if not isinstance(payload, dict) or payload.get("key") != source_key:
                raise TaxInvoiceArchiveError("migrated_tax_invoice_source_mismatch")
            matches = [fact["original"] for fact in payload.get("sources", ())
                       if fact.get("key") == key and isinstance(fact.get("original"), dict)]
            if len(matches) != 1:
                raise TaxInvoiceArchiveError("migrated_tax_invoice_source_mismatch")
            originals.extend(matches)
        if not originals:
            return MigratedTaxInvoice(current=current)
        raw = originals[0]
        if str(raw.get("id")) != str(invoice_id) or any(row != raw for row in originals):
            raise TaxInvoiceArchiveError("migrated_tax_invoice_source_mismatch")
        defaults: dict[str, Any] = {
            "own_company_tax_id": "",
            "own_company_legal_name": "",
            "direction": "",
            "invoice_number": "",
            "normalized_invoice_number": "",
            "seller_legal_name": "",
            "seller_tax_id": None,
            "buyer_legal_name": "",
            "buyer_tax_id": None,
            "invoice_type": None,
            "invoice_status": None,
            "positive_flag": None,
            "risk_level": None,
            "currency": "CNY",
            "notes": None,
            "source_kind": None,
            "source_ref": None,
            "opening_settled": False,
            "shipment_coverage_json": "[]",
            "line_items_json": "[]",
            "created_at": None,
            "updated_at": None,
        }
        invoice = SimpleNamespace(**{
            **defaults,
            **raw,
            "id": invoice_id,
            "invoice_date": _date(raw["invoice_date"]),
            "opening_settled": bool(raw.get("opening_settled")),
            **{field: Decimal(str(raw[field])) for field in ("amount_without_tax", "tax_amount", "total_amount")},
            **{field: datetime.fromisoformat(raw[field]) for field in ("created_at", "updated_at") if raw.get(field)},
        })
        return MigratedTaxInvoice(invoice, current)
    finally:
        await erp.close()


async def _read_current_vat_by_identity(erp: ErpClient, invoice: Any) -> dict[str, Any] | None:
    """An invoice written directly to ERPNext may have no old tax-office source key."""
    from backend.config import settings

    number, entity = invoice_key(invoice)
    direction = DIRECTION.get(invoice.direction)
    company = str(settings.erpnext_company or "").strip()
    if not (number and entity and direction and company):
        return None
    identity = {"invoice_no": number, "payer_entity": entity, "direction": direction, "company": company, "docstatus": 1}
    rows = await erp.list("VAT Invoice", fields=["name"], live=True,
                          filters=[[field, "=", value] for field, value in identity.items()])
    if not rows:
        return None
    if len(rows) != 1:
        raise TaxInvoiceArchiveError("current_tax_invoice_identity_not_unique")
    name = rows[0]["name"]
    current = await erp.get("VAT Invoice", name, live=True)
    if current.get("name") != name or any(current.get(field) != value for field, value in identity.items()):
        raise TaxInvoiceArchiveError("current_tax_invoice_identity_changed")
    return current


async def _vat_originals(erp, vat):
    from backend.modules.platform.evidence.public import document_original_files

    name = vat["name"]
    files = list(await document_original_files(erp, "VAT Invoice", name))
    number = re.compile(r"(?<!\d)" + re.escape(str(vat["invoice_no"])) + r"(?!\d)")
    offset = 0
    while True:
        messages = await erp.read_method_get(
            "frappe.desk.form.load.get_communications", doctype="VAT Invoice",
            name=name, start=offset, limit=20,
        )
        for message in messages:
            if (message.get("reference_doctype"), message.get("reference_name")) != ("VAT Invoice", name):
                continue
            attachments = await document_original_files(erp, "Communication", message["name"])
            files.extend(file for file in attachments if number.search(file["file_name"]))
        if len(messages) < 20:
            break
        offset += len(messages)
    return [
        {"file_id": file["name"], "title": file["file_name"], "vat_invoice": name}
        for file in {file["file_url"]: file for file in files}.values()
        if file["file_name"].lower().endswith(".pdf")
    ]


async def _vat_card_source(erp, key):
    """Resolve either card key to the same submitted revision and its tax-office source."""
    key = str(key)
    if key.isdecimal():
        migrated = await read_migrated_tax_invoice(int(key), include_current=True)
        if migrated.current:
            return migrated.current, migrated.invoice
    else:
        reference = await current_amendment(erp, ("VAT Invoice",), key)
        if reference:
            vat = await erp.get(*reference, live=True)
            files = await erp.list("File", fields=["file_name"], filters=[
                ["attached_to_doctype", "=", "VAT Invoice"], ["attached_to_name", "in", sorted({key, reference[1]})],
                ["is_private", "=", 1], ["file_name", "like", "legacy-tax_invoices-%.json"],
            ])
            ids = {int(match[1]) for file in files if (match := re.fullmatch(
                r"legacy-tax_invoices-(\d+)(?:-source-file)?\.json", file["file_name"]))}
            if len(ids) > 1:
                raise TaxInvoiceArchiveError("migrated_tax_invoice_source_not_unique")
            if ids:
                migrated = await read_migrated_tax_invoice(ids.pop(), include_current=True)
                if not migrated.current or migrated.current["name"] != vat["name"]:
                    raise TaxInvoiceArchiveError("migrated_tax_invoice_source_mismatch")
                return vat, migrated.invoice
            return vat, None
    raise TaxInvoiceArchiveError("tax_invoice_not_found")


def _vat_face_items(vat, original):
    archived = json.loads(original.line_items_json or "[]") if original else []
    if not vat.get("face_lines"):
        return archived
    result = []
    for row in vat["face_lines"]:
        marker = re.fullmatch(r"tax_invoices:(\d+):line:(\d+)", row.get("bizhub_line_key") or "")
        item = {}
        if marker and original and int(marker[1]) == original.id and 0 < int(marker[2]) <= len(archived):
            item = dict(archived[int(marker[2]) - 1])
        item["name"] = row.get("printed_item_name") or item.get("name") or row.get("item_code")
        item["amount"] = row.get("line_net_amount")
        item["tax_amount"] = row.get("line_tax_amount")
        # 票面克重只在这行挂上货品时才是认出来的数（没挂货品的行只存票面原文，克重栏是空的 0）
        if (item.get("quantity") is None or item.get("unit") in {"克", "g"}) and row.get("item_code") and row.get("weight_g") is not None:
            item.update(quantity=row["weight_g"], unit="g")
        result.append(item)
    return result


async def _native_procurement_match(erp, vat, original):
    from types import SimpleNamespace

    allocations = [line for line in vat["allocations"] if line["reference_doctype"] == "Purchase Invoice"]
    purchases = sorted({line["reference_name"] for line in allocations})
    links, resolutions = {}, {}
    if original:
        files = await erp.list("File", fields=["file_url"], filters=[
            ["attached_to_doctype", "in", ["VAT Invoice", "Purchase Invoice"]],
            ["attached_to_name", "in", [vat["name"], *purchases]],
            ["is_private", "=", 1], ["file_name", "like", "legacy-procurement_invoice_resolutions-%.json"],
        ])
        for url in sorted({file["file_url"] for file in files}):
            content = await erp.read_private_file(url)
            if content is None:
                raise TaxInvoiceArchiveError("采购归类来源不可读")
            envelope = json.loads(content)
            for source in envelope.get("sources") or []:
                row = source.get("original") or {}
                identity = f"procurement_invoice_resolutions:{row.get('id')}"
                if (source.get("key") != identity or envelope.get("key") != "opening:" + identity
                        or row.get("status") != "active" or row.get("tax_invoice_id") != original.id):
                    continue
                if identity in resolutions and resolutions[identity] != row:
                    raise TaxInvoiceArchiveError("采购归类来源不一致")
                resolutions[identity] = row
                if row.get("procurement_id") and row["action"] in {"linked_existing", "created_procurement"}:
                    ident = row["procurement_id"]
                    links[ident] = {"key": f"procurement:{ident}", "label": "关联采购"}
    classifications = list(dict.fromkeys(
        _procurement_resolution_classification(SimpleNamespace(**row)) for row in resolutions.values()
    ))
    classification = vat.get("bizhub_business_classification")
    classified = classification or any(c != "unclassified" for c in classifications)
    if purchases:
        status = "matched" if Decimal(str(vat["unallocated_amount"])) == 0 else "partial"
        label = f"已匹配 {len(purchases)} 笔采购" if status == "matched" else "部分匹配"
    else:
        status, label = ("categorized", "已归类，未关联采购") if classified else ("unmatched", "采购待匹配")
    return {"procurement_match_status": status, "procurement_match_status_label": label,
            "links": list(links.values()), "native_allocations": allocations,
            "business_classification": classification or ("mixed" if len(classifications) > 1 else next(iter(classifications), None)),
            "business_classifications": [classification] if classification else classifications,
            "line_resolutions": list(resolutions.values())}


async def _native_tax_invoice_detail(key):
    from types import SimpleNamespace
    from backend.config import settings
    from backend.modules.sales_settlement.public import read_sales_invoice_matches

    erp = ErpClient.from_settings()
    try:
        vat, original = await _vat_card_source(erp, key)
        if vat.get("docstatus") != 1 or vat["company"] != settings.erpnext_company:
            raise TaxInvoiceArchiveError("tax_invoice_not_found")
        direction = next((key for key, value in DIRECTION.items() if value == vat["direction"]), None)
        if direction is None:
            raise TaxInvoiceArchiveError("tax_invoice_direction_invalid")
        own = await erp.get("Payer Entity", vat["payer_entity"])
        party = vat.get("party_name") or vat.get("party")
        company = vat["payer_entity"]
        row = SimpleNamespace(
            id=original.id if original else None,
            invoice_number=vat["invoice_no"], direction=direction, own_company_legal_name=company,
            seller_legal_name=company if direction == "issued" else party,
            buyer_legal_name=party if direction == "issued" else company,
            positive_flag=original.positive_flag if original else ("negative" if vat.get("is_return") else "positive"),
            invoice_date=_date(vat["posting_date"]), invoice_type=vat.get("invoice_type"),
            invoice_status=vat.get("invoice_status"), risk_level=original.risk_level if original else None,
            amount_without_tax=vat.get("net_total"), total_amount=vat.get("grand_total"), tax_amount=vat.get("tax_amount"),
        )
        sales, procurement = {}, {}
        if direction == "issued":
            identity = (str(vat["invoice_no"]), str(own.get("tax_id") or ""))
            sales = (await read_sales_invoice_matches(None, [identity], vat_doc=vat)).get(identity, {})
        else:
            procurement = await _native_procurement_match(erp, vat, original)
        notes = await erp.list("Comment", fields=["content"], filters=[
            ["reference_doctype", "=", "VAT Invoice"], ["reference_name", "=", vat["name"]],
            ["comment_type", "=", "Comment"]], order_by="creation asc")
        return {
            "invoice": row, "native_name": vat["name"], "modified": vat["modified"],
            "native_classification": vat.get("bizhub_business_classification"), "is_return": vat.get("is_return"),
            "allocations": vat.get("allocations") or [], "line_items": _vat_face_items(vat, original),
            "face_lines": vat.get("face_lines") or [],
            "opening_settled": original.opening_settled if original else None,
            "shipment_coverage": json.loads(original.shipment_coverage_json or "[]") if original else [],
            "evidence": await _vat_originals(erp, vat), "sales": sales, "procurement": procurement,
            "comments": [note["content"] for note in notes if note.get("content")],
        }
    finally:
        await erp.close()


async def get_tax_invoice_detail(
    db: AsyncSession | None,
    *,
    invoice_id: int | str,
) -> dict[str, Any]:
    if db is None or not str(invoice_id).isdecimal():
        return await _native_tax_invoice_detail(invoice_id)
    row = (await read_migrated_tax_invoice(int(invoice_id))).invoice
    if row is None:
        raise TaxInvoiceArchiveError("tax_invoice_not_found")
    evidence = await _evidence_assets(db, [int(row.id)])
    sales = await _exact_sales_invoice_rows(
        db,
        [(row.normalized_invoice_number, row.own_company_tax_id)]
        if row.direction == "issued"
        else [],
    )
    procurement = await _procurement_tax_invoice_rows(db, [row])
    return {
        "invoice": row,
        "line_items": json.loads(row.line_items_json or "[]"),
        "opening_settled": row.opening_settled,
        "shipment_coverage": json.loads(row.shipment_coverage_json or "[]"),
        "evidence": evidence.get(int(row.id), []),
        "sales": sales.get(
            (row.normalized_invoice_number, row.own_company_tax_id)
        ),
        "procurement": procurement.get(int(row.id)),
    }
