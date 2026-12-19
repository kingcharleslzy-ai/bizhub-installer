"""销售的钱直写口子的后端薄壳（T9，总管 11-18 定）：读单、值班台、统一更正写销售的钱都经这里，调扩展包
``bizhub_erp.sales_money`` 的同名方法，在 ERPNext 里一次办完。

只转调用：本地不存任何决定，不另算规则（规矩在扩展包的方法和单据事件里，页面、后台手改都过同一处）。
- “只预览”（``preview_only``，统一更正入口的预演、读单的试做）自动带 ``preview: true``：ERPNext 照做一遍再整体回滚。
- 被拦（拒收）抛 ``LedgerError``，原因是扩展包给的大白话；连不上抛 ``LedgerUnavailable``，读单照等待重试走。
- 调用方要给 ``source_key``（消息／单据身份）和 ``basis``（只放给人看的话，不拼内部号）；同一来源键重交判已办、零写入。
接口全文见共享笔记 ``t9-sales-money-direct-interface.md``。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from typing import Any, Iterable, Mapping

METHODS = ("receive_payment", "set_payment_allocations", "create_sales_invoice", "amend_sales_invoice",
           "cancel", "set_vat_allocations", "put_vat_invoice",
           "set_vat_face_lines")


async def call(method: str, payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    """调扩展包 ``bizhub_erp.sales_money.<method>``，返回它的结果（``status``/``docs``/``summary``/``name``）。
    ``payload`` 里给 ``evidence_message_ids``（证据消息号）且传了 ``db`` 时，这里取出群图片随请求带上，挂在新单上。"""

    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.platform.operations.public import call_ledger_method

    from .erpnext_ledger import Ledger

    if method not in METHODS:
        raise ValueError(f"sales_money_method_unknown:{method}")
    preview = is_preview_only()
    return await call_ledger_method(Ledger.open, f"bizhub_erp.sales_money.{method}", payload, preview=preview, db=db)


async def receive_payment(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("receive_payment", payload, db=db)


async def set_payment_allocations(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("set_payment_allocations", payload, db=db)


async def create_sales_invoice(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("create_sales_invoice", payload, db=db)


async def amend_sales_invoice(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("amend_sales_invoice", payload, db=db)


async def cancel(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("cancel", payload, db=db)


async def set_vat_allocations(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    return await call("set_vat_allocations", payload, db=db)


async def set_vat_face_lines(payload: Mapping[str, Any], *, db: Any = None) -> dict[str, Any]:
    """改一张销项增值税发票的整份票面货品行（提交后可改，不作废重开）：``{vat_invoice, face_lines, basis}``，
    ``face_lines`` 原样交读单读出的票面行。"""
    from backend.modules.platform.operations.public import printed_face_lines

    return await call("set_vat_face_lines", {**payload, "face_lines": printed_face_lines(payload.get("face_lines")) or []}, db=db)


def vat_original_number(notes: Any) -> str | None:
    originals = {
        value
        for listed in re.findall(
            r"原票号\s*[:：=]\s*([A-Za-z0-9-]+(?:\s*[、,，/和及]\s*[A-Za-z0-9-]+)*)", str(notes or ""),
        )
        for value in re.split(r"\s*[、,，/和及]\s*", listed) if value
    }
    return next(iter(originals)) if len(originals) == 1 else None


async def put_vat_invoice(
    *,
    invoice_number: str,
    issuer_name: str,
    issuer_tax_id: str,
    invoice_date: Any,
    buyer_name: str,
    buyer_tax_id: str,
    net_total: Any,
    tax_amount: Any,
    grand_total: Any,
    invoice_type: Any = None,
    invoice_status: Any = None,
    basis: Any = "",
    party: str = "",
    return_against: str | None = None,
    face_lines: Iterable[Any] | None = None,
    evidence_message_ids: Iterable[int] = (),
    correction: bool = False,
    db: Any = None,
) -> dict[str, Any]:
    """按票号、税号、票面和原件归档销项票。"""
    from backend.modules.platform.operations.public import invoice_status_option, invoice_type_option, printed_face_lines

    from .sales_settlement_service import normalize_invoice_number, resolve_own_company_identity

    number = normalize_invoice_number(invoice_number)
    entity, _ = resolve_own_company_identity(issuer_name, issuer_tax_id)
    payload = {
        "invoice_no": number, "payer_entity": entity, "posting_date": str(invoice_date)[:10],
        "party_name": buyer_name, "party_tax_id": buyer_tax_id,
        "net_total": str(net_total), "tax_amount": str(tax_amount), "grand_total": str(grand_total),
        "source_key": f"bizhub:vat_invoice:销项-{entity}-{number}", "basis": str(basis or ""),
    }
    if correction:
        payload["correction"] = True
    if invoice_kind := invoice_type_option(invoice_type):
        payload["invoice_type"] = invoice_kind
    if status := invoice_status_option(invoice_status):
        payload["invoice_status"] = status
    if party:
        payload["party"] = party
    if return_against:
        payload["return_against"] = normalize_invoice_number(return_against)
    if faces := printed_face_lines(face_lines):
        payload["face_lines"] = faces
    if evidence_ids := list(evidence_message_ids):
        payload["evidence_message_ids"] = evidence_ids
    return await call("put_vat_invoice", payload, db=db)


async def recorded_vat_invoices(invoice_number: Any) -> list[dict[str, Any]]:
    """读单问到的票号在 ERPNext 已经记过的增值税发票（读单关系里摆出来，由模型认是不是同一张）。"""
    from .erpnext_ledger import Ledger

    number = str(invoice_number or "").strip()
    if not number:
        return []
    ledger = Ledger.open()
    try:
        return await ledger.erp.list("VAT Invoice", fields=["name", "invoice_no", "posting_date", "party", "grand_total",
                                                            "direction"],
                                     filters=[["invoice_no", "=", number], ["docstatus", "=", 1]])
    finally:
        await ledger.close()


async def recorded_vat_invoice(*, invoice_number: str, issuer_name: str, issuer_tax_id: str, grand_total: Any) -> str | None:
    """同开票主体、同票号、同价税合计的销项票已经入账就返回它的单号（同一张票就是这三样一样）。"""
    from decimal import Decimal

    from .erpnext_ledger import Ledger
    from .sales_settlement_service import normalize_invoice_number, resolve_own_company_identity

    number = normalize_invoice_number(invoice_number)
    entity, _ = resolve_own_company_identity(issuer_name, issuer_tax_id)
    ledger = Ledger.open()
    try:
        rows = await ledger.erp.list("VAT Invoice", fields=["name", "grand_total"], filters=[
            ["invoice_no", "=", number], ["payer_entity", "=", entity], ["direction", "=", "销项"], ["docstatus", "=", 1]])
    finally:
        await ledger.close()
    same = [row["name"] for row in rows if Decimal(str(row["grand_total"])) == Decimal(str(grand_total))]
    return same[0] if len(same) == 1 else None


async def read_crystal_return_origins(
    *, customer, posting_date, crystal_id=None, external_crystal_id=None, original_weight=None,
    reference=None, needed=0, physical=True, exclude_source=None, po_number=None, shipment_num=None,
    posted_before=None,
):
    from backend.modules.inventory.public.erpnext import InventoryLedger
    from backend.modules.platform.operations.public import remap_prior_names
    from backend.modules.sales.public import return_origin

    ledger = InventoryLedger()
    try:
        refs = {"return_origin": reference}
        if reference:
            await remap_prior_names(refs, names={}, references=frozenset(refs), erp=ledger.erp)
        returns = [(kind, doc) for kind, doc in await ledger.source_documents(exclude_source)
                   if doc.get("is_return")] if exclude_source else []
        excluded = {doc["name"] for _, doc in returns}
        returned_details = {detail["name"] for kind, doc in returns if kind == "Delivery Note"
                            for detail in doc["items"]}
        if returned_details:
            credits = await ledger.return_invoice_lines(
                customer=customer, item_codes=(), delivery_details=returned_details, returns_only=True)
            excluded.update(credit["name"] for credit in credits)
        return await return_origin.read_origins(
            ledger, customer=customer, item_codes=(), stock_unit="克", before=posting_date,
            crystal_id=crystal_id, customer_shipment_no=external_crystal_id, original_weight=original_weight,
            reference=refs["return_origin"], needed=needed, physical=physical, excluded=excluded,
            po_number=po_number, shipment_number=shipment_num, posted_before=posted_before,
        )
    finally:
        await ledger.close()


async def apply_sales_return(
    db, *, customer=None, posting_date=None, source_key=None, deductions=(),
    physical_write=None, basis="", dry_run=False, defer=False, withdrawals=(),
):
    """Submit the stock return and the confirmed financial-only rows through the same transaction.

    ``withdrawals``：同一块从扣重改成整块退回时，撤回原发货行上这些来源记的扣重
    （每项 ``return_origin`` 原发货行、``sources`` 可能记过的来源键、``note`` 理由）；没记过的不发。"""
    from collections import defaultdict
    from decimal import Decimal, InvalidOperation

    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.inventory.public.erpnext import InventoryLedger, follow_deliveries
    from backend.modules.platform.operations.public import digest, remap_prior_names
    from backend.modules.sales.public import return_origin, return_writes

    preview = dry_run or is_preview_only()
    actions = []
    selected_origins, notes = [], []
    if deductions or withdrawals:
        if not customer or not posting_date or not source_key:
            return {"status": "review_required", "reason": "请确认退货客户、日期和来源"}
        ledger = InventoryLedger()
        try:
            for withdrawal in withdrawals:
                original = withdrawal["return_origin"]
                shipment = await ledger.erp.get("Delivery Note", original["name"])
                row = next((row for row in shipment["items"] if row["name"] == original["line"]), None)
                if row is None:
                    return {"status": "review_required", "reason": "请核对原发货行"}
                recorded = json.loads(row.get("bizhub_billing_deductions") or "{}")
                actions.extend({
                    "op": "delivery_deduction", "withdraw": True, "doctype": "Delivery Note", "name": original["name"],
                    "line": original["line"], "customer": customer, "item_code": row["item_code"], "source": source,
                    "note": withdrawal.get("note") or basis,
                } for source in sorted(set(withdrawal["sources"]) & recorded.keys()))
            grouped = defaultdict(dict)
            for item in deductions:
                try:
                    weight = Decimal(str(item["weight_g"]))
                    original_weight = item.get("original_weight_g")
                    if not weight.is_finite() or weight <= 0:
                        raise ValueError
                except (KeyError, ValueError, InvalidOperation):
                    return {"status": "review_required", "reason": "请确认扣减重量"}
                refs = {"return_origin": item.get("return_origin")}
                if refs["return_origin"]:
                    await remap_prior_names(refs, names={}, references=frozenset(refs), erp=ledger.erp)
                origins = await return_origin.read_origins(
                    ledger, customer=customer, item_codes=item.get("item_codes") or (), stock_unit=item.get("stock_unit") or "克",
                    before=posting_date, crystal_id=item.get("crystal_id"),
                    customer_shipment_no=item.get("external_crystal_id"), original_weight=original_weight,
                    reference=refs["return_origin"], physical=False,
                    po_number=item.get("po_number"), shipment_number=item.get("shipment_num"),
                )
                if len(origins) != 1:
                    return {"status": "review_required", "reason": "请核对原发货行",
                            "candidates": origins}
                origin, = origins
                selected_origins.append(origin["return_origin"])
                if weight > origin["sold_quantity"]:
                    return {"status": "review_required", "reason": "扣减重量超过原发重量"}
                notes.extend(origin["reference_notes"])
                recorded = next((row for row in origin["recorded_deductions"] if row["source"] == source_key), None)
                if recorded:
                    if Decimal(str(recorded["qty"])) != weight or str(recorded["date"]) != str(posting_date):
                        return {"status": "review_required", "reason": "原已确认的扣重日期或重量不同"}
                    continue
                matches = origin["invoice_lines"]
                if len(matches) != 1:
                    return {"status": "review_required", "reason": "请核对原销售行", "candidates": matches}
                invoice, = matches
                qty = weight / Decimal(str(invoice["conversion_factor"]))
                lines = grouped[invoice["name"]]
                if invoice["line"] in lines:
                    return {"status": "review_required", "reason": "同一原销售行重复，请核对退货明细"}
                line = {"sales_invoice_item": invoice["line"], "item_code": origin["item_code"], "qty": -float(qty)}
                if item.get("confirmed_amount") is not None:
                    try:
                        amount = Decimal(str(item["confirmed_amount"]))
                        if not amount.is_finite() or amount <= 0 or amount != amount.quantize(Decimal("0.01")):
                            raise ValueError
                    except (ValueError, InvalidOperation):
                        return {"status": "review_required", "reason": "请核对记录中的扣款金额"}
                    line["confirmed_amount"] = str(amount)
                lines[invoice["line"]] = line
            for invoice, items in sorted(grouped.items()):
                lines = [items[key] for key in sorted(items)]
                # A stable identity per source and invoice makes replay a no-op.
                fingerprint = digest([customer, str(posting_date), invoice, lines], length=16)
                identity = digest(source_key, length=24)
                key = f"bizhub:sales_return:{identity}:{invoice}:{fingerprint}"
                actions.append({"op": "invoice_from", "doctype": "Sales Invoice", "ref": key, "lines": lines,
                                "doc": {"customer": customer, "return_against": invoice,
                                        "company": ledger.config.company, "posting_date": str(posting_date),
                                        "set_posting_time": 1, "update_stock": 0, "bizhub_source_key": key,
                                        "remarks": "商业扣重，按原销售单冲减应收。"}})
            # Take shipment locks in the same order as billing.
            actions.sort(key=lambda action: (action["op"] != "delivery_deduction", action.get("name", "")))
        finally:
            await ledger.close()

    async def post_credits():
        from backend.modules.platform.operations.public import call_ledger_method

        return await call_ledger_method(InventoryLedger, "bizhub_erp.ledger_apply.apply",
                                        {"actions": actions}, preview=preview, db=db)

    if physical_write is None:
        if not actions and withdrawals and not deductions:
            return {"status": "ready", "return_origins": [], "reference_notes": []}
        if not actions:
            return {"status": "review_required", "reason": "请确认逐行退货方式"}
        if defer and not preview and return_writes.collect_case_actions(actions):
            # 退货案件的待办写在同一个 ERPNext 请求里一起办（成就一起成）。
            result = {"status": "ready"}
        else:
            result = await post_credits()
        return {**result, "return_origins": selected_origins, "reference_notes": list(dict.fromkeys(notes))}

    follow = delivery_follow(basis=basis)

    async def follow_return(submitted, cancelled):
        extra = await follow(submitted, cancelled)
        extra["after"].extend(actions)
        return extra

    with follow_deliveries(follow_return):
        result = await physical_write()
    if actions and result.get("created") == 0:
        # The physical rows are already on the ledger. The same sources on
        # the credits make this branch safe for a retry of the full command.
        result["credit_result"] = await post_credits()
    return result


# ---------------------------------------------------------------- 读单出货：发货单和它开的销售单同一请求（T4 库存口子）

async def _price_no_vat_rows_from_generic(ledger: Any, doc: dict[str, Any], customer: str, items: list[dict]) -> None:
    """不开票、单价留空的发货行：这家客户没有专属价、只能取通用价时，按通用价折回未税价写进单价。

    价目表存的是最终成交价（开票价），通用价没有不开票的版本；不开票成交按 N 记（所有者 11-27“N×1.13 的 N 是未税价”，
    12-06 定不开票带未税价）。有客户专属价的留空，照 ERPNext 原生带客户价。"""
    from decimal import ROUND_HALF_UP, Decimal

    from .buyer_prices import item_price_is_valid, selling_price_list
    from .policy import settlement_policy

    rows = [row for row in items if row.get("rate") is None and row.get("price_list_rate") is None
            and int(row.get("bizhub_no_vat_invoice") or 0) and row.get("item_code")]
    if not rows:
        return
    price_list = await selling_price_list(ledger)
    if not price_list:
        return
    on = str(doc.get("posting_date") or "")
    listed = await ledger.erp.list("Item Price", fields=[
        "item_code", "uom", "price_list_rate", "customer", "valid_from", "valid_upto",
    ], filters=[
        ["price_list", "=", price_list], ["selling", "=", 1], ["item_code", "in", sorted({r["item_code"] for r in rows})],
        ["batch_no", "is", "not set"], ["packing_unit", "=", 0],
    ], live=True)
    listed = [price for price in listed if price.get("price_list_rate") is not None and (not on or item_price_is_valid(price, on))]
    stock_uoms = {item["name"]: str(item.get("stock_uom") or "") for item in await ledger.erp.list(
        "Item", fields=["name", "stock_uom"], filters=[["name", "in", sorted({r["item_code"] for r in rows})]])}
    factor = Decimal(1) + Decimal(str(settlement_policy().threshold("default_vat_rate")))
    for row in rows:
        code = row["item_code"]
        # 只认原生真会带出的客户价：ERPNext v16 get_price_list_rate_for 先按行单位（价目单位为空也算）找，
        # 行单位不是库存单位时再认库存单位的客户价（get_party_price_in_stock_uom）。单位都对不上的客户价原生不用，
        # 这里也不能当“有客户价”跳过，否则原生会带回含税通用价（#3580）。
        stock_uom = stock_uoms.get(code, "")
        row_uom = str(row.get("uom") or "") or stock_uom
        fits = {"", row_uom} | ({stock_uom} if row_uom != stock_uom else set())
        if any(price["item_code"] == code and price.get("customer") == customer
               and str(price.get("uom") or "") in fits for price in listed):
            continue   # 有适用的客户专属价：原生带客户价
        generic = {Decimal(str(price["price_list_rate"])) for price in listed
                   if price["item_code"] == code and not price.get("customer")
                   and (not row.get("uom") or not price.get("uom") or price["uom"] == row["uom"])}
        if len(generic) != 1 or factor <= 1:
            continue   # 没有或不止一个通用价：照旧留空交原生
        base, = generic
        row["rate"] = float((base / factor).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


async def _has_list_price(ledger: Any, customer: str, posting_date: Any, item_codes: set[str]) -> bool:
    """这几样货品在销售默认价目表上有没有 ERPNext 开单时会带出来的价（这家客户的价或通用价，开单日有效、大于 0）。"""
    from .buyer_prices import item_price_is_valid, selling_price_list

    price_list = await selling_price_list(ledger) or "Standard Selling"
    on = str(posting_date or "")
    listed = await ledger.erp.list("Item Price", fields=[
        "item_code", "price_list_rate", "customer", "valid_from", "valid_upto",
    ], filters=[["price_list", "=", price_list], ["selling", "=", 1], ["item_code", "in", sorted(item_codes)]], live=True)
    return any(float(price.get("price_list_rate") or 0) > 0 and price.get("customer") in (None, "", customer)
               and (not on or item_price_is_valid(price, on)) for price in listed)


def delivery_follow(*, basis: str = "", cash: Mapping[str, Mapping[str, Any]] | None = None, estimated: bool = False,
                    db: Any = None):
    """给库存写口的 ``follow_deliveries`` 用（T4 #2500）：发货单提交的同一请求里接着开销售单。

    - 作废的发货单（更正出货）：挂在它上面的销售单先作废（排在发货单作废前，ERPNext 不让作废已开票的发货单）；
      作废时 ERPNext 自己把收款摘下留作预收，这里记下来，新单开好后用付款对账挂回（收款单号不变）。
    - 新提交的发货单：按行分开票和不开票，用原生“从发货单生成”，单价照发货单行。开票组沿用 :invoice；
      不开票组固定用 :invoice:no-vat，即使只有这一组。
    - 退货发货单（``is_return``）：同一请求从它开退货销售单（数量为负，原生挂回原销售单、按原单价，冲减原单欠款）；
      已有原销售单的行才冲红，勾选沿用原销售单。
    - 现结：客户栏“现结”（``bizhub_cash_settlement``）勾了的，同一请求按现金再建收款挂上这张单；``cash``（客户名 →
      ``{"mode_of_payment", "reference_no"?}``）给了的以它为准。
    ``basis`` 只放给人看的话。``estimated``：这笔出货里有行是模型从候选挑的价或按价目表取的价（总管 11-18），
    开出的销售单标“估价”（``bizhub_estimated``）；正式价来了走 ``amend_sales_invoice``（``estimated=False``）清掉。"""

    async def follow(submitted, cancelled):
        from decimal import Decimal

        from .erpnext_ledger import Ledger, LedgerError

        before: list[dict[str, Any]] = []
        after: list[dict[str, Any]] = []
        ledger = Ledger.open()
        try:
            invoice_sources = defaultdict(set)
            replacements = defaultdict(list)
            moved: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
            for name in cancelled:
                for invoice in await ledger.erp.list("Sales Invoice", fields=["name", "customer"], filters=[
                        ["Sales Invoice Item", "delivery_note", "=", name], ["docstatus", "=", 1]]):
                    invoice_sources[invoice["name"]].add(name)
                    if any(action.get("name") == invoice["name"] for action in before):
                        continue
                    for payment in await ledger.erp.list("Payment Entry", fields=[
                            "name", "`tabPayment Entry Reference`.allocated_amount as allocated_amount"], filters=[
                            ["Payment Entry Reference", "reference_name", "=", invoice["name"]], ["docstatus", "=", 1]]):
                        moved[invoice["customer"]][payment["name"]] += float(payment.get("allocated_amount") or 0)
                    before.append({"op": "cancel", "doctype": "Sales Invoice", "name": invoice["name"]})
            # 新客户第一票发货：缺的客户在同一请求里排在发货单前面先建（和销售单、收款同一处建法），
            # 发货单、销售单都只引用建好的客户；预览、执行都是这一个请求，成就一起成，不成一起退。
            for customer in dict.fromkeys(str(entry["doc"].get("customer") or "") for entry in submitted):
                before.extend(await ledger.customer_actions(customer))
            for index, entry in enumerate(submitted):
                doc = entry["doc"]
                customer = str(doc.get("customer") or "")
                # 新客户随发货单同一次提交创建，预读时可能还没有客户档案。
                profiles = await ledger.erp.list("Customer", fields=[
                    "bizhub_cash_settlement"],
                    filters=[["name", "=", customer]])
                profile = profiles[0] if profiles else {}
                origins = entry.get("return_invoices")
                ref = f"inv{index}"
                origin = doc.get("amended_from") or (cancelled[0] if len(cancelled) == len(submitted) == 1 else None)
                items = list(doc.get("items") or ())
                if not doc.get("is_return"):
                    await _price_no_vat_rows_from_generic(ledger, doc, customer, items)
                lines = [{"dn_detail": f"${entry['ref']}.items.{row}"} for row in range(len(items))]
                if origins is not None:
                    if len(origins) != len(lines) or any(len(matches) > 1 for matches in origins):
                        raise LedgerError("原退货发货行不能唯一对应原销售行，请核对原单")
                    credit_groups = {}
                    for item, line, matches in zip(items, lines, origins, strict=True):
                        if not matches:
                            continue
                        original, = matches
                        wanted = abs(Decimal(str(item["qty"]))) / Decimal(str(original["conversion_factor"]))
                        if original["remaining_quantity"] is None or wanted > original["remaining_quantity"]:
                            raise LedgerError("原销售行可冲红余量不足或不能确认")
                        credit_groups.setdefault(original["name"], []).append(
                            {**line, "return_invoice_item": original["line"]})
                    for part, (original_invoice, credit_lines) in enumerate(sorted(credit_groups.items())):
                        replacements[origin].append(f"{ref}-return{part}")
                        after.append({"ref": f"{ref}-return{part}", "op": "invoice_from", "lines": credit_lines,
                            "doc": {"posting_date": doc.get("posting_date"), "set_posting_time": 1,
                                    "return_against": original_invoice, "update_outstanding_for_self": 0,
                                    "bizhub_source_key": f"{doc['bizhub_source_key']}:invoice" +
                                        (f":{part}" if len(credit_groups) > 1 else "")}})
                    continue
                groups = defaultdict(list)
                for item, line in zip(items, lines, strict=True):
                    groups[bool(int(item.get("bizhub_no_vat_invoice") or 0))].append((item, line))
                balances = {}
                unpriced_refs = set()
                for no_vat, rows in sorted(groups.items()):
                    # 0 元单防线（事项 #230，所有者 12-14“堵住 0 元销售单放行漏洞”）：一张非退货销售单没有一行有价、
                    # 留空的行价目表也带不出价，开出来就是 0 元、原生记成“已收”，应收凭空没了。拦下交值班台补价；
                    # 明写 0 价的行（赠样、免费，原生全额折扣）和“有一行有价、另一行价格待定”的单照旧放行。
                    open_codes = {str(item.get("item_code") or "") for item, _ in rows if item.get("rate") is None}
                    if not doc.get("is_return") and open_codes and not any(float(item.get("rate") or 0) for item, _ in rows) \
                            and not await _has_list_price(ledger, customer, doc.get("posting_date"), open_codes):
                        raise LedgerError(f"{customer} 这票出货开出的销售单一行价都没有（来源没写价，价目表也没有这家客户"
                                          "或通用价），不能记成 0 元已收：补上价再记；确是赠样、免费的写明后再记")
                    invoice_ref = f"{ref}-no-vat" if no_vat else ref
                    replacements[origin].append(invoice_ref)
                    source_key = f"{doc['bizhub_source_key']}:invoice" + (":no-vat" if no_vat else "")
                    remarks = "\n".join(dict.fromkeys(filter(None, [
                        *(item.get("bizhub_no_vat_invoice_basis") for item, _ in rows),
                    ])))
                    after.append({"ref": invoice_ref, "op": "invoice_from", "lines": [line for _, line in rows],
                                  "doc": {"posting_date": doc.get("posting_date"), "set_posting_time": 1,
                                          "payer_entity": doc.get("payer_entity") or "", "bizhub_estimated": int(estimated),
                                          **({"update_outstanding_for_self": 0} if doc.get("is_return") else {}),
                                          "bizhub_source_key": source_key,
                                          **({"bizhub_no_vat_invoice": 1} if no_vat else {}),
                                          **({"remarks": remarks} if remarks else {})}})
                    if any(item.get("rate") is None for item, _ in rows):
                        unpriced_refs.add(f"${invoice_ref}")
                    balances[f"${invoice_ref}"] = round(sum(
                        float(item.get("qty") or 0) * float(item.get("rate") or 0) for item, _ in rows), 2)
                if not balances:
                    continue
                for payment, amount in moved.pop(customer, {}).items():
                    allocations = []
                    for invoice_ref, balance in balances.items():
                        applied = round(min(amount, balance), 2)
                        if applied > 0:
                            allocations.append({"reference_doctype": "Sales Invoice", "reference_name": invoice_ref,
                                                "allocated_amount": applied})
                            balances[invoice_ref] = round(balance - applied, 2)
                            amount = round(amount - applied, 2)
                    if allocations:
                        after.append({"op": "reconcile", "doctype": "Payment Entry", "name": payment,
                                      "allocations": allocations})
                # 现结：调用方给了名单按名单；没给就读客户栏“现结”（第 3 步 #2507，勾了的按现金同一请求建收款）；
                # 发货行单价留空靠价目表自动带价时，直接引用新销售单的实时未付额（$ref.outstanding_amount）。
                mode = dict((cash or {}).get(customer) or ({"mode_of_payment": "现金"}
                                                         if int(profile.get("bizhub_cash_settlement") or 0) else {}))
                if mode and not doc.get("is_return"):
                    cash_refs = [
                        {"reference_doctype": "Sales Invoice", "reference_name": invoice_ref,
                         "allocated_amount": f"{invoice_ref}.outstanding_amount" if invoice_ref in unpriced_refs else balance}
                        for invoice_ref, balance in balances.items()
                        if invoice_ref in unpriced_refs or balance > 0
                    ]
                    has_dynamic = any(isinstance(row["allocated_amount"], str) for row in cash_refs)
                    left = None if has_dynamic else round(sum(row["allocated_amount"] for row in cash_refs), 2)
                    if cash_refs and (has_dynamic or left > 0):
                        # 收款账户不在这里定：不写 paid_to，扩展包按付款方式取默认账户（现金进库存现金），
                        # 和页面、读单收款同一个认法。原来写死公司默认银行，现金现结记进了银行（#3924）。
                        accounts = await ledger.accounts()
                        after.append({"op": "submit", "doctype": "Payment Entry", "doc": {
                            "payment_type": "Receive", "company": ledger.config.company, "party_type": "Customer",
                            "party": customer, "posting_date": doc.get("posting_date"), "set_posting_time": 1,
                            "paid_from": accounts["receivable"], "paid_amount": left,
                            "received_amount": left, "mode_of_payment": mode.get("mode_of_payment") or None,
                            "reference_no": mode.get("reference_no") or f"{doc['bizhub_source_key']}:cash",
                            "reference_date": doc.get("posting_date"),
                            **({"custom_remarks": 1, "remarks": basis} if basis else {}),
                            "bizhub_source_key": f"{doc['bizhub_source_key']}:cash",
                            "references": cash_refs}})
            candidates = {old: {ref for source in sources for ref in replacements[source]}
                          for old, sources in invoice_sources.items()}
            for action in before:
                if action.get("op") == "cancel" and action.get("doctype") == "Sales Invoice":
                    refs = candidates[action["name"]] if not replacements[None] else set()
                    action["replacement_invoice_ref"] = next(iter(refs)) if len(refs) == 1 and all(
                        not refs.intersection(others) for old, others in candidates.items() if old != action["name"]
                    ) else None
        finally:
            await ledger.close()
        return {"before": before, "after": after}

    return follow


# ---------------------------------------------------------------- 切换后读钱：发货单行开出的销售单

async def invoiced_for_rows(ledger: Any, dn_details) -> dict[str, Any]:
    """几行发货单行（``dn_detail``）开出的有效销售单和净额：销售单上连着这几行的金额，加上指回这几行的原生退货
    （退货发货单行 → 它开出的退货销售单，金额为负）。切换后读现定价、读应收按这一个认法（发货单同一请求开的销售单
    没有老身份）。返回 ``{"invoices": [单号…], "amount": Decimal | None}``，没有行时 amount 是 None。"""

    from decimal import Decimal

    names = sorted({str(name) for name in dn_details if name})
    if not names:
        return {"invoices": [], "amount": None, "gross": None}
    item = "`tabSales Invoice Item`"
    fields = ["name", f"{item}.name as detail_name", f"{item}.amount as amount"]
    sold = await ledger.erp.list("Sales Invoice", fields=fields, filters=[
        ["Sales Invoice Item", "dn_detail", "in", names], ["docstatus", "=", 1], ["is_return", "=", 0]])
    if not sold:
        return {"invoices": [], "amount": Decimal(0), "gross": Decimal(0), "invoice_lines": set()}
    back = await ledger.erp.list("Delivery Note", fields=["`tabDelivery Note Item`.name as row"], filters=[
        ["Delivery Note Item", "dn_detail", "in", names], ["docstatus", "=", 1], ["is_return", "=", 1]])
    rows = sorted({str(row["row"]) for row in back if row.get("row")})
    invoice_names = sorted({row["name"] for row in sold})
    invoice_lines = {row["detail_name"] for row in sold}
    credit_filters = [["docstatus", "=", 1], ["is_return", "=", 1], ["return_against", "in", invoice_names]]
    returned = await ledger.erp.list("Sales Invoice", fields=fields, filters=[
        *credit_filters, ["Sales Invoice Item", "dn_detail", "in", rows]]) if rows else []
    direct = await ledger.erp.list("Sales Invoice", fields=fields, filters=[
        *credit_filters, ["Sales Invoice Item", "sales_invoice_item", "in", sorted(invoice_lines)]])
    credits = {row["detail_name"]: row for row in [*returned, *direct]}
    gross = sum((Decimal(str(row.get("amount") or 0)) for row in sold), Decimal(0))
    amount = gross + sum((Decimal(str(row.get("amount") or 0)) for row in credits.values()), Decimal(0))
    return {"invoices": invoice_names, "amount": amount, "gross": gross, "invoice_lines": invoice_lines}


# ---------------------------------------------------------------- 读单改价、补价：只改销售单（总管 11-18）

async def reprice_shipment(db: Any, document_id: int, *, basis: str = "") -> list[dict[str, Any]]:
    """旧 SQLite 单据改价联动已封存停用，返回空列表（改价请直接走 ERPNext 销售单修订入口）。"""
    _ = (db, document_id, basis)
    return []
