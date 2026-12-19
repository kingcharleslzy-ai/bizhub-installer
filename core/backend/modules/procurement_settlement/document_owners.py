"""通用采购单据 Owner（``cutover=kernel``）：``procurement_batch``。

一条来源消息一张单据（批次表头 + 逐行采购明细，行键 = 行序号）；跨来源同一笔的口径 =
供应方 + 日期 + 品名 + 金额。特殊物料采购的库存默认口径、校验与台账移动通过
``procurement_settlement_policy()`` 由企业按需注入；通用层不含任何企业专属规则。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping

from backend.kernel.runtime.public import (
    DocumentKernelError,
    ExistingDocumentRule,
    RecordDocumentOwner,
    RecordShape,
    Violation,
    finite_decimal,
    legacy_row_ref,
    record_digest,
    row_refs,
)
from backend.modules.master_data.public import intents as standard_intents

from .ledger_documents import ledger_identities, native_uom, purchase_material, purchase_source_snapshot
from .policy import procurement_settlement_policy
from .subcontract_fees import subcontract_fee_policy, subcontract_fee_relation

MODULE_ID = "procurement_settlement"
PROCUREMENT_BATCH = "procurement_batch"


def _positive(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


# 这些字段供 ERPNext 认单，旧采购明细表及冻结版本的内容摘要没有这些列。
BATCH_RELATION_FIELDS = {"spec": "text", "subcontracting_order": "text", "purchase_receipt_item": "text"}

BATCH_SHAPE = RecordShape(
    doc_type=PROCUREMENT_BATCH,
    table_name="procurements",
    fields={
        "seq_no": "int",
        "business_date": "date",
        "supplier": "text",
        "supplier_party_id": "int",
        "workshop": "text",
        "item_name": "text",
        "material_item_id": "int",
        "unit": "text",
        "quantity_unit_id": "int",
        "master_data_status": "text",
        "unit_price": "number",
        "quantity": "number",
        "total_amount": "number",
        "is_taxed": "bool",
        "invoice_expectation": "text",
        "invoice_expectation_note": "text",
        "purchase_date": "date",
        "goods_received_date": "date",
        "material_source": "text",
        "inventory_effect": "text",
        "notes": "text",
        **BATCH_RELATION_FIELDS,
    },
    line_key=("seq_no",),
    date_field="business_date",
    party_field="supplier_party_id",
)
BATCH_LEGACY_FIELDS = tuple(name for name in BATCH_SHAPE.fields if name not in BATCH_RELATION_FIELDS)


class ProcurementBatchOwner(RecordDocumentOwner):
    """通用采购单 Owner：逐行取值与写入口共用同一份口径。"""

    shape = BATCH_SHAPE

    def snapshot_purchase_rows(self, body, originals=None):
        """采购原行按当前版本里已有的行引用认，不能凭顺序猜。"""

        expected = {row_id for table, row_id in row_refs(body) if table == self.shape.table}
        if not expected:
            return {}
        ledger = ledger_identities(body.get("rows"))
        by_identity = {legacy_row_ref(self.shape.table, row_id): row_id for row_id in expected}
        original_lines = {}
        for row_id, original in (originals or {}).items():
            line = self.shape.canonical_line(original)
            original_lines.setdefault(self.shape.key_of(line), []).append((row_id, line))
        found = {}
        for raw in (body.get("document") or {}).get("lines") or ():
            line = self.shape.canonical_line(raw)
            key = self.shape.key_of(line)
            ref = raw.get("source_row") or (raw.get("table"), raw.get("id"))
            row_id = ref[1] if ref[0] == self.shape.table else by_identity.get(ledger.get(key))
            if row_id is None:
                matches = [
                    ident for ident, original in original_lines.get(key, ())
                    if all(original[field] == line[field]
                           for field in ("material_item_id", "quantity", "total_amount"))
                ]
                if len(matches) == 1:
                    row_id, = matches
            if row_id in expected:
                if key in found:
                    raise DocumentKernelError("原采购行键重复", key)
                found[key] = (row_id, line)
        missing = expected - {row_id for row_id, _ in found.values()}
        if missing or len(found) != len(expected):
            raise DocumentKernelError("原采购版本的行引用不完整或重复，请先核对原单", ",".join(map(str, sorted(missing))))
        return found

    async def legacy_digest(self, db, body, doc):
        snapshot = [
            self.shape.canonical_line(line) for line in (body.get("document") or {}).get("lines") or ()
            if isinstance(line, Mapping) and line.get("table") == self.shape.table
        ]
        return record_digest(self.shape.doc_type, snapshot, BATCH_LEGACY_FIELDS)

    async def lines(self, db, payload, ctx):
        policy = procurement_settlement_policy()
        entries, error = await policy.normalize_purchase_batch_entries(db, dict(payload))
        if error is not None:
            raise ValueError(str(error.get("error")))
        business_date = payload.get("business_date")
        # 从物化行重建的入参（repost）：序号、购买日期照存的值，不再按消息入账口径补默认值。
        materialized = bool(payload.get("materialized"))
        lines = []
        for index, entry, material_source, inventory_effect, _weight in entries:
            if materialized:
                seq_no = entry.get("seq_no")
                purchase_date = policy.resolve_write_time(entry["purchase_date"])[0] if entry.get("purchase_date") else None
            else:
                seq_no = entry.get("seq_no") if entry.get("seq_no") not in ("", None) else index
                purchase_date = policy.resolve_write_time(entry.get("purchase_date"), existing=business_date)[0]
            lines.append(
                {
                    "seq_no": seq_no,
                    "business_date": business_date,
                    "supplier": str(entry.get("supplier") or "").strip() or None,
                    "supplier_party_id": entry.get("supplier_party_id"),
                    "workshop": str(entry.get("workshop") or "").strip() or None,
                    "item_name": str(entry.get("item_name") or "").strip(),
                    "material_item_id": entry.get("material_item_id"),
                    "unit": str(entry.get("unit") or "").strip() or None,
                    "quantity_unit_id": entry.get("quantity_unit_id"),
                    "master_data_status": str(entry.get("master_data_status") or "unresolved"),
                    "unit_price": finite_decimal(entry.get("unit_price")),
                    "quantity": finite_decimal(entry.get("quantity")),
                    "total_amount": finite_decimal(entry.get("total_amount")),
                    "is_taxed": bool(entry.get("is_taxed")),
                    "invoice_expectation": str(entry.get("invoice_expectation") or "unknown"),
                    "invoice_expectation_note": str(entry.get("invoice_expectation_note") or ""),
                    "purchase_date": purchase_date,
                    "goods_received_date": policy.resolve_write_time(entry.get("goods_received_date"), semantic="history")[0],
                    "material_source": material_source,
                    "inventory_effect": inventory_effect,
                    "spec": str(entry.get("spec") or "").strip() or None,
                    "subcontracting_order": str(entry.get("subcontracting_order") or "").strip() or None,
                    "purchase_receipt_item": str(entry.get("purchase_receipt_item") or "").strip() or None,
                    "notes": str(entry.get("notes") or "").strip() or None,
                }
            )
        return lines

    async def normalize(self, db, payload, ctx, *, purchase_snapshot=None):
        policy = procurement_settlement_policy()
        await policy.owner_write_date(db, payload, ctx, "business_date")
        doc = await super().normalize(db, payload, ctx)
        if purchase_snapshot is None:
            purchase_snapshot = await purchase_source_snapshot(db, ctx)
        snapshot = self.snapshot_purchase_rows(*purchase_snapshot)
        prior_refs = {(self.shape.table, row_id): row for row_id, row in snapshot.values()}

        named = []
        for line in doc.lines:
            if line.get("source_row"):
                old = prior_refs.get(tuple(line["source_row"]))
            else:
                _row_id, old = snapshot.get(line["line_key"], (None, None))
            # 只比较本单正式原行；改名、改物料身份和新增行仍严格解析。
            if old is not None and line["item_name"] == old["item_name"] and line.get("material_item_id") == old["material_item_id"]:
                named.append(line)
                continue
            if subcontract_fee_policy([line["item_name"]]) is not None:
                named.append(line)
                continue
            planned_name = standard_intents.previewed_creation_name(
                "material", line["item_name"], source_id=int(ctx.source.ref),
            ) if ctx.source.kind == "msg" and line.get("material_item_id") is None else None
            if planned_name is not None:
                named.append({**line, "item_name": planned_name})
                continue
            material = await policy.resolve_material_name(
                db, "material", line["item_name"], entity_id=line.get("material_item_id"),
                source_scope=str(payload.get("source_scope") or ""),
            )
            named.append({
                **line,
                "item_name": material.label,
                "material_item_id": line.get("material_item_id") if line.get("material_item_id") is not None else material.entity_id,
            })

        defaulted, extra_header = await policy.apply_purchase_stock_defaults(db, named)
        doc = replace(doc, lines=tuple(defaulted), digest=record_digest(self.shape.doc_type, defaulted, BATCH_LEGACY_FIELDS))
        if extra_header:
            doc = replace(doc, header={**doc.header, **extra_header})
        # 加工费行指回同一来源的委外单：消息、复核与页面更正同一处连。
        relation = await subcontract_fee_relation(db, doc.lines, getattr(ctx, "source", None))
        if relation is not None and relation not in doc.relations:
            doc = replace(doc, relations=(*doc.relations, relation))
        return doc

    def header(self, payload, ctx):
        header = {"message_id": int(ctx.source.ref) if ctx.source.kind == "msg" else None}
        # 批次表头与明细行的登记列（与旧写路径写的行同形状，不参与 digest）。
        registration = payload.get("batch_registration") or {}
        for key in (
            "source_message_id", "source_group_name", "sender", "batch_kind",
            "reported_date_text", "summary", "notes", "source_kind",
        ):
            if registration.get(key) not in (None, ""):
                header[key] = str(registration[key])
        return header

    async def validate(self, db, doc, prior):
        violations = await super().validate(db, doc, prior)
        policy = procurement_settlement_policy()
        _entries, error = await policy.normalize_purchase_batch_entries(db, {"entries": list(doc.lines)})
        if error:
            violations.append(Violation(invariant="validate", code=str(error["error"]),
                                        detail=f"entry:{error['entry_index']}"))
        if any(line.get("invoice_expectation") not in {"unknown", "expected", "not_available"} for line in doc.lines):
            violations.append(Violation(invariant="validate", code="invoice_expectation_invalid", mode="review"))
        for index, line in enumerate(doc.lines):
            # 单位查不到主数据对照表：不在账本里另建单位，这一笔转人审，备注写原字。
            if await native_uom(db, line.get("quantity_unit_id"), line.get("unit")) is None:
                violations.append(Violation(invariant="validate", code="procurement_unit_not_in_master_data",
                                            detail=f"entry:{index} 原字：{line.get('unit')}", mode="review"))
            # 货品认不出物料主数据：不按名称造货品，这一笔转人审补主数据，备注写原字。
            if await purchase_material(db, line.get("material_item_id"), line.get("item_name")) is None:
                violations.append(Violation(invariant="validate", code="procurement_material_not_in_master_data",
                                            detail=f"entry:{index} 原字：{line.get('item_name')}", mode="review"))
        violations.extend(policy.validate_purchase_stock_doc(doc))
        return violations

    def moves(self, doc):
        return procurement_settlement_policy().purchase_batch_moves(doc)


def _purchase_line_key(row: Mapping[str, Any]) -> str | None:
    supplier = _positive(row.get("supplier_party_id")) or str(row.get("supplier") or "").strip()
    item = str(row.get("item_name") or "").strip()
    return f"{supplier}|{item}" if supplier and item else None


def procurement_batch_match_rule() -> ExistingDocumentRule:
    """供应方 + 日期 + 品名 + 金额逐行都相同是同一笔采购（补充证据）；只部分相同不自动合并。"""

    return ExistingDocumentRule(
        record_type=PROCUREMENT_BATCH,
        relation_type=PROCUREMENT_BATCH,
        document_types=(PROCUREMENT_BATCH,),
        line_key=_purchase_line_key,
        line_measure_fields=("total_amount",),
        formal_measure_field="total_amount",
        fact_fields=("quantity", "unit_price", "is_taxed", "material_item_id", "quantity_unit_id",
                     "inventory_effect", "material_source", "invoice_expectation"),
        window_days=0,
        near_days=-1,  # 不启用"邻日总量"补充
        identifier_fields=(),
    )


__all__ = [
    "BATCH_LEGACY_FIELDS",
    "BATCH_RELATION_FIELDS",
    "BATCH_SHAPE",
    "MODULE_ID",
    "PROCUREMENT_BATCH",
    "ProcurementBatchOwner",
    "procurement_batch_match_rule",
]
