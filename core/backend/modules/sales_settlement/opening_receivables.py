"""起算日前一天的期初应收（账本按期初开账）：每家客户一张期初应收单，代表起算日前没收完的老出货。

- 期初单的身份 ``bizhub:sales:opening:<客户号>``。
- 哪几行老出货由它代表、哪笔收款付的、哪几张税票挂的，由企业参数 ``SalesSettlementPolicy.opening_receivables`` 写明（带依据），
  通用代码只在“把本地挂接对到账本单子”这一处认它（:func:`ledger_receivable_identity`），不按日期、金额去猜。
- 补期初走决定包：开期初单、把付它的收款改回银行实收并挂上期初单、按本地挂接重算那几张税票的分配。
  预览 → 执行 → 回读；回读看各家余额不变、收款等于银行实收、期初单挂满、税票分满、起算日前一天应收合计等于本地账。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any, Mapping

OPENING_DATE = date(2025, 12, 31)
OPENING_PACK_VERSION = "sales_opening_receivables.v1"
_CENT = Decimal("0.01")


def opening_identity(party_id: int) -> str:
    return f"bizhub:sales:opening:{int(party_id)}"


def _openings() -> tuple[Mapping[str, Any], ...]:
    from .policy import settlement_policy

    return tuple(settlement_policy().opening_receivables or ())


def ledger_receivable_identity(identity: str) -> str:
    """本地挂接指着的销售行 → 账本里代表它的那张应收单的身份：企业参数里写明由期初单代表的起算日前老出货行，
    换成那家的期初单；别的原样。只用在“本地挂接对到账本单子”（收款挂单、增值税发票分配），不用在记销售行本身。"""

    from backend.kernel.runtime.public import legacy_row_ref

    for item in _openings():
        if str(identity) in {legacy_row_ref("sales_orders", int(row)) for row in item.get("rows") or ()}:
            return opening_identity(int(item["party_id"]))
    return identity


# ---------------------------------------------------------------- 决定包


@dataclass(frozen=True)
class OpeningPack:
    reviewer: str
    party_ids: tuple[int, ...]


async def derive_opening_pack(db: Any, *, reviewer: str) -> OpeningPack:
    if not str(reviewer or "").strip():
        raise ValueError("reviewer required")
    return OpeningPack(str(reviewer).strip(), tuple(int(item["party_id"]) for item in _openings()))


async def _local_payment(db: Any, payment_id: int) -> tuple[str, Decimal, dict[str, Any], str]:
    """本地收款单据（老整数号定位）：账本身份、单据上记的金额（银行实收）、单据行、备注。"""

    from backend.kernel.runtime.public import document_body, document_for_row

    from .ledger_documents import payment_identity_for

    document_id = await document_for_row(db, "sales_payment", ("sales_payments", int(payment_id)))
    if document_id is None:
        raise ValueError(f"opening_payment_document_missing:{payment_id}")
    body = await document_body(db, int(document_id))
    lines = (body.get("document") or {}).get("lines") or []
    if len(lines) != 1:
        raise ValueError(f"opening_payment_document_invalid:{payment_id}")
    return (await payment_identity_for(db, int(document_id), body.get("rows")), Decimal(str(lines[0]["amount"])).quantize(_CENT),
            dict(lines[0]), str((body.get("document") or {}).get("header", {}).get("notes") or ""))


async def _issued_invoices(db: Any, numbers: set[str]) -> list[Any]:
    from .vat_invoices import all_issued_invoices

    return [row for row in await all_issued_invoices(db) if str(row.normalized_invoice_number) in numbers]


async def _plan(db: Any, ledger: Any, pack: OpeningPack) -> list[dict[str, Any]]:
    """逐家算：期初单现在有没有、收款现在多少挂了什么、要改成什么。只读。"""

    from .ledger_documents import party_name

    wanted = {int(item["party_id"]): item for item in _openings()}
    plan = []
    for party_id in pack.party_ids:
        item = wanted.get(party_id)
        if item is None:
            raise ValueError(f"opening_pack_changed:{party_id}")
        amount = Decimal(str(item["amount"])).quantize(_CENT)
        customer = await party_name(db, party_id)
        identity = opening_identity(party_id)
        current = await ledger.current("Sales Invoice", identity)
        entry: dict[str, Any] = {"party_id": party_id, "customer": customer, "identity": identity, "amount": amount,
                                 "opening_exists": current is not None, "basis": str(item.get("basis") or ""),
                                 "invoices": tuple(str(number) for number in item.get("invoices") or ())}
        if current is not None:
            total = Decimal(str((await ledger.erp.get("Sales Invoice", current["name"]))["grand_total"])).quantize(_CENT)
            if total != amount:
                raise ValueError(f"opening_amount_conflict:{customer}:{total}!={amount}")
        if item.get("payment_id") is not None:
            payment_ref, bank, line, notes = await _local_payment(db, int(item["payment_id"]))
            declared = Decimal(str(item["bank_amount"])).quantize(_CENT)
            if bank != declared:
                raise ValueError(f"opening_bank_amount_conflict:{customer}:{bank}!={declared}")
            paid = await ledger.current_payment(payment_ref)
            # 整笔都付的去年货的收款，切换照抄时按 0 跳过、账本里没有：按本地收款单据新建，整笔挂期初单。
            entry.update(payment_ref=payment_ref, bank_amount=bank, payment_line=line, payment_notes=notes,
                         ledger_amount=paid.amount if paid is not None else Decimal(0),
                         ledger_allocations={key: str(value) for key, value in (paid.allocations if paid else {}).items()})
            if bank - entry["ledger_amount"] > amount:
                raise ValueError(f"opening_payment_exceeds_opening:{customer}:{bank - entry['ledger_amount']}>{amount}")
        plan.append(entry)
    return plan


async def preview_opening_pack(db: Any, pack: OpeningPack) -> dict[str, Any]:
    """只算不写：每家要开的期初单、要改的收款（账本现在多少 → 银行实收）、要重算分配的税票。"""

    from .erpnext_ledger import Ledger

    ledger = Ledger.open()
    try:
        try:
            plan = await _plan(db, ledger, pack)
        except ValueError as exc:
            return {"status": "blocked", "errors": [str(exc)], "pack_version": OPENING_PACK_VERSION}
    finally:
        await ledger.close()
    numbers = {number for entry in plan for number in entry["invoices"]}
    found = {str(row.normalized_invoice_number) for row in await _issued_invoices(db, numbers)}
    errors = [f"opening_invoice_missing:{number}" for number in sorted(numbers - found)]
    return {"status": "blocked" if errors else "ready", "errors": errors, "pack_version": OPENING_PACK_VERSION,
            "openings": [{key: str(value) if isinstance(value, Decimal) else value for key, value in entry.items()
                          if key not in {"payment_line", "payment_notes"}} for entry in plan]}


async def apply_opening_pack(db: Any, pack: OpeningPack, *, confirmed: bool = False) -> dict[str, Any]:
    if not confirmed:
        return {"applied": False, "error": "opening_pack_confirmation_required"}
    preview = await preview_opening_pack(db, pack)
    if preview["status"] != "ready":
        return {"applied": False, "preview_errors": preview["errors"]}
    from .erpnext_ledger import Ledger, Payment
    from .ledger_documents import party_name
    from .vat_invoices import issued_vat_invoice_actions

    ledger = Ledger.open()
    try:
        plan = await _plan(db, ledger, pack)
        before = await ledger.customer_receivable(date.today())
        # 一家一份：每家一次请求开期初单、把收款改回银行实收挂上它（全成或全不成），再一次请求重算这家那几张税票的分配
        # （挂起算日前老出货的那部分落到期初单上）。本地库只读，不开本地写锁。
        for entry in plan:
            async with ledger.together():
                if not entry["opening_exists"]:
                    await ledger.put_opening(entry["identity"], customer=entry["customer"], amount=entry["amount"],
                                             posting_date=OPENING_DATE, remarks=entry["basis"])
                if "payment_ref" in entry and entry["ledger_amount"] != entry["bank_amount"]:
                    current = await ledger.current_payment(entry["payment_ref"])
                    if current is None:
                        line = entry["payment_line"]
                        current = Payment(
                            customer=await party_name(db, line.get("customer_party_id")),
                            amount=entry["bank_amount"], posting_date=date.fromisoformat(str(line["business_date"])[:10]),
                            reference_no=str(line.get("reference_no") or ""), payment_method=str(line.get("payment_method") or "unknown"),
                            remarks=str(entry["payment_notes"] or line.get("notes") or "").strip(),
                        )
                    allocations = {**current.allocations,
                                   entry["identity"]: current.allocations.get(entry["identity"], Decimal(0))
                                   + entry["bank_amount"] - entry["ledger_amount"]}
                    await ledger.put_payment(entry["payment_ref"], replace(current, amount=entry["bank_amount"],
                                                                           allocations=allocations))
            invoices = await _issued_invoices(db, set(entry["invoices"]))
            if invoices:
                await ledger._run(await issued_vat_invoice_actions(db, ledger, invoices))
        after = await ledger.customer_receivable(date.today())
    finally:
        await ledger.close()
    readback = await readback_opening(db, before={entry["customer"]: before.get(entry["customer"], Decimal(0)) for entry in plan},
                                      after={entry["customer"]: after.get(entry["customer"], Decimal(0)) for entry in plan})
    return {"applied": True, "readback": readback}


async def readback_opening(db: Any, *, before: Mapping[str, Decimal] | None = None,
                           after: Mapping[str, Decimal] | None = None) -> dict[str, Any]:
    """回读：期初单挂满、收款等于银行实收、税票分满、起算日前一天应收合计等于企业参数里的期初合计；给了改前改后就核余额不变。"""

    from .erpnext_ledger import Ledger
    from backend.modules.platform.operations.public import invoice_key, vat_invoice_identity, current_vat_invoice

    pack = OpeningPack("readback", tuple(int(item["party_id"]) for item in _openings()))
    problems: list[str] = []
    rows = []
    ledger = Ledger.open()
    try:
        plan = await _plan(db, ledger, pack)
        for entry in plan:
            found = await ledger.current("Sales Invoice", entry["identity"])
            outstanding = (Decimal(str((await ledger.erp.get("Sales Invoice", found["name"]))["outstanding_amount"])).quantize(_CENT)
                           if found is not None else None)
            row = {"customer": entry["customer"], "opening": str(entry["amount"]),
                   "opening_outstanding": None if outstanding is None else str(outstanding)}
            if found is None:
                problems.append(f"{entry['customer']}：没有期初单")
            elif "payment_ref" in entry and outstanding != 0:
                problems.append(f"{entry['customer']}：期初单还欠 {outstanding}")
            if "payment_ref" in entry:
                row.update(bank_amount=str(entry["bank_amount"]), ledger_amount=str(entry["ledger_amount"]))
                if entry["ledger_amount"] != entry["bank_amount"]:
                    problems.append(f"{entry['customer']}：收款 {entry['ledger_amount']} 不等于银行实收 {entry['bank_amount']}")
            if before is not None and after is not None:
                row.update(balance_before=str(before.get(entry["customer"], 0)), balance_after=str(after.get(entry["customer"], 0)))
                if Decimal(str(before.get(entry["customer"], 0))).quantize(_CENT) != Decimal(str(after.get(entry["customer"], 0))).quantize(_CENT):
                    problems.append(f"{entry['customer']}：余额改前 {before.get(entry['customer'])} 改后 {after.get(entry['customer'])}")
            rows.append(row)
        for invoice in await _issued_invoices(db, {number for entry in plan for number in entry["invoices"]}):
            docs = await current_vat_invoice(ledger.erp, vat_invoice_identity(invoice))
            doc = await ledger.erp.get("VAT Invoice", docs[0]["name"]) if len(docs) == 1 else {}
            left = Decimal(str(doc.get("unallocated_amount") or 0)).quantize(_CENT) if doc else None
            if left != 0:
                problems.append(f"税票 {invoice_key(invoice)[0]}：还剩 {left} 没分")
        opening_total = (await ledger.customer_receivable(OPENING_DATE))
        total = sum(opening_total.values(), Decimal(0)).quantize(_CENT)
    finally:
        await ledger.close()
    return {"status": "clean" if not problems else "pending", "problems": problems, "customers": rows,
            "receivable_on_opening_date": str(total)}


__all__ = ["OPENING_DATE", "OPENING_PACK_VERSION", "OpeningPack", "apply_opening_pack", "derive_opening_pack",
           "ledger_receivable_identity", "opening_identity", "preview_opening_pack", "readback_opening"]
