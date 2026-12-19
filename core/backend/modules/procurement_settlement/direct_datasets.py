"""统一更正读取 ERPNext 原单，交采购直写入口执行。"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import date
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any

from backend.kernel.runtime.public import is_preview_only
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import LedgerError, remap_prior_names, resolve_prior_name, with_amendments

from . import procurement_money as money
from .erpnext_ledger import Ledger
from .ledger_documents import active_ledger_doc as _active_doc, active_purchase_doc as _purchase_doc

_PAYMENT = "Payment Entry"
_INVOICE = "Purchase Invoice"
_ORDER = "Purchase Order"
_VAT = "VAT Invoice"
_PREVIEWED: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar("procurement_money_previewed", default=None)

PAYMENT_FIELDS = {
    "supplier": "text", "posting_date": "date", "amount": "number", "mode_of_payment": "text",
    "reference_no": "text", "entity": "text", "purchase_payment_allocations": "text",
}
PURCHASE_FIELDS = {
    "supplier": "text", "posting_date": "date", "bill_date": "date", "entity": "text",
    "purchase_items": "text", "purchase_pricing": "text", "purchase_received": "text",
}
VAT_FIELDS = {
    "invoice_no": "text", "posting_date": "date", "invoice_type": "text", "invoice_status": "text",
    "purchase_vat_allocations": "text",
}
_LABELS = {
    "supplier": "供应方", "posting_date": "业务日期", "amount": "金额", "entity": "我方主体",
    "mode_of_payment": "付款方式", "reference_no": "对方流水号", "purchase_payment_allocations": "整份付款挂接",
    "bill_date": "开票日期", "purchase_items": "采购明细", "purchase_pricing": "订单定价明细",
    "purchase_received": "到货日期、仓库、批次", "invoice_no": "票号", "invoice_type": "票种", "invoice_status": "票状态",
    "purchase_vat_allocations": "整份进项票分配",
}


def _number(value, label, *, positive=False):
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise BusinessEditError(f"{label}不是有效数字") from None
    if not result.is_finite() or result < 0 or (positive and not result):
        raise BusinessEditError(f"{label}要{'大于' if positive else '不小于'} 0")
    return format(result.normalize(), "f")


def _allocations(value):
    rows = [{"purchase_invoice": name, "amount": amount} for name, amount in value.items()] if isinstance(value, dict) else value
    if not isinstance(rows, (list, tuple)):
        raise BusinessEditError("请填写哪几张应付单、各多少")
    output = {}
    for row in rows:
        name = str(row.get("purchase_invoice") or "").strip() if isinstance(row, dict) else ""
        if not name or name in output:
            raise BusinessEditError("每一行要写不同的应付单号")
        output[name] = _number(row.get("amount"), "金额", positive=True)
    return [{"purchase_invoice": name, "amount": amount} for name, amount in sorted(output.items())]


def _items(value):
    if not isinstance(value, (list, tuple)) or not value:
        raise BusinessEditError("请填写采购明细")
    rows = []
    for row in value:
        if not isinstance(row, dict) or not (row.get("row") or row.get("item_code")):
            raise BusinessEditError("每行请填写原单行号或货品编号")
        item = {key: str(row[key]).strip() for key in ("row", "item_code", "item_name", "uom", "description") if row.get(key)}
        for key, label in (("qty", "数量"), ("rate", "单价"), ("amount", "金额"), ("stated_rate", "原话单价")):
            if row.get(key) not in (None, ""):
                item[key] = _number(row[key], label, positive=key == "qty")
            elif key == "amount" and key in row:
                item[key] = None
        rows.append(item)
    return rows


def _received(value):
    if not isinstance(value, dict) or not value.get("date"):
        raise BusinessEditError("请填写到货日期，撤到货时填空值")
    try:
        day = date.fromisoformat(str(value["date"]))
    except ValueError:
        raise BusinessEditError("到货日期格式应为 YYYY-MM-DD") from None
    return {"date": day.isoformat(), **{key: str(value[key]).strip() for key in ("warehouse", "batch_no") if value.get(key)}}


FIELD_VALIDATORS = (
    ("purchase_payment_allocations", _allocations), ("purchase_vat_allocations", _allocations),
    ("purchase_items", _items), ("purchase_pricing", _items), ("purchase_received", _received),
)


def _remember(result, values):
    name = str(result.get("name") or "")
    if name and result.get("status") == "preview" and is_preview_only():
        _PREVIEWED.set({**(_PREVIEWED.get() or {}), name: dict(values)})
    return name


def _date(value):
    return str(value)[:10] if value else None


def _amounts(rows):
    amounts = {}
    for row in rows:
        if row.get("reference_doctype") != _INVOICE:
            continue
        value = abs(Decimal(str(row["allocated_amount"])))
        if value:
            name = row["reference_name"]
            amounts[name] = amounts.get(name, Decimal(0)) + value
    return _allocations(amounts)


async def _purchase_receipt(erp, doctype, name):
    field = "purchase_invoice" if doctype == _INVOICE else "purchase_order"
    matches = await erp.list("Purchase Receipt", fields=["name"],
                             filters=[["Purchase Receipt Item", field, "=", name], ["docstatus", "=", 1]],
                             order_by="posting_date desc, name asc")
    if not matches:
        return None
    receipt = await erp.get("Purchase Receipt", matches[0]["name"])
    items = [row for row in receipt.get("items") or () if row.get(field) == name]
    result = {"date": _date(receipt["posting_date"])}
    for key in ("warehouse", "batch_no"):
        values = {row.get(key) for row in items}
        if len(values) == 1 and None not in values and "" not in values:
            result[key] = values.pop()
    return result


async def _pricing(erp, name):
    child = "`tabPurchase Invoice Item`"
    rows = await erp.list(_INVOICE, fields=[f"{child}.po_detail as row", f"{child}.rate as rate"],
                          filters=[["Purchase Invoice Item", "purchase_order", "=", name], ["docstatus", "=", 1]])
    return [{"row": row["row"], "rate": _number(row["rate"], "单价")} for row in rows]


class _Reader:
    header_model = None

    def __init__(self, table, fields, read):
        self.table, self.fields, self.read = table, fields, read

    def field_kind(self, name):
        return self.fields[name]

    async def __call__(self, db, ref, *, fresh=False):
        name = str(ref)
        previewed = (_PREVIEWED.get() or {}).get(name) if is_preview_only() else None
        if previewed is not None:
            return previewed
        ledger = Ledger.open()
        try:
            return await self.read(ledger.erp, name)
        finally:
            await ledger.close()


async def _read_payment(erp, name):
    doc = await _active_doc(erp, _PAYMENT, name)
    if not doc or (doc.get("payment_type"), doc.get("party_type")) != ("Pay", "Supplier"):
        return None
    return {"supplier": doc["party"], "posting_date": _date(doc["posting_date"]), "amount": str(doc["paid_amount"]),
            "mode_of_payment": doc.get("mode_of_payment") or None, "reference_no": doc.get("reference_no") or None,
            "entity": doc.get("payer_entity") or None, "purchase_payment_allocations": _amounts(doc.get("references") or ())}


async def _read_purchase(erp, name):
    doctype, doc = await _purchase_doc(erp, name)
    if not doc:
        return None
    name = doc["name"]
    received = await _purchase_receipt(erp, doctype, name)
    orders = {row.get("purchase_order") for row in doc.get("items") or ()}
    if received is None and doctype == _INVOICE and len(orders) == 1 and any(orders):
        received = await _purchase_receipt(erp, _ORDER, orders.pop())
    return {"supplier": doc["supplier"], "posting_date": _date(doc.get("posting_date") or doc.get("transaction_date")),
            "bill_date": _date(doc.get("bill_date")), "entity": doc.get("payer_entity") or None,
            "purchase_items": _items([{"row": row["name"], "item_code": row.get("item_code"), "uom": row.get("uom"),
                                       "qty": row["qty"], "rate": row["rate"], "amount": row.get("amount")}
                                      for row in doc.get("items") or ()]),
            "purchase_pricing": await _pricing(erp, name) if doctype == _ORDER else None,
            "purchase_received": received}


async def _read_vat(erp, name):
    doc = await _active_doc(erp, _VAT, name, follow=True)
    if not doc or doc.get("direction") != "进项":
        return None
    return {"invoice_no": doc.get("invoice_no"), "posting_date": _date(doc["posting_date"]), "invoice_type": doc.get("invoice_type"),
            "invoice_status": doc.get("invoice_status"), "purchase_vat_allocations": _amounts(doc.get("allocations") or ())}


def _ai_dialog_source_key(kind: str, payload: dict[str, Any]) -> str:
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    return f"ai_dialog_agent:{kind}:{digest}"


async def _create_payment(db, values, *, reason, actor):
    payload = {key: value for key, value in values.items() if key in PAYMENT_FIELDS and key != "purchase_payment_allocations"}
    allocations = values.get("purchase_payment_allocations") or []
    source_key = _ai_dialog_source_key("procurement_payment", {**payload, "allocations": allocations})
    result = await money.pay_supplier({**payload, "allocations": allocations, "source_key": source_key, "basis": reason}, db=db)
    return _remember(result, {**values, "purchase_payment_allocations": allocations})


async def _edit_payment(db, ref, patch, *, reason, actor):
    if "mode_of_payment" in patch:
        # 改付款方式（如现金改转账）：按原生作废＋修订这一笔，付款科目随付款方式换，挂接照旧跟过去（所有者 12-07 要改，原入口只能改挂）。
        mode = str(patch.get("mode_of_payment") or "").strip()
        if not mode:
            raise BusinessEditError("请填写改成的付款方式")
        current = await _lookup(_read_payment, str(ref))
        if current is None:
            raise BusinessEditError("找不到这笔有效的供应方付款，请核对付款单号")
        payload = {"payment_entry": str(ref), "supplier": current["supplier"], "amount": current["amount"],
                   "posting_date": current["posting_date"], "mode_of_payment": mode,
                   "reference_no": current["reference_no"], "entity": current["entity"], "basis": reason}
        if "purchase_payment_allocations" in patch:
            payload["allocations"] = patch.get("purchase_payment_allocations") or []
        await money.pay_supplier(payload, db=db)
        return
    await money.set_payment_allocations({"payment_entry": str(ref),
        "allocations": patch.get("purchase_payment_allocations") or [], "basis": reason}, db=db)


async def _void_payment(db, ref, *, reason, actor):
    await money.cancel({"doctype": _PAYMENT, "name": str(ref), "basis": reason}, db=db)


async def _create_purchase(db, values, *, reason, actor):
    items = values.get("purchase_items") or []
    if len(items) != 1 or not items[0].get("item_code") or not items[0].get("qty") or "amount" not in items[0]:
        raise BusinessEditError("新记采购只能交一行，请写货品、数量，金额未定时填空值")
    line = {**items[0], "amount": items[0].get("amount"), "supplier": values["supplier"],
            "posting_date": values["posting_date"], "bill_date": values.get("bill_date"),
            "entity": values.get("entity"), "received": values.get("purchase_received")}
    line["source_key"] = _ai_dialog_source_key("procurement_purchase", line)
    result = await money.put_purchase_lines({"lines": [line], "basis": reason}, db=db)
    return _remember(result, values)


async def _lookup(reader, name):
    ledger = Ledger.open()
    try:
        return await reader(ledger.erp, name)
    finally:
        await ledger.close()


def _edit_refs(doctype, *, allocations=None):
    async def resolve(db, ref, values):
        if (not ref or doctype == _VAT) and allocations not in values:
            return ref, values
        ledger = Ledger.open()
        try:
            if ref and doctype != _VAT:
                ref = await resolve_prior_name(ledger.erp, doctype, ref)
            if allocations in values:
                rows = _allocations(values[allocations])
                await remap_prior_names(rows, names={"purchase_invoice": (_INVOICE,)}, erp=ledger.erp)
                values[allocations] = _allocations(rows)
            return ref, values
        except LedgerError as exc:
            raise BusinessEditError(str(exc)) from exc
        finally:
            await ledger.close()

    return resolve


async def _edit_purchase(db, ref, patch, *, reason, actor):
    doctype, doc = await _lookup(_purchase_doc, str(ref))
    if not doc:
        raise BusinessEditError("找不到有效采购单")
    target = {"purchase_invoice" if doctype == _INVOICE else "purchase_order": doc["name"], "basis": reason}
    if "purchase_received" in patch:
        if len(patch) != 1:
            raise BusinessEditError("改到货请单独提交")
        await money.set_received({**target, "received": patch["purchase_received"]}, db=db)
    elif "purchase_pricing" in patch:
        if doctype != _ORDER or "purchase_items" in patch:
            raise BusinessEditError("只有采购订单能定价，请单独提交定价明细")
        await money.price_order({**target, "items": patch["purchase_pricing"],
            "posting_date": patch.get("posting_date") or doc["transaction_date"], "bill_date": patch.get("bill_date")}, db=db)
    else:
        await money.amend_purchase({**target, "items": patch.get("purchase_items") or [],
            **{field: patch[field] for field in ("posting_date", "bill_date") if field in patch}}, db=db)


async def _void_purchase(db, ref, *, reason, actor):
    doctype, doc = await _lookup(_purchase_doc, str(ref))
    if not doc:
        raise BusinessEditError("找不到有效采购单")
    await money.cancel({"doctype": doctype, "name": doc["name"], "basis": reason}, db=db)


async def _edit_vat(db, ref, patch, *, reason, actor):
    ledger = Ledger.open()
    try:
        doc = await _active_doc(ledger.erp, _VAT, str(ref), follow=True)
        if not doc or doc.get("direction") != "进项":
            raise BusinessEditError("找不到有效的进项增值税发票")
        original_no = None
        if doc.get("return_against"):
            original = await ledger.erp.get(_VAT, doc["return_against"])
            original_no = original["invoice_no"]
    finally:
        await ledger.close()
    if set(patch) == {"purchase_vat_allocations"}:
        await money.set_vat_allocations({"vat_invoice": doc["name"], "allocations": patch["purchase_vat_allocations"] or [],
                                         "basis": reason}, db=db)
        return
    fields = ("invoice_no", "payer_entity", "posting_date", "party", "party_name", "party_tax_id",
              "invoice_type", "invoice_status", "net_total", "tax_amount", "grand_total")
    payload = {key: patch.get(key, doc.get(key)) for key in fields}
    if "purchase_vat_allocations" in patch:
        payload["allocations"] = patch["purchase_vat_allocations"] or []
    # 指明改的是哪张原票（C211a，#3760）：票号读错改正时按新票号查不到原票，会另开一张、错号票和它的分配仍有效；
    # 带上原票，账本在同一次里作废原票、按新票号修订，分配跟着原票走。
    await money.put_vat_invoice({**payload, "basis": reason, "return_against": original_no, "correction": True,
                                 "amends": doc["name"]}, db=db)


def direct_datasets() -> tuple[DatasetSpec, ...]:
    def spec(key, table, fields, reader, allowed, label, risk, hint, *, edit, refs, create=None, void=None, required=(), creation=(),
             amended=(), row_field_kinds):
        return DatasetSpec(
            key=f"procurement_money.{key}", rows=_Reader(table, fields, reader), row_prefix=table, ref_rows=True,
            allowed_fields=frozenset(allowed), required_fields=frozenset(), create_fields=frozenset(creation),
            create_required_fields=frozenset(required), allow_manual_create=create is not None,
            row_field_kinds=row_field_kinds, field_kinds=fields, field_labels_zh={field: _LABELS[field] for field in fields},
            owner_create=create, owner_edit=edit, owner_void=void,
            resolve_refs=with_amendments(refs, amended) if amended else refs,
            label_zh=label, write_permissions=("procurement.write",),
            risk_label=risk, agent_hint=hint,
        )

    return (
        spec("payment", "erp_supplier_payment", PAYMENT_FIELDS, _read_payment,
             ("purchase_payment_allocations", "mode_of_payment"),
             "采购付款（ERPNext）", "补付款、整份改挂、改付款方式（作废并修订，付款科目随方式换）或作废付款单。",
             "填 ERPNext 付款单号。改挂交整份挂接，没列的撤下留作预付。改付款方式只交 mode_of_payment（如 转账），"
             "供应方、金额、日期和挂接照原单。",
             row_field_kinds={"purchase_payment_allocations": {"amount": "number"}},
             edit=_edit_payment, refs=_edit_refs(_PAYMENT, allocations="purchase_payment_allocations"),
             create=_create_payment, void=_void_payment, amended=(_PAYMENT,),
             required=("supplier", "posting_date", "amount"), creation=PAYMENT_FIELDS),
        spec("purchase", "erp_purchase", PURCHASE_FIELDS, _read_purchase,
             ("purchase_items", "posting_date", "bill_date", "purchase_received", "purchase_pricing"),
             "采购单（ERPNext）", "采购改单会作废并修订，原有付款、进项票分配和收货跟随。",
             "填 ERPNext 应付单或采购订单号。改单填原单行号，定价填订单行号和金额或单价，改到货单独提交。",
             row_field_kinds={field: dict.fromkeys(("qty", "rate", "amount", "stated_rate"), "number")
                              for field in ("purchase_items", "purchase_pricing")},
             edit=_edit_purchase, refs=_edit_refs(_INVOICE), create=_create_purchase, void=_void_purchase,
             amended=(_INVOICE, _ORDER),
             required=("supplier", "posting_date", "purchase_items"),
             creation=("supplier", "posting_date", "bill_date", "entity", "purchase_items", "purchase_received")),
        spec("vat_allocation", "erp_purchase_vat", VAT_FIELDS, _read_vat, VAT_FIELDS,
             "进项增值税发票（ERPNext）", "改进项票票号、日期、票种、票状态或整份发票分配。",
             "填 ERPNext 进项增值税发票号。改分配交改后的整份清单，空清单撤销全部分配。",
             row_field_kinds={"purchase_vat_allocations": {"amount": "number"}},
             edit=_edit_vat, refs=_edit_refs(_VAT, allocations="purchase_vat_allocations"), amended=(_VAT,)),
    )
