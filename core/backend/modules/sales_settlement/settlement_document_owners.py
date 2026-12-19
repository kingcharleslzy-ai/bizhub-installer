"""销售侧不产生库存移动的单据 Owner（第四波 PR-3c）与销售发货的跨来源同单判定。

- T3 收款 ``sales_payment``、T4 开票 ``sales_invoice``：明细落在一张域表，走内核通用
  :class:`RecordDocumentOwner`；匹配口径搬自旧查重（收款：流水号全局唯一，没有流水号时同客户
  同方式同额 ±窗口；开票：发票号全局唯一，号同而客户/开票方/金额不同 → 转人工）。
- T9 无销售日报 ``no_sales``、T1 销售计划 ``sales_plan``（D12）：今天没有域表，正文只在单据版本
  快照里（``materialize`` 不写域表）；无销售按日期、销售计划按客户+品项+日期判同一单据。
- E2 装箱单证据 ``packing_slip_evidence``：一份证据文档一张单据（``document_key``）。
- T2 销售发货的跨来源同单判定（旧 ``_sales_business_duplicate_context`` 四字段查重：业务日期 +
  客户 + 规格 + 数量）：目录 ``match`` 规则与影子比对命令放在这里，发货单据 Owner 仍是
  客户模块自己的发货单据 Owner。

批次 2B 起 T1/T3/T4/T9/E2 切到 ``kernel``：旧写入口改为内核分派，旧自写查重与影子比对回调删除；
匹配口径（``*_match_rule``）继续供目录 ``match`` 与回填使用。
"""

from __future__ import annotations

from .policy import settlement_policy as _policy


from datetime import date
from typing import Any, Mapping

from sqlalchemy import false

from backend.kernel.runtime.public import ROW_REFS_KEY, DocumentRef, ExistingDocumentRule, MoveLine, NormalizedDocument, RecordDocumentOwner, RecordShape, SourceKey, Violation, linked_document_refs, record_canonical

MATCH_DEFAULTS = {"sales_payment_match_window_days": 1}
SALES_PAYMENT = "sales_payment"
SALES_INVOICE = "sales_invoice"
NO_SALES = "no_sales"
SALES_PLAN = "sales_plan"
PACKING_SLIP = "packing_slip_evidence"
SALES_BATCH = "sales_batch"
SALES_PAYMENT_ALLOCATION = "sales_payment_allocation"
SALES_INVOICE_ALLOCATION = "sales_invoice_allocation"
# Source of an allocation document: the allocation's own identity (one active
# allocation per payment/invoice and sales order).
ALLOCATION_SOURCE_KIND = "alloc"
_REVERSED = "reversed"
# 来源引用文本里表示"消息"的前缀（与回填 ``ref_source`` 同口径）。
_MESSAGE_REF_PREFIXES = ("wechat_message", "wechat", "message")


