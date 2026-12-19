"""统一更正入口的销售的钱数据集（直写，T9，总管 11-18）：按 ERPNext 单号认行，读写都直接对 ERPNext，经后端薄壳
``sales_money`` 调扩展包 ``bizhub_erp.sales_money``；本地不存任何决定。

- ``sales_money.payment``（行＝收款单号）：新建＝补收款（冲几张一次交）；改＝整份挂接；作废。
- ``sales_money.invoice``（行＝销售单号）：新建＝不出货收费项；改＝这张单改后的整份行（每行原单行号、数量、单价）、估价（作废＋修订，挂着的收款和
  增值税发票分配同一请求改指新单）；作废。改过的单读出来是修订后的那张。
- ``sales_money.vat_allocation``（行＝增值税发票号）：改＝这张票的整份分配。
- ``sales_money.journal_entry``（行＝日记账单号）：新建＝往来与期初调整凭证；作废＝只作废本入口建的（见 ``journal_adjustments``）。
- ``sales_money.delivery_note``（行＝发货单号）：只补原单空着的订单号、运单号、逐行客户发货编号、漏挂的订单行。
预演：统一入口在保存点里“只预览”调，扩展包照做一遍整体回滚；只预览时新建的单读不回，按这次要写的内容回读。
原因只给大白话（扩展包的原话）。来源依据（basis）＝更正入口的原因（给人看的话）。
接替老的 9a–9h（``sales_payment.*``、``sales_payment_allocation.*``、``sales_invoice.*``、``sales_invoice_allocation.*``、
``sales_batch.ledger_pricing``），那些和后面的“照决定写账”切换当天删。
"""

from __future__ import annotations

from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any, Mapping

from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import LedgerError, prior_line_target, remap_prior_names, resolve_prior_name, with_amendments

from .delivery_note_correction import (CONFIRMATION, ORDER_LINES, SHIPMENT_NO, delivery_note_dataset,
                                       normalize_delivery_confirmation, normalize_order_lines, normalize_shipment_numbers,
                                       normalize_waybill, separate_delivery_dataset)
from .journal_adjustments import journal_dataset, normalize_journal_lines

_PREVIEWED: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar("sales_money_previewed", default=None)
_CENT = Decimal("0.01")


def _money(value: Any, *, label: str) -> Decimal:
    try:
        amount = Decimal(str(value).strip()).quantize(_CENT)
    except (InvalidOperation, ValueError):
        raise BusinessEditError(f"{label}不是有效数字") from None
    return amount


def normalize_invoice_amounts(value: Any) -> list[dict[str, str]]:
    """整份挂接／分配：``[{"sales_invoice": 销售单号, "amount": 金额}]``；没列的就是不挂，``[]``＝全撤。同一张单只列一次、金额大于 0。"""

    rows = [{"sales_invoice": key, "amount": amount} for key, amount in value.items()] if isinstance(value, dict) else value
    if not isinstance(rows, (list, tuple)):
        raise BusinessEditError("要写成清单：哪几张销售单、各多少")
    out: dict[str, Decimal] = {}
    for row in rows:
        name = str((row or {}).get("sales_invoice") or "").strip() if isinstance(row, dict) else ""
        if not name:
            raise BusinessEditError("清单里每一行都要写销售单号")
        if name in out:
            raise BusinessEditError(f"同一张销售单列了两次：{name}")
        amount = _money(row.get("amount"), label="金额")
        if amount <= 0:
            raise BusinessEditError("金额要大于 0；不挂的那张就别列")
        out[name] = amount
    return [{"sales_invoice": name, "amount": format(out[name], "f")} for name in sorted(out)]


