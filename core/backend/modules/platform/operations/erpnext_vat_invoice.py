"""增值税发票（ERPNext 单据 ``VAT Invoice``，扩展包 bizhub_erp）的账本口径：单据内容怎么算、和账本现状怎么比、读口怎么汇总。

ERPNext 写读的共用部分，不含任何业务判断：分配（分到哪几张单、各多少）由调用的业务负责方给。
一张票只由一个负责方写：销项票由销售结算负责方写，进项票由采购结算负责方写；动作交现成的一次办完写入口
（``bizhub_erp.ledger_apply.apply``）。内容没变就零写入；变了就作废旧单、按同一身份提交新单（来源键＝身份＋内容摘要）。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from .erpnext_client import UNSPECIFIED_ENTITY, digest, identity_of

DOCTYPE = "VAT Invoice"
DIRECTION = {"issued": "销项", "received": "进项"}
REFERENCE_DOCTYPE = {"issued": "Sales Invoice", "received": "Purchase Invoice"}
PARTY_TYPE = {"issued": "Customer", "received": "Supplier"}
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class InvoiceFacts:
    """没进税票归档、只在开票／收票单据里人工确认过的票（票面同税票一样的几项），单头从单据来。"""

    direction: str
    own_company_tax_id: str
    own_company_legal_name: str
    normalized_invoice_number: str
    invoice_number: str
    invoice_date: Any
    total_amount: Any
    amount_without_tax: Any
    tax_amount: Any
    buyer_legal_name: str = ""
    buyer_tax_id: str = ""
    seller_legal_name: str = ""
    seller_tax_id: str = ""
    positive_flag: str = ""
    invoice_status: str = ""
    invoice_type: str = ""
    id: Any = None
    party: str = ""              # 单据上认出的往来方（账本里的叫法）；分不到单时用它挂对方


def printed_face_lines(entries: Any) -> list[dict[str, str]] | None:
    """读单读出的票面货品行 → 记票时交给账本的票面 ``face_lines``：品名、规格、数量和单位（读出了克重就用克重）、
    未税金额、税额。读单结果（``entries``）和邮件发票（``line_items``）两种写法都认；货品和克重由账本按企业参数认，
    认不出整张不写。没读出票面行返回 None（改票时账本照原票带）。"""

    rows = []
    for entry in entries or ():
        if not isinstance(entry, Mapping):
            continue
        weight = entry.get("weight_g")
        quantity, unit = (weight, "g") if weight not in (None, "") else (entry.get("quantity"), entry.get("unit"))
        amount = entry.get("line_amount", entry.get("amount"))
        rows.append({"name": str(entry.get("item_name") or entry.get("name") or entry.get("product_name") or "").strip(),
                     "spec": str(entry.get("spec") or ""), "unit": str(unit or ""),
                     "quantity": "" if quantity in (None, "") else str(quantity),
                     "amount": "" if amount in (None, "") else str(amount),
                     "tax_amount": "" if entry.get("tax_amount") in (None, "") else str(entry["tax_amount"])})
    return rows or None


def invoice_key(invoice: Any) -> tuple[str, str]:
    """（票号, 我方主体）：同一方向里认同一张票。我方主体用全称：人工确认的收票单据常没写本方税号，全称都有。"""

    return str(invoice.normalized_invoice_number or ""), str(invoice.own_company_legal_name or "").strip() or UNSPECIFIED_ENTITY


def vat_invoice_identity(invoice: Any) -> str:
    """这张票在账本里的身份：方向＋我方主体＋票号（同号异向是两张票；和 ERPNext 里“同主体同方向同票号只能一张”同一口径）。
    人工确认的票后来进了税票归档，身份不变，不会多出一张。"""

    number, entity = invoice_key(invoice)
    if not number or not entity or not str(invoice.direction or ""):
        raise ValueError("vat_invoice_identity_missing")
    return f"bizhub:vat_invoice:{invoice.direction}-{entity}-{number}"


def _money(value: Any) -> float:
    return float(Decimal(str(value or 0)).quantize(_CENT))


def signed_amount(invoice: Any, value: Any) -> float:
    """红字票（负数票、红字标记）一律记成负数；档案里有“红标正额”的写法，按红标归一。"""

    amount = abs(Decimal(str(value or 0)))
    negative = (str(invoice.positive_flag or "") == "negative" or Decimal(str(invoice.total_amount or 0)) < 0
                or "红字" in str(invoice.invoice_status or ""))
    return _money(-amount if negative else amount)


# 增值税发票“票种”“票的状态”的统一说法：写进账本前一律换成这几个中文，扩展包里两栏是同一组下拉选项。
# 税局导出本来就是中文；好会计接口给英文代码（同步已停，存量都是 20 位数电票）。好会计的 CHARGE_OFF 不分全额、部分，
# 存量两张都核对过各有一张等额红票，记“已红冲-全额”。空着的（邮件、人工确认的票没写）保持空。
INVOICE_TYPE_TEXT = {
    "TRAIN_ELECTRONIC_INVOICE": "数电发票（铁路电子客票）",
    "FLY_ELECTRONIC_INVOICE": "数电发票（航空运输电子客票行程单）",
    "SPECIAL_INVOICE": "数电发票（增值税专用发票）",
    "NORMORL_INVOICE": "数电发票（普通发票）",
    "电子发票（增值税专用发票）": "数电发票（增值税专用发票）",
    "电子发票（普通发票）": "数电发票（普通发票）",
}
INVOICE_STATUS_TEXT = {"NORMAL": "正常", "CHARGE_OFF": "已红冲-全额"}


def invoice_type_text(value: Any) -> str:
    text = str(value or "").strip()
    return INVOICE_TYPE_TEXT.get(text.upper(), text)


def invoice_status_text(value: Any) -> str:
    text = str(value or "").strip()
    return INVOICE_STATUS_TEXT.get(text.upper(), text)


# 账本里两栏的全部可选值（和扩展包 vat_invoice.json 的下拉选项一一对应，按税局官方票种和全量发票查询的四种状态列）。
INVOICE_TYPES = frozenset({
    "数电发票（增值税专用发票）", "数电发票（普通发票）", "数电发票（航空运输电子客票行程单）", "数电发票（铁路电子客票）",
    "数电发票（机动车销售统一发票）", "数电发票（二手车销售统一发票）",
    "数电纸质发票（增值税专用发票）", "数电纸质发票（普通发票）", "数电纸质发票（机动车销售统一发票）", "数电纸质发票（二手车销售统一发票）",
    "增值税专用发票", "增值税普通发票", "增值税电子专用发票", "增值税电子普通发票", "增值税普通发票（卷票）",
    "增值税电子普通发票（通行费）", "机动车销售统一发票", "二手车销售统一发票",
})
INVOICE_STATUSES = frozenset({"正常", "已作废", "已红冲-全额", "已红冲-部分"})


def _ledger_option(text: str, allowed: frozenset[str]) -> str:
    """写进账本的那一栏：对照表认得的说法照写；认不得的原文留空照常写入（钱和票照常进账），
    原文仍在本地税票档案里（增值税发票的来源键连回那张票），对照表人看过再补。"""

    return text if text in allowed else ""


def invoice_type_option(value: Any) -> str:
    return _ledger_option(invoice_type_text(value), INVOICE_TYPES)


def invoice_status_option(value: Any) -> str:
    return _ledger_option(invoice_status_text(value), INVOICE_STATUSES)


def _label_reminders(invoice: Any, target: str) -> list[dict[str, Any]]:
    """票种、状态的原文对照表认不得：那一栏写账时留空，同时在这张增值税发票上记一条待办给所有者补对照（写账口通用的记待办动作）。"""

    from backend.config import settings

    actions = []
    for label, raw, text, allowed in (("票种", invoice.invoice_type, invoice_type_text(invoice.invoice_type), INVOICE_TYPES),
                                      ("状态", invoice.invoice_status, invoice_status_text(invoice.invoice_status), INVOICE_STATUSES)):
        raw = str(raw or "").strip()
        if raw and not _ledger_option(text, allowed):
            # 批量同步不解析同一事务中新票的 $ 引用。编号建档会解析，并按来源键防重。
            key = "vat:label:" + digest({"target": target, "label": label, "raw": raw}, length=32)
            actions.append({"op": "master_insert", "doctype": "ToDo", "doc": {
                "bizhub_source_key": key, "bizhub_todo_key": key, "allocated_to": settings.erpnext_reminder_user,
                "reference_type": DOCTYPE, "reference_name": target, "status": "Open", "priority": "Medium",
                "description": f"新{label}原文：{raw}，请补对照"}})
            actions.append({"op": "comment", "doctype": DOCTYPE, "name": target,
                            "note": f"{label}原文“{raw}”不在对照表里，写入时这一栏留空；补上对照后这张票会按新说法重写。"})
    return actions


def vat_invoice_doc(invoice: Any, *, company: str, allocations: Mapping[str, Decimal],
                    party: str = "", return_against: str = "", before_cutover: Any = 0) -> dict[str, Any]:
    """单据内容（不含来源键）。``allocations``：单号 → 分到多少（价税合计，正负和票面一致）。
    ``before_cutover``：起算日前已分（挂在起算日及以前老出货上、那些出货不在账本里的部分），记在表头那一栏。"""

    direction = str(invoice.direction)
    counterparty = ("buyer" if direction == "issued" else "seller")
    total = signed_amount(invoice, invoice.total_amount)
    return _normalized({
        "invoice_no": str(invoice.invoice_number or invoice.normalized_invoice_number),
        "direction": DIRECTION[direction],
        "payer_entity": invoice_key(invoice)[1],
        "company": company,
        "posting_date": str(invoice.invoice_date)[:10],
        "party": party or "",
        "party_name": str(getattr(invoice, f"{counterparty}_legal_name") or ""),
        "party_tax_id": str(getattr(invoice, f"{counterparty}_tax_id") or ""),
        "invoice_type": invoice_type_option(invoice.invoice_type),
        "invoice_status": _ledger_option(invoice_status_text(invoice.invoice_status), INVOICE_STATUSES),
        "is_return": 1 if total < 0 else 0,
        "return_against": return_against or "",
        "net_total": signed_amount(invoice, invoice.amount_without_tax),
        "tax_amount": signed_amount(invoice, invoice.tax_amount),
        "grand_total": total,
        "allocations": [
            {"reference_doctype": REFERENCE_DOCTYPE[direction], "reference_name": name, "allocated_amount": _money(amount)}
            for name, amount in allocations.items() if Decimal(str(amount)) != 0],
        BEFORE_CUTOVER: before_cutover,
    })


_TEXT = ("invoice_no", "direction", "payer_entity", "company", "posting_date", "party", "party_name", "party_tax_id",
         "invoice_type", "invoice_status", "return_against")
_AMOUNTS = ("net_total", "tax_amount", "grand_total")


BEFORE_CUTOVER = "allocated_before_cutover"


def _normalized(doc: Mapping[str, Any]) -> dict[str, Any]:
    """单据内容的统一写法（算摘要用）：本地算出来的和从账本读回来的同一张单，摘要一样。
    “起算日前已分”只在不为 0 时写进内容（其余票的内容和摘要不变，不会因为多了这一栏被重开）。"""

    before = Decimal(str(doc.get(BEFORE_CUTOVER) or 0))
    return {
        **({BEFORE_CUTOVER: _money(before)} if before else {}),
        **{name: str(doc.get(name) or "")[:10 if name == "posting_date" else None] for name in _TEXT},
        **{name: _money(doc.get(name)) for name in _AMOUNTS},
        "is_return": int(doc.get("is_return") or 0),
        "allocations": sorted(
            ({"reference_doctype": str(row["reference_doctype"]), "reference_name": str(row["reference_name"]),
              "allocated_amount": _money(row["allocated_amount"])} for row in doc.get("allocations") or ()),
            key=lambda row: row["reference_name"]),
    }


async def current_vat_invoice(erp: Any, identity: str) -> list[dict[str, Any]]:
    """这个身份当前有效（已提交）的增值税发票（正常只有一张；多张时调用方一并作废后重开）。"""

    rows = await erp.list(DOCTYPE, fields=["name", "bizhub_source_key", BEFORE_CUTOVER],
                          filters=[["bizhub_source_key", "like", f"{identity}:%"], ["docstatus", "=", 1]])
    return [row for row in rows if identity_of(row.get("bizhub_source_key") or "") == identity]


async def vat_invoice_actions(erp: Any, invoice: Any, *, company: str, allocations: Mapping[str, Decimal],
                              party: str = "", return_against: str = "",
                              before_cutover: Decimal | None = None) -> list[dict[str, Any]]:
    """要写给账本的动作：现状一样返回空；不一样就作废现有的、提交新的（同一身份）。
    ``before_cutover``（起算日前已分）：None＝照账本上这张现有的定值（重开也带上）；给了才改成给的值。"""

    try:
        identity = vat_invoice_identity(invoice)
    except ValueError:
        return []      # 没有本方税号或票号的人工记录认不出是哪张票，不写（留本地可查）
    current = await current_vat_invoice(erp, identity)
    if before_cutover is None:
        before_cutover = (current[0].get(BEFORE_CUTOVER) or 0) if len(current) == 1 else 0
    doc = vat_invoice_doc(invoice, company=company, allocations=allocations, party=party, return_against=return_against,
                          before_cutover=before_cutover)
    key = f"{identity}:{digest(doc)}"
    if len(current) == 1 and current[0]["bizhub_source_key"] == key:
        return []
    entity = doc["payer_entity"]
    actions: list[dict[str, Any]] = [{"op": "ensure", "doctype": "Payer Entity", "name": entity,
                                      "doc": {"entity_name": entity, "tax_id": str(invoice.own_company_tax_id or "")}}]
    actions += [{"op": "cancel", "doctype": DOCTYPE, "name": row["name"]} for row in current]
    # 只有一张旧单时按原生“修订”接上（修订自那张），页面上能顺着看改过几次。
    amended = {"amended_from": current[0]["name"]} if len(current) == 1 else {}
    # 对方类型不进摘要（按方向定死）；ERPNext 先查链接再跑单据自己的规矩，所以要随单带上。
    party_type = PARTY_TYPE[str(invoice.direction)]
    actions.append({"op": "submit", "doctype": DOCTYPE, "doc": {
        **doc, **amended, "party_type": party_type, "bizhub_source_key": key}})
    return actions + _label_reminders(invoice, f"${key}")


async def allocation_index(erp: Any, reference_doctype: str) -> dict[str, dict[str, Any]]:
    """各张销售单（或采购应付单）开了哪几张增值税发票、合计分到多少：一次读全部有效增值税发票的分配行。
    读口给老页面的“税票号”“已开票金额”都从这里来（原来记在销售单、应付单自己的两栏上，已停用）。"""

    rows = await erp.list(DOCTYPE, fields=[
        "name", "invoice_no", "`tabVAT Invoice Allocation`.reference_doctype as reference_doctype",
        "`tabVAT Invoice Allocation`.reference_name as reference_name",
        "`tabVAT Invoice Allocation`.allocated_amount as allocated_amount"], filters=[["docstatus", "=", 1]])
    index: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("reference_doctype") != reference_doctype or not row.get("reference_name"):
            continue
        entry = index.setdefault(str(row["reference_name"]), {"numbers": [], "amount": Decimal(0), "vat_invoices": []})
        if row["invoice_no"] not in entry["numbers"]:
            entry["numbers"].append(str(row["invoice_no"]))
        if row["name"] not in entry["vat_invoices"]:
            entry["vat_invoices"].append(str(row["name"]))
        entry["amount"] += Decimal(str(row.get("allocated_amount") or 0))
    return index


def with_tax_fields(row: Mapping[str, Any], index: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """读口给老页面的格式：单子上的“税票号”（逗号分隔）“已开票金额”改从增值税发票的分配来，字段名不变。"""

    entry = index.get(str(row.get("name") or ""))
    return {**row, "bizhub_tax_invoice_no": ",".join(entry["numbers"]) if entry else "",
            "bizhub_invoiced_amount": float(entry["amount"]) if entry else 0.0}
