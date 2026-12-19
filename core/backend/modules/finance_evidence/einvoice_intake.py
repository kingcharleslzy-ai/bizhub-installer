"""数电票收件预览、补载体与票账配对状态（三方合议 6.1、6.4“流水及税票”）。本人账本会话，只读为主。

为什么这样分：商业发票（Sales/Purchase Invoice）形成应收应付；税票是独立档案（扩展包 VAT Invoice），
按 VAT Invoice Allocation 逐单分配。所以“应收 39”和“未分配税票 0”可以同时成立，两边分别核、分别展示。
- 记税票只由原负责方写：销项交销售结算、进项交采购结算（``put_vat_invoice``，一个事实一个写入点）。
  这里只给出票面事实、红票原票和候选单据，唯一精确匹配也只预选，须本人确认。
- 同一张票已在账上：几份载体只补成私有附件，不再入账；金额不一致进待审，不覆盖已记的票。
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from typing import Any

from backend.modules.platform.operations.public import Carrier, Ticket, face_dict, group_tickets, read_carrier

DIRECTION_TEXT = {"issued": "销项", "received": "进项"}
INVOICE_DOCTYPE = {"issued": "Sales Invoice", "received": "Purchase Invoice"}
PARTY = {"issued": ("Customer", "customer"), "received": ("Supplier", "supplier")}
OWNER = {"issued": "sales_settlement", "received": "procurement_settlement"}
_CENT = Decimal("0.01")
_MAX_CANDIDATES = 20


def _money(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(_CENT)


async def _list(erp, doctype: str, fields: list[str], filters: list) -> list[dict]:
    """本人会话直接问账本（live），不走进程共享的只读副本，免得不同权限的人互相命中缓存。"""
    return await erp.list(doctype, fields=fields, filters=filters, live=True)


async def _allocated(erp, doctype: str) -> dict[str, Decimal]:
    """各张发票已分到的税票额：和扩展包写口同一口径，算全部已提交税票的分配行（票面“已作废”但仍留着的分配也占额度）。"""
    rows = await _list(erp, "VAT Invoice", ["name", "invoice_status",
                                            "`tabVAT Invoice Allocation`.reference_doctype as reference_doctype",
                                            "`tabVAT Invoice Allocation`.reference_name as reference_name",
                                            "`tabVAT Invoice Allocation`.allocated_amount as allocated_amount"],
                       [["docstatus", "=", 1]])
    out: dict[str, Decimal] = {}
    for row in rows:
        if row.get("reference_doctype") == doctype and row.get("reference_name"):
            out[row["reference_name"]] = out.get(row["reference_name"], Decimal(0)) + _money(row.get("allocated_amount"))
    return out


async def _needs_ticket_filters(erp, doctype: str, company: str) -> list:
    """要开票的发票范围，和扩展包按先后挂票同一口径：不含期初单；有“不开发票”栏的排除勾了的；
    只看本位币发票（税票按人民币开，外币单原币额不能直接减税票分配额）。"""
    base = (await _list(erp, "Company", ["default_currency"], [["name", "=", company]]) or [{}])[0].get("default_currency")
    filters = [["company", "=", company], ["docstatus", "=", 1], ["is_opening", "!=", "Yes"], ["currency", "=", base]]
    meta = await erp.doctype_meta(doctype)
    if any(field.get("fieldname") == "bizhub_no_vat_invoice" for field in meta.get("fields") or []):
        filters.append(["bizhub_no_vat_invoice", "=", 0])
    return filters


async def own_identity(erp, company: str) -> tuple[str, str]:
    rows = await _list(erp, "Company", ["name", "tax_id", "company_name", "default_currency"], [["name", "=", company]])
    if not rows or not str(rows[0].get("tax_id") or "").strip():
        raise ValueError("本公司还没登记税号，先在公司主体里补税号再收票")
    return str(rows[0]["tax_id"]).strip().upper(), str(rows[0].get("company_name") or company)


async def _recorded(erp, company: str, direction: str, number: str) -> list[dict]:
    return await _list(erp, "VAT Invoice", ["name", "invoice_no", "posting_date", "net_total", "tax_amount",
                                             "grand_total", "unallocated_amount", "party", "party_tax_id",
                                             "invoice_status"],
                       [["company", "=", company], ["direction", "=", DIRECTION_TEXT[direction]],
                        ["invoice_no", "=", number], ["docstatus", "=", 1]])


async def _candidates(erp, company: str, direction: str, counterparty_tax_id: str, total: Decimal) -> dict:
    """对方按税号认往来方；列该方要开票、本位币、正负与票面一致、还没配满税票的发票，剩余等于票额且唯一的才预选。"""
    party_type, field = PARTY[direction]
    parties = [row["name"] for row in await _list(erp, party_type, ["name"], [["tax_id", "=", counterparty_tax_id]])]
    if len(parties) != 1:
        return {"party": None, "parties": parties, "candidates": [], "preselected": None,
                "reason": "对方税号在往来方里找不到" if not parties else "同一税号对应几家往来方，请本人选"}
    doctype = INVOICE_DOCTYPE[direction]
    filters = await _needs_ticket_filters(erp, doctype, company)
    invoices = await _list(erp, doctype, ["name", "posting_date", "grand_total", "is_return", "currency"],
                           [*filters, [field, "=", parties[0]]])
    allocated = await _allocated(erp, doctype)
    rows = []
    for row in invoices:
        left = _money(row.get("grand_total")) - allocated.get(row["name"], Decimal(0))
        if left and (left > 0) == (total > 0):
            rows.append({"name": row["name"], "posting_date": str(row.get("posting_date") or "")[:10],
                         "grand_total": str(_money(row.get("grand_total"))), "unmatched": str(left)})
    rows.sort(key=lambda row: (row["posting_date"], row["name"]))
    exact = [row["name"] for row in rows if Decimal(row["unmatched"]) == total]
    return {"party": parties[0], "parties": parties, "candidates": rows[:_MAX_CANDIDATES],
            "preselected": exact[0] if len(exact) == 1 else None,
            "reason": "唯一精确匹配，仅预选，须本人确认后分配" if len(exact) == 1 else "没有唯一精确匹配，请本人选单据和金额"}


def _owner_facts(ticket: Ticket, own_name: str) -> dict:
    face = ticket.face
    return {"invoice_number": face.number, "invoice_date": face.date, "direction": ticket.direction,
            "own_company_name": own_name, "seller_name": face.seller_name, "seller_tax_id": face.seller_tax_id,
            "buyer_name": face.buyer_name, "buyer_tax_id": face.buyer_tax_id, "net_total": str(face.net),
            "tax_amount": str(face.tax), "grand_total": str(face.total), "invoice_type": face.invoice_type,
            "original_number": face.original_number}


async def intake_preview(erp, *, company: str, files: list[tuple[str, bytes]]) -> dict:
    """读一批原件：按票归并、核账上现状、红票找原票、列候选。全程只读。"""
    own_tax_id, own_name = await own_identity(erp, company)
    carriers = [read_carrier(name, content) for name, content in files]
    tickets, leftovers, duplicates = group_tickets(carriers, own_tax_id)
    out = []
    for ticket in tickets:
        entry = {"number": ticket.number, "direction": ticket.direction, "status": ticket.status,
                 "reason": ticket.reason, "face": face_dict(ticket.face),
                 "carriers": [carrier.summary() for carrier in ticket.carriers]}
        if ticket.status == "ready":
            entry.update(await _ledger_state(erp, company, ticket, own_name))
        out.append(entry)
    return {"company": company, "tickets": out, "needs_supplement": [c.summary() for c in leftovers],
            "duplicate_files": [c.summary() for c in duplicates],
            "verified": False, "note": "未做验签，扫码结果不作官方验真"}


_SPENT = {"已作废", "已红冲-全额"}


async def _same_party(erp, row: dict, direction: str, counterparty: str) -> bool:
    """账上这张票的对方是不是收到的票上那家：有税号比税号；没写税号就按税号认往来方再比，认不出不算一致。"""
    recorded = str(row.get("party_tax_id") or "").strip().upper()
    if recorded:
        return recorded == counterparty
    party_type, _ = PARTY[direction]
    parties = [p["name"] for p in await _list(erp, party_type, ["name"], [["tax_id", "=", counterparty]])]
    return bool(row.get("party")) and parties == [row.get("party")]


async def _same_ticket(erp, row: dict, face, direction: str, counterparty: str) -> bool:
    """账上这张和收到的是同一张票：日期、对方、未税、税额、价税合计逐项一致。"""
    return (str(row.get("posting_date") or "")[:10] == face.date
            and (_money(row.get("net_total")), _money(row.get("tax_amount")), _money(row.get("grand_total")))
            == (face.net, face.tax, face.total)
            and await _same_party(erp, row, direction, counterparty))


async def _ledger_state(erp, company: str, ticket: Ticket, own_name: str) -> dict:
    face = ticket.face
    counterparty = face.buyer_tax_id if ticket.direction == "issued" else face.seller_tax_id
    recorded = await _recorded(erp, company, ticket.direction, face.number)
    if len(recorded) > 1:
        return {"status": "ledger_conflict", "reason": "账上同号有几张有效税票，请会计核", "vat_invoices":
                [row["name"] for row in recorded]}
    if recorded:
        row = recorded[0]
        same = await _same_ticket(erp, row, face, ticket.direction, counterparty)
        return {"status": "recorded" if same else "ledger_conflict", "vat_invoice": row["name"],
                "reason": "已在账上，只补载体，不重复入账" if same else "与账上已记的日期、对方或金额不一致，进待审，不覆盖已记的票"}
    state: dict[str, Any] = {"status": "to_record", "owner": OWNER[ticket.direction],
                             "facts": _owner_facts(ticket, own_name),
                             "reason": f"交{'销售' if ticket.direction == 'issued' else '采购'}结算负责方记税票"}
    if face.is_red:
        if not face.original_number:
            return {**state, "status": "original_missing", "reason": "红票没有写原蓝票号，请补原票"}
        original = await _recorded(erp, company, ticket.direction, face.original_number)
        if len(original) != 1:
            return {**state, "status": "original_missing", "reason": "红票冲的原蓝票不在账上，先记原票"}
        blue = original[0]
        if (_money(blue.get("grand_total")) <= 0 or blue.get("invoice_status") in _SPENT
                or not await _same_party(erp, blue, ticket.direction, counterparty)
                or -face.total > _money(blue.get("grand_total"))):
            return {**state, "status": "original_mismatch",
                    "reason": "红票写的原票不是同一对方的有效蓝票，或红冲额超过原票，请会计核"}
        state["return_against"] = blue["name"]
    state["allocation"] = await _candidates(erp, company, ticket.direction, counterparty, face.total)
    return state


def _md5(content: bytes) -> str:
    return hashlib.md5(content, usedforsecurity=False).hexdigest()


async def attach_carriers_apply(erp, *, vat_invoice: str, files: list[tuple[str, bytes]]) -> dict:
    """已记税票补载体：同内容（Frappe File 的 content_hash）已挂的跳过，只挂缺的，私有附件。"""
    existing = {row.get("content_hash") for row in await _list(
        erp, "File", ["name", "content_hash"], [["attached_to_doctype", "=", "VAT Invoice"],
                                                ["attached_to_name", "=", vat_invoice]])}
    attached, skipped = [], []
    for name, content in files:
        digest = _md5(content)
        if digest in existing:
            skipped.append(name)
            continue
        await erp.upload_private_file("VAT Invoice", vat_invoice, name, content)
        existing.add(digest)
        attached.append(name)
    return {"vat_invoice": vat_invoice, "attached": attached, "already_attached": skipped}


async def tax_match_status(erp, *, company: str, direction: str) -> dict:
    """票账配对三类：有票无账（有效税票还有未分配额）、有账未配票（要开票的发票还差税票）、已全额分配。
    应收应付余额按往来科目币种分别合计，不与税票互相推断。本人权限直读。"""
    if direction not in DIRECTION_TEXT:
        raise ValueError("方向只认 issued 或 received")
    doctype = INVOICE_DOCTYPE[direction]
    vats = await _list(erp, "VAT Invoice", ["name", "invoice_no", "grand_total", "unallocated_amount", "invoice_status"],
                       [["company", "=", company], ["direction", "=", DIRECTION_TEXT[direction]], ["docstatus", "=", 1]])
    needs = await _list(erp, doctype, ["name", "grand_total", "currency"],
                        await _needs_ticket_filters(erp, doctype, company))
    balances = await _list(erp, doctype, ["name", "outstanding_amount", "party_account_currency"],
                           [["company", "=", company], ["docstatus", "=", 1]])
    allocated = await _allocated(erp, doctype)
    ticket_only = [{"vat_invoice": row["name"], "invoice_no": row["invoice_no"],
                    "unallocated": str(_money(row.get("unallocated_amount")))}
                   for row in vats if _money(row.get("unallocated_amount")) and row.get("invoice_status") != "已作废"]
    invoice_only, matched = [], 0
    for row in needs:
        left = _money(row.get("grand_total")) - allocated.get(row["name"], Decimal(0))
        if left:
            invoice_only.append({"invoice": row["name"], "currency": row.get("currency"), "unmatched": str(left)})
        else:
            matched += 1
    outstanding: dict[str, Decimal] = {}
    for row in balances:
        key = str(row.get("party_account_currency") or "")
        outstanding[key] = outstanding.get(key, Decimal(0)) + _money(row.get("outstanding_amount"))
    unmatched: dict[str, Decimal] = {}
    for row in invoice_only:
        unmatched[str(row["currency"] or "")] = unmatched.get(str(row["currency"] or ""), Decimal(0)) + Decimal(row["unmatched"])
    return {"direction": direction, "ticket_without_invoice": ticket_only, "invoice_without_ticket": invoice_only,
            "fully_allocated_invoices": matched,
            "unallocated_ticket_total": str(sum((Decimal(r["unallocated"]) for r in ticket_only), Decimal(0))),
            "unmatched_invoice_total_by_currency": {k: str(v) for k, v in unmatched.items()},
            "party_outstanding_by_currency": {k: str(v) for k, v in outstanding.items()}}


__all__ = ["Carrier", "attach_carriers_apply", "intake_preview", "own_identity", "tax_match_status"]
