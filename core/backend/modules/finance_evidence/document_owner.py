"""T5 税票归档 ``tax_invoice_archive`` 的单据 Owner（批次 2B 起 ``cutover=kernel``）。

一张税票一张单据，来源是税票导入的来源引用（``taxinv:<source_ref>``）。同一张票的身份是
方向 + 本公司税号 + 发票号（外部单号用这三项拼成）。开出、收到都走这一个 Owner，票从哪里采集来
（好会计、税局导出、开票邮件）只是来源。内核口径：身份命中且关键事实（开票日、购销双方、未税金额、
税额、价税合计）都相同 → 同一张（补充，零写入只挂来源）；身份相同而关键事实不同 → 转人工。
"""

from __future__ import annotations

import json
import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Mapping


from backend.kernel.runtime.public import (
    ExistingDocumentRule,
    RecordDocumentOwner,
    RecordShape,
    SourceKey,
    Violation,
)
from backend.modules.sales.public import InvoiceShipmentCoverage

MODULE_ID = "finance_evidence"
TAX_INVOICE_ARCHIVE = "tax_invoice_archive"
FIELDS = (
    "own_company_tax_id", "direction", "normalized_invoice_number", "invoice_number", "invoice_date",
    "seller_legal_name", "buyer_legal_name", "amount_without_tax", "tax_amount", "total_amount", "positive_flag",
    "opening_settled", "shipment_coverage_json", "line_items_json",
)
# 行上其余登记列（物化新行时随来源列一起写，与旧归档写的行同形状）。
_REGISTRATION_FIELDS = (
    "own_company_legal_name", "seller_tax_id", "buyer_tax_id", "invoice_type", "invoice_status",
    "risk_level", "notes", "source_kind", "source_ref",
)


def _source(ref: Any) -> SourceKey | None:
    text = str(ref or "").strip()
    return SourceKey("taxinv", text) if text else None


def tax_invoice_source(ref: Any) -> SourceKey | None:
    """归档来源键：来源引用文本（``taxinv``）。"""

    return _source(ref)


def tax_invoice_identity(values: Mapping[str, Any]) -> str | None:
    """同一张票的身份：本公司税号 + 方向 + 发票号（同号异向是两张票）。"""

    parts = [str(values.get(name) or "").strip() for name in ("direction", "own_company_tax_id", "normalized_invoice_number")]
    return "-".join(parts) if all(parts) else None


TAX_INVOICE_SHAPE = RecordShape(
    doc_type=TAX_INVOICE_ARCHIVE,
    model=None,
    table_name="tax_invoices",
    fields={
        name: ("raw" if name in {"opening_settled", "shipment_coverage_json", "line_items_json"} else "date" if name == "invoice_date" else "number" if name.endswith("amount") else "text")
        for name in FIELDS
    },
    line_key=("own_company_tax_id", "direction", "normalized_invoice_number"),
    identifier_fields=("normalized_invoice_number",),
    date_field="invoice_date",
)


class TaxInvoiceArchiveOwner(RecordDocumentOwner):
    """payload = 旧 ``apply_tax_invoice_archive`` 规范化后的一张票（``_normalize_invoice`` 的输出）。"""

    shape = TAX_INVOICE_SHAPE

    async def lines(self, db, payload, ctx):
        _ = (db, ctx)
        line = {**{name: payload.get(name) for name in FIELDS},
                "opening_settled": payload.get("opening_settled", False),
                "shipment_coverage_json": payload.get("shipment_coverage_json", "[]"),
                "line_items_json": json.dumps(payload.get("line_items", []), ensure_ascii=False, separators=(",", ":"))}
        return [line]

    async def validate(self, db, doc, prior):
        violations = await super().validate(db, doc, prior)
        for line in doc.lines:
            try:
                if not isinstance(line.get("opening_settled"), bool) or (line["opening_settled"] and line.get("direction") != "issued"):
                    raise ValueError("opening_settled must be a boolean on issued invoices")
                coverage = json.loads(line["shipment_coverage_json"])
                if not isinstance(coverage, list):
                    raise ValueError("coverage must be an array")
                normalized = [InvoiceShipmentCoverage.from_dict(item) for item in coverage]
                if len({item.coverage_id for item in normalized}) != len(normalized):
                    raise ValueError("duplicate coverage ids")
                from .tax_invoice_service import _normalize_line_items
                _normalize_line_items(json.loads(line["line_items_json"]))
            except (ValueError, TypeError, KeyError) as exc:
                violations.append(Violation(invariant="validate", code="tax_invoice_accounting_header_invalid", detail=str(exc), mode="block"))
        return violations

    def header(self, payload, ctx):
        # 登记列（不参与 digest）：购销双方名号、票种、状态、来源与行项目快照。
        header = {}
        for key in _REGISTRATION_FIELDS:
            if payload.get(key) not in (None, ""):
                header[key] = str(payload[key])
        if payload.get("line_items") is not None:
            header["line_items"] = list(payload["line_items"])
        return header

    def source_values(self, doc):
        values = {key: doc.header[key] for key in _REGISTRATION_FIELDS if doc.header.get(key) is not None}
        values.setdefault("currency", "CNY")
        if doc.header.get("line_items") is not None:
            values["line_items_json"] = json.dumps(doc.header["line_items"], ensure_ascii=False, separators=(",", ":"))
        return values

    def identifiers(self, line):
        identity = tax_invoice_identity(line)
        return [identity] if identity else []



def _party_name(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")))


def _cents(value: Any) -> str:
    # 金额按分比（库里浮点存储会带 1324094.1699999999 这种尾数）。
    try:
        return format(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
    except (InvalidOperation, TypeError, ValueError):
        return str(value or "")


def tax_invoice_key_facts(values: Mapping[str, Any]) -> dict[str, str]:
    """同一张票几个来源要对上的关键事实；其余（票种、状态、明细写法）只补不比。"""

    return {
        "invoice_date": str(values.get("invoice_date") or "")[:10],
        "seller_legal_name": _party_name(values.get("seller_legal_name")),
        "buyer_legal_name": _party_name(values.get("buyer_legal_name")),
        **{name: _cents(values.get(name)) for name in ("amount_without_tax", "tax_amount", "total_amount")},
    }


def _fact_key(row: Mapping[str, Any]) -> str | None:
    """身份相同时比对的事实（关键事实全部一致才是同一张）。"""

    identity = tax_invoice_identity(row)
    return f"{identity}|{json.dumps(tax_invoice_key_facts(row), sort_keys=True)}" if identity else None


def tax_invoice_match_rule() -> ExistingDocumentRule:
    return ExistingDocumentRule(
        record_type=TAX_INVOICE_ARCHIVE,
        relation_type=TAX_INVOICE_ARCHIVE,
        document_types=(TAX_INVOICE_ARCHIVE,),
        line_key=_fact_key,
        formal_measure_field="",
        identifier_fields=("normalized_invoice_number",),
        line_matching=False,
    )


__all__ = [
    "TAX_INVOICE_SHAPE",
    "TaxInvoiceArchiveOwner",
    "tax_invoice_key_facts",
    "tax_invoice_match_rule",
    "tax_invoice_source",
]