def normalize_invoice_items(value: Any) -> list[dict[str, Any]]:
    """销售单的行：改单写 ``sales_invoice_item``（原单行号）＋要改的数量、单价；补收费项写 ``item_code``＋数量、单价。"""

    if not isinstance(value, (list, tuple)) or not value:
        raise BusinessEditError("要写清楚改哪几行、改成多少")
    out = []
    for row in value:
        if not isinstance(row, dict) or not (row.get("sales_invoice_item") or row.get("item_code")):
            raise BusinessEditError("每一行要写原单行号或货品")
        item = {key: str(row[key]).strip() for key in ("sales_invoice_item", "item_code") if row.get(key)}
        for key, label in (("qty", "数量"), ("rate", "单价")):
            if row.get(key) not in (None, ""):
                number = Decimal(str(row[key]).strip()) if str(row[key]).strip() else None
                if number is None or number < 0 or (key == "qty" and number == 0):
                    raise BusinessEditError(f"{label}要大于 0")
                item[key] = format(number.normalize(), "f")
        out.append(item)
    return sorted(out, key=lambda row: (row.get("sales_invoice_item", ""), row.get("item_code", "")))


def _remember(name: str, values: dict[str, Any]) -> None:
    from backend.kernel.runtime.public import is_preview_only

    if is_preview_only():
        _PREVIEWED.set({**(_PREVIEWED.get() or {}), name: dict(values)})


def _previewed(ref: str) -> dict[str, Any] | None:
    from backend.kernel.runtime.public import is_preview_only

    return dict((_PREVIEWED.get() or {})[ref]) if is_preview_only() and ref in (_PREVIEWED.get() or {}) else None


async def _doc(doctype: str, name: str, *, erp=None, live: bool = False) -> dict[str, Any] | None:
    from .erpnext_ledger import Ledger

    ledger = Ledger.open() if erp is None else None
    if ledger is not None:
        erp = ledger.erp
    try:
        rows = await erp.list(doctype, fields=["name", "docstatus"], filters=[["name", "=", name]], live=live)
        if not rows:
            return None
        if doctype == "Sales Invoice" and int(rows[0]["docstatus"]) == 2:
            # 改过的单：顺着修订链找到现在有效的那张
            while True:
                nxt = await erp.list(
                    doctype,
                    fields=["name", "docstatus"],
                    filters=[["amended_from", "=", name], ["docstatus", "in", [1, 2]]],
                    live=live,
                )
                if not nxt:
                    return None
                name = nxt[0]["name"]
                if int(nxt[0]["docstatus"]) == 1:
                    break
        elif int(rows[0]["docstatus"]) != 1:
            return None
        return await erp.get(doctype, name, live=live)
    finally:
        if ledger is not None:
            await ledger.close()


def _edit_refs(doctype, *, allocations=None):
    async def resolve(db, ref, values):
        from .erpnext_ledger import Ledger

        if (not ref or doctype == "VAT Invoice") and allocations not in values:
            return ref, values
        ledger = Ledger.open()
        try:
            if ref and doctype != "VAT Invoice":
                ref = await resolve_prior_name(ledger.erp, doctype, ref)
            if allocations in values:
                rows = normalize_invoice_amounts(values[allocations])
                await remap_prior_names(rows, names={"sales_invoice": ("Sales Invoice",)}, erp=ledger.erp)
                values[allocations] = normalize_invoice_amounts(rows)
            if ref and "invoice_items" in values and (doc := await _doc(doctype, ref, erp=ledger.erp)):
                rows = normalize_invoice_items(values["invoice_items"])
                for row in rows:
                    if line := row.get("sales_invoice_item"):
                        row["sales_invoice_item"] = await prior_line_target(
                            ledger.erp, doctype, doc["name"], line, doc=doc) or line
                values["invoice_items"] = rows
            return ref, values
        except LedgerError as exc:
            raise BusinessEditError(str(exc)) from exc
        finally:
            await ledger.close()

    return resolve


class _Reader:
    header_model = None
    fields: dict[str, str] = {}

    def field_kind(self, name: str) -> str:
        return self.fields[name]


# ---------------------------------------------------------------- 收款

PAYMENT_FIELDS = {"customer": "text", "posting_date": "date", "amount": "number", "mode_of_payment": "text",
                  "reference_no": "text", "payment_allocations": "text"}


