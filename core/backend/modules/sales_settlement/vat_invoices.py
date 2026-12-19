"""销项增值税发票：这张票分到了哪几张销售单、各分多少（销售结算负责方算，ERPNext 单据 ``VAT Invoice`` 的唯一写方）。

分配从现成的决定来，不另立规则：
- 按发货确认的客户：开票单据（``sales_invoice``）和挂接单据（``sales_invoice_allocation``）里的“销售行 ↔ 税票、分多少”，
  销售行在账本里当前有效的那张销售单就是分到的单；
- 按开票确认应收的客户：按这张票记的那张销售单整张分给它——开票单据入账时记下的账本行，
  或切换前照抄的老单（身份是本地税票号）。
销售行在账本里没有销售单的不写分配行。其中起算日（期初日）及以前的老出货那部分，已用一次性决定包
写进增值税发票表头“起算日前已分（销售不在 ERPNext）”成定值；那是 ERPNext 里的历史数，
平常写增值税发票原样保留，不再按本地重算（总管 11-18 停掉两本账）。别的（开票确认客户的出货行）留本地可查。
票头取本地税票；没进税票归档、只在开票单据里人工确认的票，票头取开票单据。
单头和“比现状、出动作”用税票负责方的共用函数（``platform.operations`` 的增值税发票账本口径）。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable, Mapping


def _facts_from_view(view: Any) -> Any:
    from backend.modules.platform.operations.public import InvoiceFacts

    total = Decimal(str(view.total_amount))
    rate = Decimal(str(getattr(view, "tax_rate", 0) or 0))
    net = (total / (1 + rate)).quantize(Decimal("0.01")) if rate else total
    return InvoiceFacts(direction="issued", own_company_tax_id=str(view.issuer_tax_id or ""),
                        own_company_legal_name=str(view.issuer_legal_name or ""),
                        normalized_invoice_number=str(view.normalized_invoice_number or ""),
                        invoice_number=str(view.invoice_number or ""), invoice_date=view.invoice_date, total_amount=total,
                        amount_without_tax=net, tax_amount=total - net, buyer_legal_name=str(view.customer_legal_name or ""),
                        buyer_tax_id=str(view.customer_tax_id or ""), seller_legal_name=str(view.issuer_legal_name or ""),
                        seller_tax_id=str(view.issuer_tax_id or ""))


async def all_issued_invoices(db: Any) -> list[Any]:
    """旧 SQLite 销项税票表已封存停用，返回空列表（现行销项票走 ERPNext VAT Invoice）。"""
    _ = db
    return []


async def issued_vat_faces(party_names: Iterable[str]) -> list[dict[str, Any]]:
    """这几家客户（票面购方全称）在 ERPNext 的有效销项增值税发票和逐行票面（读 ERPNext，不读老税票表）：
    ``[{name, invoice_number, invoice_date, source_file_name, lines:[{printed_item_name, item_code, weight_g,
    line_net_amount, line_tax_amount}]}]``，按开票日、单号排。红字票的票面行本来记成负数，原样给。
    ``source_file_name`` 是挂在这张票上的发票原件名（没有就空）。"""
    from .erpnext_ledger import Ledger

    names = sorted({str(name) for name in party_names if str(name or "").strip()})
    if not names:
        return []
    child = "`tabVAT Invoice Face Line`"
    ledger = Ledger.open()
    try:
        rows = await ledger.erp.list("VAT Invoice", fields=[
            "name", "invoice_no", "posting_date", *(f"{child}.{field} as {field}" for field in (
                "printed_item_name", "item_code", "weight_g", "line_net_amount", "line_tax_amount", "idx"))],
            filters=[["docstatus", "=", 1], ["direction", "=", "销项"], ["party_name", "in", names]],
            order_by="posting_date asc, name asc")
        files = await ledger.erp.list("File", fields=["file_name", "attached_to_name"], filters=[
            ["attached_to_doctype", "=", "VAT Invoice"], ["attached_to_name", "in", sorted({row["name"] for row in rows})]],
            order_by="creation asc") if rows else []
    finally:
        await ledger.close()
    pdfs: dict[str, str] = {}
    for row in files:
        if str(row.get("file_name") or "").casefold().endswith(".pdf"):
            pdfs.setdefault(row["attached_to_name"], row["file_name"])
    faces: dict[str, dict[str, Any]] = {}
    for row in rows:
        face = faces.setdefault(row["name"], {"name": row["name"], "invoice_number": str(row.get("invoice_no") or ""),
                                              "invoice_date": str(row.get("posting_date") or "")[:10],
                                              "source_file_name": pdfs.get(row["name"], ""), "lines": []})
        if row.get("printed_item_name") is not None or row.get("item_code"):
            face["lines"].append({field: row.get(field) for field in (
                "printed_item_name", "item_code", "weight_g", "line_net_amount", "line_tax_amount", "idx")})
    for face in faces.values():
        face["lines"].sort(key=lambda line: int(line.get("idx") or 0))
    return list(faces.values())


async def issued_vat_invoice_actions(db: Any, ledger: Any, invoices: Iterable[Any], *,
                                     pairs: Mapping[tuple[str, str], Decimal] | None = None,
                                     own: Mapping[tuple[str, str], Iterable[str]] | None = None,
                                     documents: Mapping[str, tuple[tuple[str, str], int]] | None = None) -> list[dict[str, Any]]:
    """给这几张销项票算出增值税发票的写入动作（现状一样的不出动作）。

    ``pairs``：本次正在记的挂接（销售行身份, 开票单据引用）→ 分多少；不给就读已生效的挂接决定。
    ``own``：（票号, 我方主体）→ 这次刚按这张票记的销售单身份（开票单据的入账结果还没存进单据时由入账那一步给）。
    ``documents``：开票单据引用 → （票号, 我方主体）, 客户 —— 这次正在改的开票单据（新版本还没存进单据时由开票负责方给）。
    """
    from backend.modules.platform.operations.public import vat_invoice_actions

    actions: list[dict[str, Any]] = []
    for plan in await _issued_plans(db, ledger, invoices, pairs=pairs, own=own, documents=documents):
        # 起算日前已分：照账本上现有的定值（不给就保留）。
        actions += await vat_invoice_actions(ledger.erp, plan["invoice"], company=ledger.config.company,
                                             allocations=plan["allocations"], party=plan["party"])
    return actions


async def _issued_plans(db: Any, ledger: Any, invoices: Iterable[Any], *,
                        pairs: Mapping[tuple[str, str], Decimal] | None = None,
                        own: Mapping[tuple[str, str], Iterable[str]] | None = None,
                        documents: Mapping[str, tuple[tuple[str, str], int]] | None = None) -> list[dict[str, Any]]:
    """每张销项票：分到 ERPNext 哪几张销售单、往来方。"""
    from backend.kernel.runtime.public import legacy_row_ref
    from backend.modules.platform.operations.public import invoice_key, signed_amount

    from .ledger_documents import (allocation_index, invoice_document_view, ledger_entries,
                                   party_name, snapshot_documents)

    wanted = {invoice_key(row): row for row in invoices if str(row.direction) == "issued"}
    if not wanted:
        return []
    refs: dict[str, tuple[str, str]] = {}
    own_ledger: dict[tuple[str, str], list[str]] = {}
    parties: dict[tuple[str, str], int] = {}
    for head, body in await snapshot_documents(db, "sales_invoice"):
        document = body.get("document") or {}
        line = (document.get("lines") or [{}])[0]
        header = document.get("header") or {}
        key = (str(line.get("normalized_invoice_number") or ""),
               str(header.get("issuer_legal_name") or line.get("issuer_legal_name") or "").strip())
        if key not in wanted:
            continue
        view = await invoice_document_view(db, head.id, read_ledger=False)
        refs[view.invoice_ref] = key
        parties[key] = int(view.customer_party_id)
        own_ledger.setdefault(key, []).extend(
            entry[3] for entry in ledger_entries(body.get("rows")) if entry[0] == "Sales Invoice")
    for ref, (key, party_id) in (documents or {}).items():
        if key in wanted:
            refs[ref] = key
            parties[key] = int(party_id)
    if pairs is None:
        pairs = {}
        for _head, _body, line, target, other in (await allocation_index(db, "invoice")).entries:
            if other in refs:
                pairs[(target, other)] = pairs.get((target, other), Decimal(0)) + Decimal(str(line["allocated_amount"]))
    allocations: dict[tuple[str, str], dict[str, Decimal]] = {key: {} for key in wanted}
    for (target, other), amount in pairs.items():
        key = refs.get(other)
        if key is None:
            continue
        # 起算日前的老出货在账本里由这家的期初单代表（企业参数写明的那几行），分配落到期初单上。
        from .opening_receivables import ledger_receivable_identity
        found = await ledger.current("Sales Invoice", ledger_receivable_identity(target))
        if found is not None:
            allocations[key][found["name"]] = allocations[key].get(found["name"], Decimal(0)) + Decimal(str(amount))
    plans: list[dict[str, Any]] = []
    for key, invoice in wanted.items():
        # 按开票确认：这张票本身就记成了一张销售单（开票单据记下的账本行；切换前照抄的老单按本地税票号认），整张分给它。
        identities = [*own_ledger.get(key, ()), *(own or {}).get(key, ())]
        if invoice.id is not None:
            identities.append(legacy_row_ref("tax_invoices", int(invoice.id)))
        for identity in dict.fromkeys(identities):
            found = await ledger.current("Sales Invoice", identity)
            if found is not None:
                allocations[key][found["name"]] = Decimal(str(signed_amount(invoice, invoice.total_amount)))
        party = ""
        if key in parties:
            name = await party_name(db, parties[key])
            if await ledger._have("Customer", name):
                party = name
        plans.append({"invoice": invoice, "allocations": allocations[key], "party": party})
    return plans