def _positive(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _message_ref_where(column: Any, source: SourceKey) -> Any:
    if source.kind != "msg":
        return false()
    return column.in_([f"{prefix}:{source.ref}" for prefix in _MESSAGE_REF_PREFIXES])


def _iso(value: Any) -> str | None:
    return record_canonical("date", value)


# ------------------------------------------------------------------ T3 收款



# ------------------------------------------------------------------ T4 开票



# ------------------------------------------------------------------ T9 无销售 / T1 销售计划（无域表）


class SnapshotOnlyOwner:
    """今天没有域表的单据：正文只在版本快照里，物化与作废都不写域表。"""

    doc_type = ""

    def _line(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    async def normalize(self, db, payload, ctx) -> NormalizedDocument:
        from backend.kernel.runtime.public import record_digest

        line = self._line(payload)
        return NormalizedDocument(
            doc_type=self.doc_type,
            business_date=date.fromisoformat(line["business_date"]) if line.get("business_date") else None,
            party_id=_positive(line.get("customer_party_id")),
            external_ids=frozenset(),
            header={},
            lines=(line,),
            digest=record_digest(self.doc_type, [line], sorted(line)),
        )

    async def validate(self, db, doc, prior) -> list[Violation]:
        if doc.business_date is None:
            return [Violation(invariant="validate", code="no_message_business_date", mode="review")]
        return []

    def moves(self, doc) -> list[MoveLine]:
        return []

    async def materialize(self, db, document_id, doc, prior_rows):
        return {"header_id": None, ROW_REFS_KEY: []}

    async def dematerialize(self, db, document_id, rows) -> None:
        return None

    async def downstream_refs(self, db, document_id) -> list[DocumentRef]:
        return await linked_document_refs(db, document_id)

class NoSalesOwner(SnapshotOnlyOwner):
    """T9 无销售日报：一天一张，同一天再报是补充证据。payload：``business_date``。"""

    doc_type = NO_SALES

    def _line(self, payload):
        return {"business_date": _iso(payload.get("business_date")), "count": "1"}

    async def normalize(self, db, payload, ctx):
        await _policy().owner_write_date(db, payload, ctx, "business_date")
        return await super().normalize(db, payload, ctx)


def no_sales_match_rule() -> ExistingDocumentRule:
    return ExistingDocumentRule(
        record_type=NO_SALES,
        relation_type=NO_SALES,
        document_types=(NO_SALES,),
        line_key=lambda row: str(row.get("business_date") or "") or None,
        line_measure_fields=("count",),
        formal_measure_field="count",
        identifier_fields=(),
    )


class SalesPlanOwner(SnapshotOnlyOwner):
    """T1 销售计划（D12）的老内核单：**已退役**（11-29，拿掉老库第 1 块）。

    计划改成直接记 ERPNext 原生销售订单（:mod:`.sales_plan_source`）。老库里的老计划单只留作历史可查，内核不再
    给它记版本、改单或作废：这里一律拒收。退出条件：第 2 块内核退役时连同目录登记一起删。"""

    doc_type = SALES_PLAN

    def _retired(self):
        from backend.kernel.runtime.public import DocumentKernelError

        raise DocumentKernelError("sales_plan_retired", "计划已改记 ERPNext 销售订单，老计划单不再改")

    def _line(self, payload):
        self._retired()

    async def normalize(self, db, payload, ctx):
        self._retired()

    async def materialize(self, db, document_id, doc, prior_rows):
        self._retired()

    async def dematerialize(self, db, document_id, rows):
        self._retired()


def _plan_line_key(row: Mapping[str, Any]) -> str | None:
    party = _positive(row.get("customer_party_id"))
    item = _positive(row.get("product_spec_id")) or _positive(row.get("product_id"))
    return f"{party}|{item}" if party and item else None


def sales_plan_match_rule() -> ExistingDocumentRule:
    return ExistingDocumentRule(
        record_type=SALES_PLAN,
        relation_type=SALES_PLAN,
        document_types=(SALES_PLAN,),
        line_key=_plan_line_key,
        line_measure_fields=("planned_quantity",),
        formal_measure_field="planned_quantity",
        identifier_fields=("order_no",),
    )


# ------------------------------------------------------------------ E2 装箱单证据


PACKING_SLIP_SHAPE = RecordShape(
    doc_type=PACKING_SLIP,
    model=None,
    table_name="business_evidence_documents",
    fields={"document_key": "text", "document_kind": "text", "title": "text", "content_sha256": "text"},
    line_key=("document_key",),
    identifier_fields=("document_key",),
    void={"status": "superseded"},
)


class PackingSlipEvidenceOwner(RecordDocumentOwner):
    """E2 装箱单证据：一份证据文档（``document_key``）一张单据，cutover 后以 supplement 挂到 T2。"""

    shape = PACKING_SLIP_SHAPE

    async def lines(self, db, payload, ctx):
        return [
            {
                "document_key": payload.get("document_key"),
                "document_kind": "packing_slip",
                "title": payload.get("title"),
                "content_sha256": payload.get("content_sha256"),
            }
        ]

    def source_values(self, doc):
        return {"source_kind": "document_kernel", "status": "active"}


# ------------------------------------------------------------------ T2 跨来源同单判定（四字段查重）


def _sales_line_key(row: Mapping[str, Any]) -> str | None:
    """客户 + 规格（与旧口径同序：规格 id → 规格族 → 规范文本）+ 非销售的业务用途。

    同一来源里同规格的"销售 500 片 + 补货 2 片"是两笔不同业务：补货/赠样/测试行按业务用途
    分开身份；销售与未写用途的行仍是同一口径，不改变既有单据的比对。
    """

    party = _positive(row.get("customer_party_id"))
    if party is None:
        return None
    if spec_id := _positive(row.get("product_spec_id")):
        key = f"{party}|id:{spec_id}"
    elif family := str(row.get("product_spec_family_key") or "").strip():
        key = f"{party}|family:{family}"
    elif spec := _policy().canonicalize_spec_text(row.get("spec")):
        key = f"{party}|text:{spec}"
    else:
        return None
    purpose = str(row.get("commercial_purpose") or "").strip()
    return key if purpose in {"", "sale", "unknown"} else f"{key}|{purpose}"


# 补充证据只挂原单、价格以原单为准：来源明写了与原单不同的成交条件才走更正。
SALES_BATCH_FACT_FIELDS = (
    "unit_price", "receivable", "pricing_input_unit_price", "pricing_unit_price_basis",
    "pricing_invoice_mode", "pricing_invoice_status", "pricing_tax_rate",
)


def sales_batch_match_rule() -> ExistingDocumentRule:
    """旧 ``_sales_business_duplicate_context``：同业务日期 + 同客户 + 同规格 + 同数量是同一笔销售；
    整单都对上是补充证据，只部分对上或本单内重复转人工。外部单号默认不登记，
    由企业在自己的目录里登记哪些能当唯一匹配键（``identifier_fields`` + ``formal_identifiers``）。"""

    return ExistingDocumentRule(
        record_type=SALES_BATCH,
        relation_type="sales_order",
        document_types=(SALES_BATCH,),
        line_key=_sales_line_key,
        line_collection="entries",
        line_measure_fields=("quantity_num", "quantity"),
        formal_measure_field="quantity_num",
        window_days=0,
        near_days=-1,  # 不启用"邻日总量"补充：四字段逐行都相同才是同一笔
        identifier_fields=(),
        partial_overlap_review=True,
        fact_fields=SALES_BATCH_FACT_FIELDS,
    )


# ------------------------------------------------------------------ 结算分摊


_ALLOCATION_PROVENANCE = ("source_kind", "source_ref", "notes", "confirmed_by")
_LEDGER_TARGETS = ("sales_line_ref", "payment_ref", "invoice_ref")


__all__ = [
    "ALLOCATION_SOURCE_KIND",
    "SALES_INVOICE_ALLOCATION",
    "SALES_PAYMENT_ALLOCATION",
    "allocation_identity",
    "NoSalesOwner",
    "PackingSlipEvidenceOwner",
    "SalesPlanOwner",
    "no_sales_match_rule",
    "sales_batch_match_rule",
    "sales_plan_match_rule",
]