class PaymentReader(_Reader):
    table = "erp_payment_entry"
    fields = PAYMENT_FIELDS

    async def __call__(self, db: Any, ref: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        ref = str(ref)
        shown = _previewed(ref)
        if shown is not None:
            return shown
        doc = await _doc("Payment Entry", ref, live=fresh)
        if doc is None or doc.get("payment_type") != "Receive":
            return None
        return {"customer": doc.get("party"), "posting_date": str(doc.get("posting_date"))[:10],
                "amount": str(doc.get("paid_amount")), "mode_of_payment": doc.get("mode_of_payment") or None,
                "reference_no": doc.get("reference_no") or None,
                "payment_allocations": normalize_invoice_amounts([
                    {"sales_invoice": row["reference_name"], "amount": row["allocated_amount"]}
                    for row in doc.get("references") or () if row.get("reference_doctype") == "Sales Invoice"
                    and Decimal(str(row.get("allocated_amount") or 0)) > 0])}


def _ai_dialog_source_key(kind: str, payload: Mapping[str, Any]) -> str:
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    return f"ai_dialog_agent:{kind}:{digest}"


async def _create_payment(db: Any, values: dict[str, Any], *, reason: str, actor: str) -> str:
    from .sales_money import receive_payment

    allocations = [{"sales_invoice": row["sales_invoice"], "amount": row["amount"]}
                   for row in values.get("payment_allocations") or ()]
    source_key = _ai_dialog_source_key("sales_payment", {
        "customer": values["customer"],
        "posting_date": values["posting_date"],
        "amount": values["amount"],
        "mode_of_payment": values.get("mode_of_payment"),
        "reference_no": values.get("reference_no"),
        "allocations": allocations,
    })
    result = await receive_payment({
        "customer": values["customer"], "posting_date": values["posting_date"], "amount": values["amount"],
        "mode_of_payment": values.get("mode_of_payment"), "reference_no": values.get("reference_no"),
        "allocations": allocations, "source_key": source_key,
        "basis": reason})
    name = str(result.get("name") or "")
    _remember(name, {key: values.get(key) for key in PAYMENT_FIELDS})
    return name


async def _edit_payment(db: Any, ref: Any, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    from .sales_money import set_payment_allocations

    await set_payment_allocations({"payment_entry": str(ref), "basis": reason,
                                   "allocations": [{"sales_invoice": row["sales_invoice"], "amount": row["amount"]}
                                                   for row in patch.get("payment_allocations") or ()]})


async def _void(doctype: str, ref: Any, reason: str) -> None:
    from .sales_money import cancel

    await cancel({"doctype": doctype, "name": str(ref), "basis": reason})


# ---------------------------------------------------------------- 销售单

INVOICE_FIELDS = {"customer": "text", "posting_date": "date", "invoice_items": "text", "estimated": "bool",
                  "no_vat_invoice": "bool", "delivery_rate_follows": "bool"}


def _rate(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(Decimal("0.000000001"))


async def _delivery_rates_match(doc: dict[str, Any], *, live: bool = False) -> bool:
    """销售单每一行和它挂的发货单行单价一样（没挂发货单的不算）。两边本来可以不同，由改的人挑要不要对齐。"""
    from .erpnext_ledger import Ledger

    rows = [row for row in doc.get("items") or () if row.get("delivery_note") and row.get("dn_detail")]
    if not rows:
        return True
    ledger = Ledger.open()
    try:
        deliveries = {
            name: await ledger.erp.get("Delivery Note", name, live=live)
            for name in sorted({row["delivery_note"] for row in rows})
        }
    finally:
        await ledger.close()
    rates = {line["name"]: line.get("rate") for delivery in deliveries.values() for line in delivery.get("items") or ()}
    return all(row["dn_detail"] in rates and _rate(rates[row["dn_detail"]]) == _rate(row.get("rate")) for row in rows)


class InvoiceReader(_Reader):
    table = "erp_sales_invoice"
    fields = INVOICE_FIELDS

    async def __call__(self, db: Any, ref: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        ref = str(ref)
        shown = _previewed(ref)
        if shown is not None:
            return shown
        doc = await _doc("Sales Invoice", ref, live=fresh)
        if doc is None or int(doc.get("is_return") or 0):
            return None
        return {"customer": doc.get("customer"), "posting_date": str(doc.get("posting_date"))[:10],
                "invoice_items": normalize_invoice_items([
                    {"sales_invoice_item": row["name"], "qty": row.get("qty"), "rate": row.get("rate")}
                    for row in doc.get("items") or ()]),
                "estimated": bool(int(doc.get("bizhub_estimated") or 0)),
                "no_vat_invoice": bool(int(doc.get("bizhub_no_vat_invoice") or 0)),
                "delivery_rate_follows": await _delivery_rates_match(doc, live=fresh)}


async def _create_invoice(db: Any, values: dict[str, Any], *, reason: str, actor: str) -> str:
    from .sales_money import create_sales_invoice

    items = [{"item_code": row["item_code"], "qty": row.get("qty") or "1", "rate": row["rate"]}
             for row in values.get("invoice_items") or () if row.get("item_code") and row.get("rate")]
    if not items:
        raise BusinessEditError("补销售单要写收什么钱（货品）、数量、单价")
    source_key = _ai_dialog_source_key("sales_invoice", {
        "customer": values["customer"],
        "posting_date": values["posting_date"],
        "items": items,
    })
    result = await create_sales_invoice({"customer": values["customer"], "posting_date": values["posting_date"],
                                         "items": items, "source_key": source_key, "basis": reason})
    name = str(result.get("name") or "")
    _remember(name, {key: values.get(key) for key in INVOICE_FIELDS})
    return name


async def _edit_invoice(db: Any, ref: Any, patch: dict[str, Any], *, reason: str, actor: str) -> Any:
    from backend.kernel.runtime.public import is_preview_only
    from backend.schemas.source_trace import BusinessEditImpactOut

    from .sales_money import amend_sales_invoice

    payload: dict[str, Any] = {"sales_invoice": str(ref), "basis": reason,
                               "items": [row for row in patch.get("invoice_items") or () if row.get("sales_invoice_item")]}
    if "estimated" in patch:
        payload["estimated"] = bool(patch["estimated"])
    if "posting_date" in patch:
        payload["posting_date"] = patch["posting_date"]
    if "no_vat_invoice" in patch:
        payload["no_vat_invoice"] = bool(patch["no_vat_invoice"])
    align = bool(patch.get("delivery_rate_follows"))
    if align:
        payload["align_delivery_rates"] = True
    result = await amend_sales_invoice(payload)
    if not is_preview_only():
        return None
    pairs = (result or {}).get("delivery_rates") or []
    notes = []
    if "no_vat_invoice" in patch and (deliveries := (result or {}).get("delivery_notes")):
        notes.append(f"开不开票连着改发货单 {'、'.join(deliveries)} 上挂这张销售单的那几行（不作废）")
    if pairs:
        # 两边单价不一样（如按税票价开销售单、发货单记发货价）：两边的价都列出来，对不对齐由改的人挑。
        listed = "；".join(f"发货单 {pair['delivery_note']} 那一行 {_rate(pair['delivery_rate']).normalize():f}，"
                          f"销售单（改后）{_rate(pair['invoice_rate']).normalize():f}" for pair in pairs)
        follow = ("勾了“发货单单价和销售单一致”：发货单一起作废＋修订成销售单的价" if align else
                  "没勾“发货单单价和销售单一致”：这次只改销售单，发货单照旧；要发货单跟着改就勾上")
        notes.append(f"销售单和发货单单价不一样：{listed}。{follow}")
    if not notes:
        return None
    return BusinessEditImpactOut(level="warn" if pairs else "info", code="sales_invoice_delivery_links",
                                 message="；".join(notes))


# ---------------------------------------------------------------- 增值税发票分配

VAT_FIELDS = {"vat_allocations": "text", "vat_face_lines": "text"}


def normalize_face_lines(value: Any) -> list[dict[str, Any]]:
    """整份票面货品行：``[{"name": 票面品名, "quantity": 数量, "unit": 单位, "amount": 未税金额, "tax_amount": 税额}]``，
    照票面逐行抄；货品和克重由账本按企业参数认，认不出整张不改。"""

    if not isinstance(value, (list, tuple)) or not value:
        raise BusinessEditError("要写成清单：票面每一行的品名、数量、单位、未税金额、税额")
    if any(not isinstance(row, dict) or not str(row.get("name") or row.get("item_name") or "").strip() for row in value):
        raise BusinessEditError("票面每一行都要写品名")
    from backend.kernel.runtime.public import MASS_UNIT_GRAMS, parse_measure

    def grams(row):
        # 账本只存克重：克、千克这类重量单位按内核同一张单位表折成克、单位写 g，和回读同一个样子（副本回放查出“克”对“g”）。
        unit = str(row.get("unit") or "").strip().lower()
        if unit not in MASS_UNIT_GRAMS or row.get("quantity") in (None, ""):
            return dict(row)
        weight = parse_measure(f"{row['quantity']}{unit}", target_unit="g")
        return {**row, "unit": "g", "quantity": row["quantity"] if MASS_UNIT_GRAMS[unit] == 1 or weight is None else str(weight)}

    return [grams(row) for row in value]


class VatReader(_Reader):
    table = "erp_vat_invoice"
    fields = VAT_FIELDS

    async def __call__(self, db: Any, ref: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        doc = await _doc("VAT Invoice", str(ref), live=fresh)
        if doc is None:
            return None
        return {"vat_allocations": normalize_invoice_amounts([
            {"sales_invoice": row["reference_name"], "amount": abs(Decimal(str(row["allocated_amount"])))}
            for row in doc.get("allocations") or () if row.get("reference_doctype") == "Sales Invoice"]),
            # 没挂货品的行只存了票面原文，克重栏是空的 0：不当成 0 克交回去
            "vat_face_lines": [{"name": row.get("printed_item_name") or "", "quantity": row.get("weight_g") if row.get("item_code") else "",
                                "unit": "g" if row.get("item_code") else "",
                                "amount": row.get("line_net_amount"), "tax_amount": row.get("line_tax_amount")}
                               for row in doc.get("face_lines") or ()]}


async def _edit_vat(db: Any, ref: Any, patch: dict[str, Any], *, reason: str, actor: str) -> None:
    from .sales_money import set_vat_allocations, set_vat_face_lines

    if "vat_face_lines" in patch:
        await set_vat_face_lines({"vat_invoice": str(ref), "basis": reason, "face_lines": patch["vat_face_lines"]})
    if "vat_allocations" in patch:
        await set_vat_allocations({"vat_invoice": str(ref), "basis": reason,
                                   "allocations": [{"sales_invoice": row["sales_invoice"], "amount": row["amount"]}
                                                   for row in patch.get("vat_allocations") or ()]})


# ---------------------------------------------------------------- 登记

FIELD_VALIDATORS = ((CONFIRMATION, normalize_delivery_confirmation), ("payment_allocations", normalize_invoice_amounts),
                    ("vat_allocations", normalize_invoice_amounts),
                    ("vat_face_lines", normalize_face_lines),
                    ("invoice_items", normalize_invoice_items), ("lr_no", normalize_waybill),
                    (SHIPMENT_NO, normalize_shipment_numbers), (ORDER_LINES, normalize_order_lines),
                    ("journal_lines", normalize_journal_lines))


class PendingReturnReader:
    table = "sales_return_case"
    header_model = None
    fields = {"sales_invoice": "text", "crystal_id": "text", "weight_g": "number"}

    async def __call__(self, db, ref, *, fresh=False):
        from backend.modules.sales.public import return_writes

        if preview := _previewed(f"return:{ref}"):
            return preview
        for case in await return_writes.native_cases([ref]) or ():
            if case.physical_return_mode != "required" or case.financial_adjustment_status != "confirmed":
                return None
            credits = {s.source_item_key: s.source_id for s in case.sources if s.source_channel == "sales_invoice"}
            for item in case.items:
                if item.crystal_id in credits:
                    return {"sales_invoice": credits[item.crystal_id], "crystal_id": item.crystal_id,
                            "weight_g": item.claimed_weight_g}


async def _await_return(db, values, *, reason, actor):
    """12-16「挂一个关注，等到实际退回来才算完成」。只认已冲红的实物行，退货案负责方随原发货行入库关案。"""
    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.inventory.public.erpnext import batch_label
    from backend.modules.platform.agent_runtime.public import compiler_policy

    credit, crystal, grams = values["sales_invoice"], values["crystal_id"], values["weight_g"]
    doc = await _doc("Sales Invoice", credit, live=True)
    if not doc or doc["name"] != credit or not doc.get("is_return") or not doc.get("return_against") or doc.get("update_stock"):
        raise BusinessEditError("请选择已提交、关联原销售单且未更新库存的红字销售单")
    lines = [i for i in doc["items"] if i.get("batch_no")
             and batch_label(i["batch_no"], i["item_code"]).partition("@")[0] == crystal]
    if len(lines) != 1 or not lines[0].get("dn_detail") or lines[0]["stock_uom"] != "克" or (
            Decimal(str(lines[0]["stock_qty"])) != -Decimal(grams) or Decimal(grams) <= 0):
        raise BusinessEditError("请核对红字行的晶体编号、原发货行和退货克重")
    line = lines[0]
    origin = {"doctype": "Delivery Note", "name": line["delivery_note"], "line": line["dn_detail"]}
    delivery = await _doc("Delivery Note", origin["name"], live=True)
    if not delivery or delivery.get("is_return") or not any(
            i["name"] == origin["line"] and not i.get("returned_qty") for i in delivery["items"]):
        raise BusinessEditError("未找到有效原发货行或实物已经退回")
    facts = {"customer_name": doc["customer"], "po_number": doc["po_no"], "return_disposition": "physical_return",
             "rejected_weight_g": grams, "notes": f"待收退货实物：{crystal} {grams} 克，原发货 {origin['name']}，"
             f"原销售单 {doc['return_against']}，已冲红 {credit}。{doc.get('remarks') or ''}",
             "items": [{"case_effect": "new_item", "physical_return_required": True, "crystal_id": crystal,
                        "item_name": line["item_name"], "weight_g": grams, "return_origin": origin}]}
    owner = compiler_policy().owner
    args = dict(source_channel="sales_invoice", source_id=credit, source_item_key=crystal,
                source_event_at=doc["posting_date"], record_type="quality_reject", facts=facts,
                source_payload_extra={"actor": actor, "reason": reason})
    check = await owner.preview_return_case_evidence(db, **args)
    if check["status"] != "ready":
        raise BusinessEditError(check.get("reason") or "原发货行无法核实")
    if existing := check["preview"]["target_case_id"]:
        return existing
    if is_preview_only():
        _remember("return:0", values)
        return 0
    result = await owner.apply_return_case_evidence(db, **args)
    if not result.get("return_case_id"):
        raise BusinessEditError(result.get("reason") or "未建成待收退货实物关注")
    return result["return_case_id"]


def direct_datasets() -> tuple[DatasetSpec, ...]:
    write = ("sales.write",)
    return (
        delivery_note_dataset(), separate_delivery_dataset(), journal_dataset(),
        DatasetSpec(
            key="sales_money.pending_return", rows=PendingReturnReader(), row_prefix="sales-return-case",
            allowed_fields=frozenset(), create_fields=frozenset(PendingReturnReader.fields),
            create_required_fields=frozenset(PendingReturnReader.fields), field_kinds=PendingReturnReader.fields,
            field_labels_zh={"sales_invoice": "红字销售单", "crystal_id": "晶体编号", "weight_g": "退货克重"},
            owner_create=_await_return, allow_manual_create=True, write_permissions=write,
            label_zh="待收退货实物", risk_label="只挂退货关注，不改库存和应收。",
            agent_hint="已冲红且实物未回仓，按红字销售单号、内部晶体编号和克重逐块新建，实收入库后自动关闭。"),
        DatasetSpec(
            key="sales_money.payment", rows=PaymentReader(), row_prefix=PaymentReader.table, ref_rows=True,
            allowed_fields=frozenset({"payment_allocations"}),
            create_fields=frozenset(PAYMENT_FIELDS),
            required_fields=frozenset(), create_required_fields=frozenset({"customer", "posting_date", "amount"}),
            row_field_kinds={"payment_allocations": {"amount": "number"}},
            field_kinds=PAYMENT_FIELDS,
            field_labels_zh={"customer": "客户", "posting_date": "收款日期", "amount": "金额", "mode_of_payment": "付款方式",
                             "reference_no": "对方流水号", "payment_allocations": "冲哪几张销售单、各多少"},
            owner_create=_create_payment, owner_edit=_edit_payment,
            resolve_refs=with_amendments(_edit_refs("Payment Entry", allocations="payment_allocations"), ("Payment Entry",)),
            owner_void=lambda db, ref, *, reason, actor: _void("Payment Entry", ref, reason), allow_manual_create=True,
            label_zh="收款（ERPNext 直写）", write_permissions=write,
            risk_label="直接改 ERPNext 收款单：补收款、整份改挂撤挂、作废；挂超、客户不符由 ERPNext 拦。",
            agent_hint="行号写 ERPNext 收款单号；改挂交这笔收款改后的整份挂接，没列的撤下留作预收。"),
        DatasetSpec(
            key="sales_money.invoice", rows=InvoiceReader(), row_prefix=InvoiceReader.table, ref_rows=True,
            allowed_fields=frozenset({"invoice_items", "estimated", "posting_date", "no_vat_invoice", "delivery_rate_follows"}),
            create_fields=frozenset({"customer", "posting_date", "invoice_items"}),
            required_fields=frozenset(), create_required_fields=frozenset({"customer", "posting_date", "invoice_items"}),
            row_field_kinds={"invoice_items": {"qty": "number", "rate": "number"}},
            field_kinds=INVOICE_FIELDS,
            field_labels_zh={"customer": "客户", "posting_date": "日期", "invoice_items": "货品行（数量、单价）",
                             "estimated": "估价", "no_vat_invoice": "不开票",
                             "delivery_rate_follows": "发货单单价和销售单一致"},
            owner_create=_create_invoice, owner_edit=_edit_invoice, resolve_refs=with_amendments(_edit_refs("Sales Invoice"), ("Sales Invoice",),
                                         {"invoice_items": ("sales_invoice_item", ("bizhub_line_key", "dn_detail", "so_detail"))}),
            # 修订单的行先后会变：回读、原值核对按行号一行对一行比，不按先后。
            patch_row_fields={"invoice_items": "sales_invoice_item"},
            owner_void=lambda db, ref, *, reason, actor: _void("Sales Invoice", ref, reason), allow_manual_create=True,
            label_zh="销售单（ERPNext 直写）", write_permissions=write,
            risk_label="直接改 ERPNext 销售单：改价改量（作废＋修订，收款和发票分配跟着改指新单）、改开不开票（原单和它挂的发货单行上"
                       "直接改，不作废）、补收费项、作废。销售单和挂着的发货单单价不一样时预览里两边的价都列出来，"
                       "勾了“发货单单价和销售单一致”才把发货单一起作废＋修订成销售单的价。",
            agent_hint="改单交这张单改后的整份行：每行原单行号、数量（按合格数量记，不收接受率）、单价；"
                       "不开票打勾 no_vat_invoice=true、要开票 false，可以单独改；两边单价本来可以不同（如按税票价开销售单），"
                       "确是只改了一边的才勾 delivery_rate_follows=true；补销售单只收不进库存的收费项。"),
        DatasetSpec(
            key="sales_money.vat_allocation", rows=VatReader(), row_prefix=VatReader.table, ref_rows=True,
            allowed_fields=frozenset({"vat_allocations", "vat_face_lines"}), required_fields=frozenset(),
            row_field_kinds={"vat_allocations": {"amount": "number"},
                             "vat_face_lines": dict.fromkeys(("quantity", "amount", "tax_amount"), "number")},
            field_kinds=VAT_FIELDS, field_labels_zh={"vat_allocations": "分到哪几张销售单、各多少",
                                                     "vat_face_lines": "票面货品行（品名、数量、单位、未税金额、税额）"},
            owner_edit=_edit_vat, resolve_refs=with_amendments(_edit_refs("VAT Invoice", allocations="vat_allocations"), ("VAT Invoice",)),
            label_zh="增值税发票分配（ERPNext 直写）", write_permissions=write,
            risk_label="直接改这张增值税发票的整份分配或整份票面货品行（提交后可改，不作废重开）；不超票面由 ERPNext 单据自己拦。",
            agent_hint="行号写增值税发票号（VAT-…）；交这张票改后的整份分配，或照票面逐行抄的整份票面货品行。"),
    )
