"""银行 CSV/Excel 与微信支付、支付宝商户资金明细：列映射、规范化预览、防重导入（三方合议 6.1、6.4“流水及税票”）。

为什么不直接用官方 Bank Statement Import：它复用 Data Import 按列映射建 Bank Transaction，但不保证各银行、钱包
导出的流水号唯一，也不剔表尾汇总和说明行。这里沿用同一个 Bank Transaction 契约（字段、提交、对账工具都不变），
并先读本账户所属银行在官方 Bank 上登记的列映射（bank_transaction_mapping），再补常见表头别名。
- 先选定资金账户和币种；处理中、待结算的不入账；交易订单表、商户结算汇总不当单笔流水。
- 防重按“资金账户＋机构流水号＋方向金额”核正式流水：同一文件换列重投零增量；已有回单记成的付款单只预选，
  须本人确认后在官方对账工具逐笔核销；缺唯一标识、同号异额进原生待办。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.modules.platform.operations.public import SUMMARY_ROW, TableRejected, read_table

from .native_funds import FundsRefused, _ensure_todo, _get_list, _need, money

_HEADER_SCAN = 40
_CENT = Decimal("0.01")

# 规范字段 → 常见表头（去空白、去括号单位后比较）。官方 Bank 的列映射另外叠加在前面。
COLUMNS = {
    "date": ("交易日期", "记账日期", "交易时间", "记账时间", "发生时间", "入账时间", "日期", "date", "transactiondate"),
    "reference": ("资金流水单号", "账务流水号", "交易流水号", "银行流水号", "流水号", "交易参考号", "凭证号",
                  "transactionid", "referencenumber"),
    "deposit": ("贷方发生额", "收入金额", "收入", "贷方金额", "deposit"),
    "withdrawal": ("借方发生额", "支出金额", "支出", "借方金额", "withdrawal"),
    "amount": ("收支金额", "交易金额", "金额", "amount"),
    "direction": ("收支类型", "收/支", "收支", "借贷标志", "借贷方向"),
    "fee": ("手续费", "服务费", "fee"),
    "status": ("交易状态", "处理状态", "结算状态", "状态", "status"),
    "counterparty": ("对方户名", "对方名称", "对方账号名称", "对方账户", "对方账号", "交易对方", "partyname"),
    "description": ("摘要", "用途", "附言", "业务名称", "业务类型", "备注", "商品名称", "description"),
    "currency": ("币种", "currency"),
}
_BANK_FIELD = {"date": "date", "deposit": "deposit", "withdrawal": "withdrawal", "description": "description",
               "reference_number": "reference", "transaction_id": "reference", "bank_party_name": "counterparty",
               "currency": "currency"}
_PENDING = ("处理中", "待结算", "未结算", "等待", "进行中", "未到账", "待入账", "processing", "pending")
_FAILED = ("失败", "关闭", "已撤销", "撤销", "failed", "closed")
# 有状态列时只认明确成功的状态入账；认不出的不当成功（合议 6.4：处理中不入账，宁可留待核实）。
_SETTLED = frozenset({"交易成功", "成功", "已完成", "已结算", "已入账", "已到账", "支付成功", "success", "completed",
                      "settled"})   # 整格精确相等才算，“交易成功（尚未清算）”“unsettled”都不算
# 交易订单表、结算汇总的特征表头：有它们却没有资金流水号就不是资金明细。
_ORDER_TABLE = ("商户订单号", "微信订单号", "交易单号", "订单号")
_SETTLEMENT_TABLE = ("结算周期", "结算金额", "应结订单金额", "结算批次")


class StatementRejected(FundsRefused):
    """整份文件不能当资金明细导入（订单表、汇总表、读不出表头）。"""


@dataclass(frozen=True)
class Line:
    row: int
    date: str
    reference: str
    direction: str          # in / out
    amount: Decimal
    currency: str
    counterparty: str
    description: str
    kind: str = "normal"    # normal / fee
    status: str = "settled"

    def key(self, account: str) -> tuple[str, str, str, str]:
        return account, self.reference, self.direction, str(self.amount)

    def view(self) -> dict:
        return {"row": self.row, "date": self.date, "reference": self.reference, "direction": self.direction,
                "amount": str(self.amount), "currency": self.currency, "counterparty": self.counterparty,
                "description": self.description, "kind": self.kind}


def _norm(text: Any) -> str:
    return re.sub(r"[\s（）()【】\[\]元:：+\-]|人民币", "", str(text or "")).lower()


def _rows(content: bytes) -> list[list[str]]:
    try:
        return read_table(content)
    except TableRejected as exc:
        raise StatementRejected(str(exc)) from exc


def _header(rows: list[list[str]], extra: dict[str, str]) -> tuple[int, dict[str, int]]:
    aliases = {field: {_norm(alias) for alias in names} for field, names in COLUMNS.items()}
    for header, field in extra.items():
        aliases.setdefault(field, set()).add(_norm(header))
    for index, row in enumerate(rows[:_HEADER_SCAN]):
        cells = [_norm(cell) for cell in row]
        found: dict[str, int] = {}
        for field, names in aliases.items():
            for position, cell in enumerate(cells):
                if cell in names and field not in found and position not in found.values():
                    found[field] = position
        has_amount = "amount" in found or {"deposit", "withdrawal"} & found.keys()
        if "date" in found and has_amount:
            raw = {_norm(cell) for cell in row}
            if "reference" not in found and {_norm(t) for t in _ORDER_TABLE} & raw:
                raise StatementRejected("这是交易订单表，不是资金账户明细，请导出资金账单")
            if {_norm(t) for t in _SETTLEMENT_TABLE} & raw and "reference" not in found:
                raise StatementRejected("这是商户结算汇总，不是逐笔资金流水")
            return index, found
    raise StatementRejected("找不到日期和金额表头，请确认是银行或钱包的资金明细")


def _parse_date(text: str) -> str:
    match = re.search(r"(\d{4})\D?(\d{1,2})\D?(\d{1,2})", str(text or ""))
    if not match:
        return ""
    try:
        return date(*(int(p) for p in match.groups())).isoformat()
    except ValueError:
        return ""


def _amount(text: str) -> Decimal | None:
    cleaned = re.sub(r"[¥￥,\s元]", "", str(text or ""))
    if not cleaned:
        return Decimal(0)
    try:
        value = Decimal(cleaned)
        if not value.is_finite() or (value and value.adjusted() > 14):
            return None
        return value.quantize(_CENT)
    except (InvalidOperation, ValueError):
        return None


def parse_statement(file_name: str, content: bytes, *, currency: str,
                    bank_mapping: dict[str, str] | None = None) -> dict:
    """规范化一份资金明细：返回入账候选行、未结算行、剔除的汇总说明行、坏行。不读账本。"""
    rows = _rows(content)
    extra = {header: _BANK_FIELD[field] for header, field in (bank_mapping or {}).items() if field in _BANK_FIELD}
    start, columns = _header(rows, extra)

    def cell(row: list[str], field: str) -> str:
        position = columns.get(field)
        return str(row[position]).strip() if position is not None and position < len(row) else ""

    lines: list[Line] = []
    pending, dropped, bad = [], [], []
    for offset, row in enumerate(rows[start + 1:], start=start + 2):
        first = next((str(c).strip() for c in row if str(c).strip()), "")
        if not first:
            continue
        when = _parse_date(cell(row, "date"))
        if SUMMARY_ROW.match(first) or not when:
            dropped.append({"row": offset, "text": first[:40]})
            continue
        deposit, withdrawal = _amount(cell(row, "deposit")), _amount(cell(row, "withdrawal"))
        signed = _amount(cell(row, "amount"))
        fee = _amount(cell(row, "fee"))
        if None in (deposit, withdrawal, signed, fee):
            bad.append({"row": offset, "reason": "金额不是数字"})
            continue
        flag = cell(row, "direction")
        if deposit or withdrawal:
            if deposit and withdrawal:
                bad.append({"row": offset, "reason": "同一行收支都有金额"})
                continue
            if deposit < 0:
                bad.append({"row": offset, "reason": "收入栏是负数，符号与栏位含义冲突，请核实"})
                continue
            # 支付宝等“支出金额（-元）”栏常带负号：支出栏取绝对值，收支字段一律写非负数。
            direction, amount = ("in", deposit) if deposit else ("out", abs(withdrawal))
        elif signed:
            out = flag.startswith(("支", "借", "出")) or (not flag and signed < 0)
            direction, amount = ("out" if out else "in"), abs(signed)
        else:
            if not fee:
                dropped.append({"row": offset, "text": first[:40]})
                continue
            direction, amount = "out", Decimal(0)
        status_text = cell(row, "status").lower()
        line_currency = cell(row, "currency").upper() or currency
        description = cell(row, "description")
        line = Line(offset, when, cell(row, "reference"), direction, amount, line_currency,
                    cell(row, "counterparty"), description,
                    kind="fee" if "手续费" in description or "服务费" in description else "normal")
        if any(word in status_text for word in _PENDING):
            pending.append({**line.view(), "reason": "处理中或待结算，不入账"})
            continue
        if any(word in status_text for word in _FAILED):
            dropped.append({"row": offset, "text": f"{status_text}，未发生"})
            continue
        if "status" in columns and status_text.strip() not in _SETTLED:
            pending.append({**line.view(), "reason": "状态认不出是否已结算，不入账，请核实"})
            continue
        if line_currency != currency:
            bad.append({"row": offset, "reason": f"币种 {line_currency} 与所选账户 {currency} 不同"})
            continue
        if amount:
            lines.append(line)
        if fee:
            # 独立手续费列拆成自己一行，参考号加后缀，手续费分录照原有入口从这一行办。
            lines.append(replace(line, reference=f"{line.reference}:fee" if line.reference else "", direction="out",
                                 amount=abs(fee), kind="fee", description=f"手续费 {description}".strip()))
    return {"lines": lines, "pending": pending, "dropped": dropped, "bad": bad}


async def _account_context(erp, company: str, bank_account: str, currency: str) -> dict:
    rows = await _get_list(erp, "Bank Account", fields=["name", "account", "company", "is_company_account",
                                                        "disabled", "bank"],
                           filters=[["name", "=", bank_account]], limit=1)
    bank = rows[0] if rows else None
    if not bank or bank.get("company") != company or not bank.get("is_company_account") or bank.get("disabled") \
            or not bank.get("account"):
        raise FundsRefused("先选本公司启用的资金账户")
    account = (await _get_list(erp, "Account", fields=["name", "account_currency", "account_type"],
                               filters=[["name", "=", bank["account"]]], limit=1) or [{}])[0]
    if str(account.get("account_currency") or "").upper() != currency.upper():
        raise FundsRefused(f"所选币种 {currency} 与资金账户科目币种 {account.get('account_currency')} 不同")
    mapping: dict[str, str] = {}
    if bank.get("bank"):
        # 官方 Bank 上登记的“文件列 → 流水字段”映射，用户在原生页面维护过的优先用。
        try:
            for row in await erp.list("Bank Transaction Mapping", fields=["file_field", "bank_transaction_field"],
                                      filters=[["parent", "=", bank["bank"]]], parent="Bank", live=True):
                if row.get("file_field") and row.get("bank_transaction_field"):
                    mapping[str(row["file_field"])] = str(row["bank_transaction_field"])
        except Exception:  # 没有映射或无权读子表时按通用别名办
            mapping = {}
    return {"bank_account": bank["name"], "gl_account": bank["account"], "mapping": mapping}


async def _existing(erp, bank_account: str, references: list[str]) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    for chunk in (references[i:i + 200] for i in range(0, len(references), 200)):
        rows = await erp.list("Bank Transaction", fields=["name", "transaction_id", "deposit", "withdrawal", "status",
                                                          "unallocated_amount", "docstatus"],
                              filters=[["bank_account", "=", bank_account], ["transaction_id", "in", chunk],
                                       ["docstatus", "<", 2]], live=True)
        for row in rows:
            found.setdefault(str(row["transaction_id"]), []).append(row)
    return found


async def _vouchers(erp, company: str, gl_account: str, line: Line) -> list[str]:
    """已由回单截图记成的付款单（同参考号、同资金科目、同方向同额）：导入流水后只预选它核销，不另记收付款。"""
    field = "paid_to" if line.direction == "in" else "paid_from"
    amount_field = "received_amount" if line.direction == "in" else "paid_amount"
    rows = await erp.list("Payment Entry", fields=["name", amount_field],
                          filters=[["company", "=", company], ["docstatus", "=", 1], [field, "=", gl_account],
                                   ["reference_no", "=", line.reference]], live=True)
    return [row["name"] for row in rows if money(row.get(amount_field)) == line.amount]


def _classify(line: Line, bank_account: str, rows: list[dict], ambiguous_in_file: bool) -> dict:
    """一条明细对正式流水的判断，预览和执行共用：只有已提交且流水号、方向、金额都相同的才算已导入。
    同一流水号在文件里有几种收支、或账上同号不同额、或只有草稿，都不建、进待办，不静默跳过。"""
    if not line.reference:
        return {"kind": "review", "reason": "缺机构流水号，无法防重，请本人核对后在原生页面登记"}
    if ambiguous_in_file:
        return {"kind": "review", "reason": "同一流水号在文件里有不同收支或金额，进待办核实"}
    field = "deposit" if line.direction == "in" else "withdrawal"
    submitted = [row for row in rows if row.get("docstatus") == 1]
    same = [row for row in submitted if money(row.get(field)) == line.amount]
    if same:
        return {"kind": "already", "bank_transaction": same[0]["name"], "reason": "已导入，不重复建流水"}
    if submitted:
        return {"kind": "review", "bank_transactions": [r["name"] for r in submitted],
                "reason": "同一流水号已导入但金额或方向不同，进待办核实"}
    if rows:
        return {"kind": "review", "bank_transactions": [r["name"] for r in rows],
                "reason": "同一流水号已有未提交的草稿流水，请先在原生页面处理草稿"}
    return {"kind": "new"}


async def statement_preview(erp, *, company: str, bank_account: str, currency: str, file_name: str,
                            content: bytes) -> dict:
    context = await _account_context(erp, company, bank_account, currency)
    parsed = parse_statement(file_name, content, currency=currency.upper(), bank_mapping=context["mapping"])
    references = sorted({line.reference for line in parsed["lines"] if line.reference})
    existing = await _existing(erp, context["bank_account"], references)
    new, already, review = [], [], []
    keys_by_reference: dict[str, set] = {}
    for line in parsed["lines"]:
        if line.reference:
            keys_by_reference.setdefault(line.reference, set()).add(line.key(context["bank_account"]))
    seen: set = set()
    for line in parsed["lines"]:
        verdict = _classify(line, context["bank_account"], existing.get(line.reference, []),
                            len(keys_by_reference.get(line.reference, ())) > 1)
        if verdict["kind"] == "new" and line.key(context["bank_account"]) in seen:
            verdict = {"kind": "already", "reason": "本文件内重复行"}
        seen.add(line.key(context["bank_account"]))
        if verdict["kind"] == "already":
            already.append({**line.view(), **{k: v for k, v in verdict.items() if k != "kind"}})
        elif verdict["kind"] == "review":
            review.append({**line.view(), **{k: v for k, v in verdict.items() if k != "kind"}})
        else:
            vouchers = await _vouchers(erp, company, context["gl_account"], line)
            new.append({**line.view(), "preselected": vouchers[0] if len(vouchers) == 1 else None,
                        "voucher_candidates": vouchers})
    return {"action": "fund_statement_import", "company": company, "bank_account": context["bank_account"],
            "currency": currency.upper(), "file_name": file_name, "new": new, "already": already,
            "review": review, "pending": parsed["pending"], "dropped": parsed["dropped"], "bad": parsed["bad"]}


def _source_key(bank_account: str, line: dict) -> str:
    return f"bizhub:bank_txn:{bank_account}:{line['reference']}:{line['direction']}:{line['amount']}"


async def statement_apply(erp, preview: dict, *, user: str) -> dict:
    """逐行建官方 Bank Transaction 并提交；建前按来源键和流水号再核一遍（同机加锁由调用方负责）。
    预选的付款单不在这里核销：本人确认后在官方对账工具逐笔核（native_funds 已有的 reconcile_vouchers 路径）。"""
    await _need(erp, "Bank Transaction", "create", "submit")
    created, skipped, conflicts = [], [], []
    for line in preview["new"]:
        key = _source_key(preview["bank_account"], line)
        again = (await _existing(erp, preview["bank_account"], [line["reference"]])).get(line["reference"], [])
        line_obj = Line(line["row"], line["date"], line["reference"], line["direction"], Decimal(line["amount"]),
                        preview["currency"], line["counterparty"], line["description"])
        verdict = _classify(line_obj, preview["bank_account"], again, False)
        if verdict["kind"] != "new":
            # 预览后账上有了同号流水：已提交同额的算已导入；其余不建，照实回报。
            (skipped if verdict["kind"] == "already" else conflicts).append(
                verdict.get("bank_transaction") or {"reference": line["reference"], "reason": verdict["reason"]})
            continue
        amount = float(Decimal(line["amount"]))
        doc = await erp.insert("Bank Transaction", {
            "date": line["date"], "bank_account": preview["bank_account"], "company": preview["company"],
            "currency": preview["currency"], "deposit": amount if line["direction"] == "in" else 0,
            "withdrawal": amount if line["direction"] == "out" else 0, "description": line["description"][:500],
            "reference_number": line["reference"][:140], "transaction_id": line["reference"][:140],
            "bank_party_name": line["counterparty"][:140], "bizhub_source_key": key, "docstatus": 1})
        created.append(doc["name"])
    todos = []
    for line in preview["review"]:
        todos.append(await _ensure_todo(
            erp, key=f"fund-statement:{preview['bank_account']}:{line.get('reference') or line['date']}:{line['direction']}:{line['amount']}",
            user=user, doctype="Bank Account", name=preview["bank_account"],
            description=f"资金明细第 {line['row']} 行 {line['date']} {line['amount']}：{line['reason']}"))
    return {"status": "recorded" if not conflicts else "partial", "created": created, "already": skipped,
            "conflicts": conflicts, "todos": todos,
            "preselected": [{"reference": line["reference"], "voucher": line["preselected"]}
                            for line in preview["new"] if line.get("preselected")]}


async def receipt_claim_check(erp, *, company: str, bank_account: str, currency: str, reference: str,
                              direction: str, amount: Any, user: str = "", record_todo: bool = False) -> dict:
    """回单截图声称的一笔对正式流水和付款单：同号同额就是已记；同号异额（如错回单比已记多 1 元）留待办、不增收付款；
    找不到只作候选核实，不据截图自动建款。"""
    context = await _account_context(erp, company, bank_account, currency)
    value = money(amount).quantize(_CENT)
    line = Line(0, "", str(reference or "").strip(), direction, value, currency.upper(), "", "")
    if not line.reference:
        return {"status": "candidate", "reason": "回单没有机构流水号，进候选核实"}
    rows = [row for row in (await _existing(erp, context["bank_account"], [line.reference])).get(line.reference, [])
            if row.get("docstatus") == 1]
    field = "deposit" if direction == "in" else "withdrawal"
    # 付款单只认本账户科目上同方向的（收款核收款科目和实收额，付款核付款科目和实付额），草稿流水不算已记。
    account_field = "paid_to" if direction == "in" else "paid_from"
    amount_field = "received_amount" if direction == "in" else "paid_amount"
    vouchers = await erp.list("Payment Entry", fields=["name", amount_field],
                              filters=[["company", "=", company], ["docstatus", "=", 1],
                                       [account_field, "=", context["gl_account"]], ["reference_no", "=", line.reference]],
                              live=True)
    recorded = [money(r.get(field)) for r in rows] + [money(v.get(amount_field)) for v in vouchers]
    if value in recorded:
        return {"status": "recorded", "reason": "与已记一笔同号同额，只记一次"}
    if recorded:
        reason = f"回单金额 {value} 与已记 {'、'.join(str(x) for x in sorted(set(recorded)))} 不符，留待办核实，不增收付款"
        todo = None
        if record_todo:
            todo = await _ensure_todo(erp, key=f"receipt-claim:{context['bank_account']}:{line.reference}", user=user,
                                      doctype="Bank Account", name=context["bank_account"], description=reason)
        return {"status": "amount_mismatch", "reason": reason, "todo": todo}
    return {"status": "candidate", "reason": "正式流水和付款单都没有这一笔，进候选核实"}
