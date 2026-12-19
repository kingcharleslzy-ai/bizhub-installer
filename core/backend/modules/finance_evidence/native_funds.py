"""通用老板五数、逐笔来源分页、钱包手续费分录与内部划转双边对账。

全部用本人账本会话，取数只认 ERPNext 原生单据和官方报表，不另算第二套口径：
- 五数各格独立给状态，缺权、未开账、排队和读错都不写成 0（三方合议 6.4、审计 P1-3）。
- 明细与汇总同条件：客户还欠、还欠供方的明细就是官方 Accounts Receivable / Payable 逐单行（报表自带的
  往来方权限和员工排除照样生效）；账上资金、库存占款、本月净销售的明细是总账分录、库存流水、销售发票，
  各页金额原样相加等于全部合计。首页定下快照（最晚建单时刻和版本），翻页期间有变化就请从头翻。
- 独立手续费走标准日记账凭证（官方付款单要求往来方，不造无对方付款）；内部划转只用原付款单，经官方
  ``reconcile_vouchers`` 分别对两侧银行流水，不建第二张转账单。两侧都须是独立银行类科目，否则整单不自动核，
  因为官方只按银行类科目判断清算，单侧银行核足就会写清算日（合议第 3 节）。
"""

from __future__ import annotations

import hashlib
import json
import re
from calendar import monthrange
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from backend.modules.platform.operations.public import LedgerError, LedgerUnavailable

CENT = Decimal("0.01")
_TOLERANCE = Decimal("0.000001")  # 只容官方浮点运算的尾差，账本精度（到 0.001）内的差都算差
FIGURES = ("funds", "receivable", "payable", "stock", "net_sales")
PARTY_REPORTS = {"receivable": "Accounts Receivable", "payable": "Accounts Payable"}
_ORDER = "posting_date desc, creation desc, name desc"
_MAX_PAGE = 200
_FIELD = re.compile(r"^[a-z_][a-z0-9_]{0,60}$")
_OPS = frozenset({"=", "!=", ">", "<", ">=", "<=", "in", "not in", "between", "like", "is"})
# 年度汇总等“所选期间单据金额”只开放页面已用的单据和金额栏；值为该栏的币种栏，None 表示公司本位币。
DOCUMENT_AMOUNTS = {
    "Sales Invoice": {"grand_total": "currency", "base_grand_total": None, "base_net_total": None,
                      "outstanding_amount": "party_account_currency"},
    "Purchase Invoice": {"grand_total": "currency", "base_grand_total": None, "base_net_total": None,
                         "outstanding_amount": "party_account_currency"},
    "Payment Entry": {"paid_amount": "paid_from_account_currency", "base_paid_amount": None,
                      "received_amount": "paid_to_account_currency"},
    "Sales Order": {"grand_total": "currency", "base_grand_total": None, "base_net_total": None},
    "Purchase Order": {"grand_total": "currency", "base_grand_total": None, "base_net_total": None},
    "Delivery Note": {"grand_total": "currency", "base_grand_total": None, "base_net_total": None},
    "Purchase Receipt": {"grand_total": "currency", "base_grand_total": None, "base_net_total": None},
}
_PARTY_FIELD = {"Sales Invoice": "customer_name", "Purchase Invoice": "supplier_name", "Payment Entry": "party_name",
                "Sales Order": "customer_name", "Purchase Order": "supplier_name", "Delivery Note": "customer_name",
                "Purchase Receipt": "supplier_name"}
_ORDER_DATE = {"Sales Order": "transaction_date", "Purchase Order": "transaction_date"}


class FundsRefused(ValueError):
    """本次资金动作不能自动办，原因写给本人和值班。"""


class PagingChanged(ValueError):
    """翻页期间来源有增减，接着翻会重复或漏笔。"""


def money(value: Any) -> Decimal:
    try:
        parsed = Decimal(str(value if value not in (None, "") else 0))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ArithmeticError("金额不是数字") from exc
    if not parsed.is_finite():
        raise ArithmeticError("金额不是有限数")
    return parsed


def cents(value: Decimal) -> str:
    return str(value.quantize(CENT))


def exact(value: Decimal) -> str:
    """明细逐行与合计都给原值，各行原样相加才等于合计；显示时再取到分。"""
    text = format(value.normalize(), "f")
    return "0" if text in {"-0", ""} else text


def _digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:32]


def month_window(month: str, today: date) -> tuple[date, date]:
    """``YYYY-MM``；本月截至今天，未来月份拒绝。"""
    try:
        year, number = (int(part) for part in month.split("-"))
        start = date(year, number, 1)
    except (TypeError, ValueError) as exc:
        raise ValueError("月份写成 YYYY-MM") from exc
    if start > today:
        raise ValueError("还没到这个月")
    return start, min(date(year, number, monthrange(year, number)[1]), today)


async def _get_list(erp, doctype: str, *, fields: list, filters: list, order_by: str = "", start: int = 0,
                    limit: int = 0, group_by: str = "") -> list[dict]:
    params: dict[str, Any] = dict(doctype=doctype, fields=json.dumps(fields), filters=json.dumps(filters),
                                  limit_start=start, limit_page_length=limit)
    if order_by:
        params["order_by"] = order_by
    if group_by:
        params["group_by"] = group_by
    rows = await erp.read_method_get("frappe.client.get_list", **params)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise LedgerUnavailable(f"账本返回不完整：{doctype} 列表")
    return rows


async def _report(erp, name: str, filters: dict) -> list[dict] | None:
    """官方报表本人权限当场算。返回 None 表示后台仍在排队；去掉 Frappe 附加的数组合计行。"""
    data = await erp.read_method_get("frappe.desk.query_report.run", report_name=name, filters=json.dumps(filters),
                                     ignore_prepared_report=1)
    if not isinstance(data, dict):
        raise LedgerUnavailable(f"{name} 没有返回结果")
    if data.get("prepared_report") and not isinstance(data.get("result"), list):
        return None
    result = data.get("result")
    if not isinstance(result, list):
        raise LedgerUnavailable(f"{name} 没有返回明细")
    rows = []
    for index, row in enumerate(result):
        if isinstance(row, list) and index == len(result) - 1:
            continue
        if not isinstance(row, dict):
            raise LedgerUnavailable(f"{name} 明细格式不对")
        rows.append(row)
    return rows


def _cell(status: str, **extra) -> dict:
    return dict(status=status, value=None, **extra) if status != "ok" else dict(status=status, **extra)


def _failure(exc: Exception) -> dict:
    if isinstance(exc, LedgerError):
        return _cell("forbidden" if exc.status_code in (401, 403) else "error", reason=str(exc)[:200])
    if isinstance(exc, PermissionError):
        return _cell("forbidden", reason=str(exc)[:200])
    return _cell("error", reason=str(exc)[:200])


_READ_ERRORS = (LedgerError, PermissionError, LedgerUnavailable, ArithmeticError, KeyError, TypeError, ValueError)


async def _guard(read: Callable[[], Awaitable[dict]]) -> dict:
    try:
        return await read()
    except _READ_ERRORS as exc:
        return _failure(exc)


async def fund_accounts(erp, company: str) -> list[dict]:
    """已确认资金账户：本公司已关联总账科目的公司银行账户（银行、微信、支付宝各自建档）。
    已停用的也算：停用只挡以后办事，历史期末余额不能因停用就变；写入另由 ``_bank_account_for`` 只认启用的。"""
    return await _get_list(erp, "Bank Account", fields=["name", "account", "account_name", "bank", "disabled"],
                           filters=[["company", "=", company], ["is_company_account", "=", 1],
                                    ["account", "is", "set"]], order_by="name asc")


PARTY_TYPES = {"receivable": "Customer", "payable": "Supplier"}


def _party_filters(company: str, end: date, figure: str) -> dict:
    # 只算客户、供应商：官方应付报表不限往来类型时会带上欠员工、股东的钱。
    return dict(company=company, report_date=end.isoformat(), ageing_based_on="Due Date", range="30, 60, 90, 120",
                party_type=PARTY_TYPES[figure])


async def _party_rows(erp, company: str, end: date, figure: str) -> list[dict] | None:
    rows = await _report(erp, PARTY_REPORTS[figure], _party_filters(company, end, figure))
    return None if rows is None else [row for row in rows if row.get("party_type") == PARTY_TYPES[figure]]


async def _source_spec(erp, company: str, figure: str, start: date, end: date) -> tuple[str, list, list, str] | None:
    """总账、库存、发票类来源：单据类型、筛选、列表栏和金额表达（与汇总同条件）。"""
    if figure == "funds":
        accounts = [row["account"] for row in await fund_accounts(erp, company)]
        if not accounts:
            return None
        return ("GL Entry", [["company", "=", company], ["is_cancelled", "=", 0], ["posting_date", "<=", end.isoformat()],
                             ["account", "in", accounts]],
                ["name", "posting_date", "account", "voucher_type", "voucher_no", "party", "debit", "credit"], "debit-credit")
    if figure == "stock":
        return ("Stock Ledger Entry", [["company", "=", company], ["is_cancelled", "=", 0],
                                       ["posting_date", "<=", end.isoformat()]],
                ["name", "posting_date", "item_code", "warehouse", "voucher_type", "voucher_no", "actual_qty",
                 "stock_value_difference"], "stock_value_difference")
    if figure == "net_sales":
        return ("Sales Invoice", [["company", "=", company], ["docstatus", "=", 1], ["is_opening", "!=", "Yes"],
                                  ["posting_date", "between", [start.isoformat(), end.isoformat()]]],
                ["name", "posting_date", "customer", "customer_name", "is_return", "currency", "base_net_total"],
                "base_net_total")
    raise ValueError("未登记的经营数字")


async def _aggregate(erp, doctype: str, filters: list, amount: str, *, currency_field: str | None = None,
                     with_meta: bool = False):
    """同条件笔数、合计（可带最晚修改时刻与币种）一次取。原币栏按币种分组，多于一种就拒绝相加。"""
    parts = amount.split("-")
    fields: list = [{"COUNT": "*", "as": "total_count"}, {"MAX": "modified", "as": "latest_modified"}]
    fields += [{"SUM": part, "as": f"sum_{part}"} for part in parts]
    if currency_field:
        fields.insert(0, currency_field)
    rows = await _get_list(erp, doctype, fields=fields, filters=filters, limit=0 if currency_field else 1,
                           group_by=currency_field or "")
    if len(rows) > 1:
        raise ValueError("所选范围有多种币种，请改用本位币金额栏")
    row = rows[0] if rows else {}
    total = money(row.get(f"sum_{parts[0]}"))
    for part in parts[1:]:
        total -= money(row.get(f"sum_{part}"))
    count = int(row.get("total_count") or 0)
    if not with_meta:
        return count, total
    return count, total, str(row.get("latest_modified") or ""), (row.get(currency_field) if currency_field else None)


def _line_amount(row: dict, amount: str) -> Decimal:
    parts = amount.split("-")
    value = money(row.get(parts[0]))
    for part in parts[1:]:
        value -= money(row.get(part))
    return value


async def _ledger_opened(erp, company: str, end: date) -> bool:
    rows = await _get_list(erp, "GL Entry", fields=["name"], filters=[["company", "=", company], ["is_cancelled", "=", 0],
                                                                       ["posting_date", "<=", end.isoformat()]], limit=1)
    return bool(rows)


async def _optional_report(erp, name: str, filters: dict, summarize: Callable[[list[dict]], dict]) -> dict:
    """详情里的附加报表：缺权或读错只标在这一项，不抹掉已算好的主数字（各报表官方角色不同）。"""
    try:
        rows = await _report(erp, name, filters)
    except _READ_ERRORS as exc:
        failure = _failure(exc)
        failure.pop("value", None)
        return dict(failure, report=name)
    if rows is None:
        return dict(status="queued", report=name)
    try:
        return dict(status="ok", report=name, **summarize(rows))
    except _READ_ERRORS as exc:
        failure = _failure(exc)
        failure.pop("value", None)
        return dict(failure, report=name)


async def five_figures(erp, *, company: str, month: str, today: date,
                       stock_reader: Callable[..., Awaitable[dict]]) -> dict:
    start, end = month_window(month, today)
    companies = await _get_list(erp, "Company", fields=["name", "default_currency"], filters=[["name", "=", company]],
                                limit=1)
    if not companies or companies[0].get("name") != company:
        cells = {figure: _cell("forbidden", reason="无权查看本公司") for figure in FIGURES}
        return dict(company=company, month=month, from_date=start.isoformat(), as_of=end.isoformat(), figures=cells)
    currency = companies[0].get("default_currency") or ""

    async def reconciled(figure: str, value: Decimal) -> dict:
        # 汇总数与来源流水同条件合计逐分对照，对不上照实说，不改任一边。
        spec = await _source_spec(erp, company, figure, start, end)
        count, total = await _aggregate(erp, spec[0], spec[1], spec[3])
        return dict(source=spec[0], total_count=count, lines_total=exact(total),
                    # 库存余额表逐行用浮点累加，大额合计会有万亿分之一级尾差；远小于账本最细的 0.001。
                    matches=abs(total - value) < max(_TOLERANCE, abs(value) * Decimal("1e-12")))

    async def funds() -> dict:
        accounts = await fund_accounts(erp, company)
        if not accounts:
            return _cell("uninitialized", reason="还没有已确认的资金账户")
        if not await _ledger_opened(erp, company, end):
            return _cell("uninitialized", reason="期末前没有已过账凭证")
        by_account = {row["account"]: row for row in accounts}
        sums = await _get_list(erp, "GL Entry", fields=["account", {"SUM": "debit", "as": "debit"},
                                                         {"SUM": "credit", "as": "credit"}],
                               filters=[["company", "=", company], ["is_cancelled", "=", 0],
                                        ["posting_date", "<=", end.isoformat()], ["account", "in", list(by_account)]],
                               group_by="account")
        balances = {row["account"]: money(row.get("debit")) - money(row.get("credit")) for row in sums}
        detail = [dict(bank_account=row["name"], account=row["account"], bank=row.get("bank") or "",
                       balance=cents(balances.get(row["account"], Decimal(0)))) for row in accounts]
        try:
            # 未核流水只算到期末，金额按流水自己的币种分列；读不到只标这一项，不抹余额。
            pending = await _get_list(erp, "Bank Transaction", fields=[
                "bank_account", "currency", {"COUNT": "*", "as": "count"},
                {"SUM": "unallocated_amount", "as": "unallocated"}],
                filters=[["company", "=", company], ["docstatus", "=", 1], ["date", "<=", end.isoformat()],
                         ["status", "in", ["Pending", "Unreconciled"]],
                         ["bank_account", "in", [row["name"] for row in accounts]]],
                group_by="bank_account, currency")
            for row in detail:
                row["unreconciled"] = [dict(currency=item.get("currency"), count=int(item.get("count") or 0),
                                            amount=exact(money(item.get("unallocated"))))
                                       for item in pending if item.get("bank_account") == row["bank_account"]]
            unreconciled_status = "ok"
        except _READ_ERRORS as exc:
            unreconciled_status = _failure(exc)["status"]
        value = sum(balances.values(), Decimal(0))
        return dict(status="ok", value=cents(value), currency=currency, accounts=detail,
                    unreconciled_status=unreconciled_status, unreconciled_as_of=today.isoformat(),
                    # 官方流水只记当前核对状态、不留历史：未核是“期末前的流水里现在仍未核的”，回看旧月不是当时的数。
                    note="按总账本位币余额，不是银行实时余额；未核流水按其币种单列，是期末前流水中截至今天仍未核的", check=await reconciled("funds", value))

    async def party(figure: str) -> dict:
        report = PARTY_REPORTS[figure]
        rows = await _party_rows(erp, company, end, figure)
        if rows is None:
            return _cell("queued", report=report)
        if not rows and not await _ledger_opened(erp, company, end):
            return _cell("uninitialized", report=report, reason="期末前没有已过账凭证")
        value = sum((money(row.get("outstanding")) for row in rows), Decimal(0))
        cell = dict(status="ok", value=cents(value), report=report, vouchers=len(rows),
                    parties=len({(row.get("party_type"), row.get("party")) for row in rows}))
        if figure == "payable":
            cell["movement"] = await _optional_report(
                erp, "Supplier Ledger Summary", dict(company=company, from_date=start.isoformat(), to_date=end.isoformat()),
                lambda movement: {key: cents(sum((money(row.get(key)) for row in movement), Decimal(0)))
                                  for key in ("opening_balance", "invoiced_amount", "paid_amount", "return_amount",
                                              "closing_balance")})
        return cell

    async def stock() -> dict:
        result = await stock_reader(erp, company=company, ledger=False, from_date=start, to_date=end)
        status = {"ok": "ok", "unopened": "uninitialized", "forbidden": "forbidden"}.get(result.get("status"), "error")
        if status != "ok":
            return _cell(status, report="Stock Balance")
        value = money(result["value"])
        return dict(status="ok", value=cents(value), report="Stock Balance", rows=len(result.get("rows") or []),
                    check=await reconciled("stock", value))

    def gross_profit(profit: list[dict]) -> dict:
        total = next((row for row in profit if str(row.get("sales_invoice") or "") == "Total"), None)
        if total is None:
            raise ValueError("毛利表没有合计行")
        return dict(selling_amount=cents(money(total.get("selling_amount"))),
                    buying_amount=cents(money(total.get("buying_amount"))),
                    gross_profit=cents(money(total.get("gross_profit"))))

    async def net_sales() -> dict:
        spec = await _source_spec(erp, company, "net_sales", start, end)
        count, value = await _aggregate(erp, spec[0], spec[1], spec[3])
        if not count and not await _ledger_opened(erp, company, end):
            return _cell("uninitialized", reason="本月前没有已过账凭证")
        return dict(status="ok", value=cents(value), currency=currency, invoices=count,
                    basis="公司本位币发票净额，已扣贷项，不含销项税、期初和作废单",
                    gross_profit=await _optional_report(
                        erp, "Gross Profit", dict(company=company, from_date=start.isoformat(),
                                                  to_date=end.isoformat(), group_by="Invoice"), gross_profit))

    readers = dict(funds=funds, receivable=lambda: party("receivable"), payable=lambda: party("payable"),
                   stock=stock, net_sales=net_sales)
    cells = {figure: await _guard(readers[figure]) for figure in FIGURES}
    return dict(company=company, currency=currency, month=month, from_date=start.isoformat(), as_of=end.isoformat(),
                figures=cells)


def _page(offset: int, limit: int) -> tuple[int, int]:
    if offset < 0 or not 1 <= limit <= _MAX_PAGE:
        raise ValueError(f"每页 1 到 {_MAX_PAGE} 笔")
    return offset, limit


def _page_result(source: str, offset: int, limit: int, total_count: int, total: Decimal, lines: list[dict],
                 version: str, snapshot: str = "") -> dict:
    listed = offset + len(lines)
    return dict(source=source, offset=offset, limit=limit, listed=listed, total_count=total_count,
                total_amount=exact(total), total_amount_cents=cents(total),
                page_amount=exact(sum((money(row["amount"]) for row in lines), Decimal(0))),
                next_offset=listed if listed < total_count and lines else None,
                version=version, snapshot=snapshot, lines=lines)


async def _list_page(erp, doctype: str, filters: list, fields: list, amount: str, offset: int, limit: int, *,
                     order: str = _ORDER, snapshot: str = "", version: str = "",
                     currency_field: str | None = None) -> dict:
    """同一筛选按建单时刻定快照：首页记下当时最晚的建单时刻，之后只翻到它为止。版本含笔数、合计和最晚修改时刻，
    改日期、作废等任何修改都换版本，请从头翻，免得重复或漏笔。"""
    if not snapshot:
        newest = await _get_list(erp, doctype, fields=["creation"], filters=filters, order_by="creation desc", limit=1)
        snapshot = str(newest[0]["creation"]) if newest else ""
    scoped = [*filters, ["creation", "<=", snapshot]] if snapshot else filters
    total_count, total, latest, currency = await _aggregate(erp, doctype, scoped, amount,
                                                            currency_field=currency_field, with_meta=True)
    current = _digest([doctype, scoped, total_count, exact(total), latest, currency])
    if version and version != current:
        raise PagingChanged("翻页期间来源有变动，请从第一页重新核")
    rows = await _get_list(erp, doctype, fields=fields, filters=scoped, order_by=order, start=offset, limit=limit)
    lines = [dict(row, amount=exact(_line_amount(row, amount))) for row in rows]
    return dict(_page_result(doctype, offset, limit, total_count, total, lines, current, snapshot), currency=currency)


async def figure_lines(erp, *, company: str, figure: str, month: str, today: date, offset: int = 0,
                       limit: int = 10, snapshot: str = "", version: str = "") -> dict:
    """某个数的来源一页。各页金额原样相加等于 ``total_amount``，与五数汇总同条件。"""
    offset, limit = _page(offset, limit)
    start, end = month_window(month, today)
    if figure in PARTY_REPORTS:
        report = PARTY_REPORTS[figure]
        rows = await _party_rows(erp, company, end, figure)
        if rows is None:
            return dict(status="queued", figure=figure, report=report, lines=[], listed=0, total_count=0)
        keep = ("posting_date", "party_type", "party", "voucher_type", "voucher_no", "due_date", "invoiced", "paid",
                "credit_note", "outstanding", "currency")
        ordered = sorted(rows, key=lambda row: (str(row.get("posting_date") or ""), str(row.get("voucher_type") or ""),
                                                str(row.get("voucher_no") or "")), reverse=True)
        total = sum((money(row.get("outstanding")) for row in ordered), Decimal(0))
        current = _digest([report, end.isoformat(), [(row.get("voucher_type"), row.get("voucher_no"),
                                                      exact(money(row.get("outstanding")))) for row in ordered]])
        if version and version != current:
            raise PagingChanged("翻页期间来源有变动，请从第一页重新核")
        lines = [dict({key: row.get(key) for key in keep}, amount=exact(money(row.get("outstanding"))))
                 for row in ordered[offset:offset + limit]]
        page = _page_result(report, offset, limit, len(ordered), total, lines, current)
    else:
        spec = await _source_spec(erp, company, figure, start, end)
        if spec is None or figure == "funds" and not await _ledger_opened(erp, company, end):
            return dict(status="uninitialized", figure=figure, lines=[], listed=0, total_count=0)
        doctype, filters, fields, amount = spec
        page = await _list_page(erp, doctype, filters, fields, amount, offset, limit, snapshot=snapshot, version=version)
    if not page["total_count"] and (figure == "stock" or not await _ledger_opened(erp, company, end)):
        # 与五数同口径：期末前没有任何过账（库存看库存流水）就说未初始化，不给“0”。
        return dict(status="uninitialized", figure=figure, lines=[], listed=0, total_count=0)
    return dict(status="ok", figure=figure, from_date=start.isoformat(), as_of=end.isoformat(), **page)


def _clean_filters(raw: Any) -> list:
    if isinstance(raw, str):
        raw = json.loads(raw or "[]")
    if not isinstance(raw, list):
        raise ValueError("筛选写成 [栏, 条件, 值] 的清单")
    cleaned = []
    for item in raw:
        if (not isinstance(item, list) or len(item) != 3 or not isinstance(item[0], str)
                or not _FIELD.match(item[0]) or item[1] not in _OPS or item[0] in {"company", "creation"}):
            raise ValueError("筛选写成 [栏, 条件, 值]，公司由本站确定")
        cleaned.append(list(item))
    return cleaned


async def document_lines(erp, *, company: str, doctype: str, amount_field: str, filters: Any, offset: int = 0,
                         limit: int = 10, snapshot: str = "", version: str = "") -> dict:
    """年度汇总等单据金额的同条件分页：首页可快开，继续翻到最后一笔，合计用同一筛选取。"""
    amounts = DOCUMENT_AMOUNTS.get(doctype) or {}
    if amount_field not in amounts:
        raise ValueError("未登记的单据或金额栏")
    offset, limit = _page(offset, limit)
    conditions = [["company", "=", company], *_clean_filters(filters)]
    # 原币金额不同币种不能相加：和合计同一次查询按币种分组，多于一种就请改用本位币栏。
    currency_field = amounts[amount_field]
    when = _ORDER_DATE.get(doctype, "posting_date")
    fields = ["name", when, _PARTY_FIELD[doctype], "docstatus", amount_field, *([currency_field] if currency_field else [])]
    page = await _list_page(erp, doctype, conditions, fields, amount_field, offset, limit,
                            order=f"{when} desc, creation desc, name desc", snapshot=snapshot, version=version,
                            currency_field=currency_field)
    return dict(status="ok", **page)


# —— 写入：手续费分录与内部划转对账 ——

@asynccontextmanager
async def funds_lock():
    """同机单写：同一笔流水的确认与核对串行，重读后再写。"""
    from pathlib import Path
    from filelock import AsyncFileLock
    from backend.config import settings

    root = Path(settings.deploy_path("data"))
    root.mkdir(mode=0o700, exist_ok=True, parents=True)
    async with AsyncFileLock(root / "funds.lock", timeout=60):
        yield


async def _need(erp, doctype: str, *permissions: str) -> None:
    for permission in permissions:
        grant = await erp.read_method_get("frappe.client.has_permission", doctype=doctype, docname="",
                                          perm_type=permission)
        if not isinstance(grant, dict) or not grant.get("has_permission"):
            raise PermissionError(f"没有原生{doctype}的{permission}权限")


async def _bank_account_for(erp, company: str, gl_account: str) -> dict | None:
    rows = await _get_list(erp, "Bank Account", fields=["name", "account", "company"],
                           filters=[["company", "=", company], ["is_company_account", "=", 1], ["disabled", "=", 0],
                                    ["account", "=", gl_account]], limit=2)
    return rows[0] if len(rows) == 1 else None


async def _account(erp, name: str) -> dict:
    rows = await _get_list(erp, "Account", fields=["name", "company", "account_type", "root_type", "is_group",
                                                   "account_currency", "disabled"],
                           filters=[["name", "=", name]], limit=1)
    if not rows:
        raise FundsRefused(f"科目 {name} 不存在或无权查看")
    return rows[0]


async def _load_transaction(erp, name: str) -> dict | None:
    """读一条流水；未提交、已撤销或无此流水返回 None，由调用方按侧说明。"""
    try:
        transaction = await erp.get("Bank Transaction", name, live=True)
    except LedgerError as exc:
        if exc.status_code in (404, 403):
            return None
        raise
    return transaction if transaction.get("docstatus") == 1 else None


async def _reconcile(erp, transaction_name: str, doctype: str, voucher: str, amount: Decimal) -> None:
    await _need(erp, "Bank Transaction", "write")
    await erp.call("erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.reconcile_vouchers",
                   bank_transaction_name=transaction_name,
                   vouchers=json.dumps([dict(payment_doctype=doctype, payment_name=voucher, amount=float(amount))]))


# 不走统一入口同步待办（12-18 第二期核过）：这里用办事人本人会话，统一入口的同步只认接口写账账号。
async def _ensure_todo(erp, *, key: str, user: str, doctype: str, name: str, description: str) -> str:
    existing = await _get_list(erp, "ToDo", fields=["name", "description"], filters=[["bizhub_todo_key", "=", key],
                                                                                      ["status", "=", "Open"]], limit=1)
    if existing:
        # 同一件事只留一条待办，原因变了就改成最新的，值班看到的是当下还差什么。
        if existing[0].get("description") != description:
            await erp.update("ToDo", existing[0]["name"], {"description": description})
        return existing[0]["name"]
    created = await erp.insert("ToDo", dict(allocated_to=user, reference_type=doctype, reference_name=name,
                                            bizhub_todo_key=key, description=description))
    return created["name"]


async def _close_todos(erp, key: str) -> None:
    for row in await _get_list(erp, "ToDo", fields=["name"], filters=[["bizhub_todo_key", "=", key],
                                                                      ["status", "=", "Open"]]):
        await erp.update("ToDo", row["name"], {"status": "Closed"})


async def _uncleared_same_amount(erp, bank_transaction: str, amount: Decimal, booked: date, reference: str) -> list[str]:
    """先记了凭证、后导流水的，再建就重复扣账。用官方对账工具给这条流水列的候选（付款单、日记账、已付款采购发票；
    官方已排除已清算的、按逐行银行分录算额并扣掉已核额），剩余额等于这笔支出的就算同额未核。
    不勾官方“金额完全一致”：它按凭证原额筛，分次核过一部分的会漏。官方扣已核额用浮点，差不到百万分之一视为相等。
    付款单、日记账只找流水日前后 31 天，免得别处同额小票挡住办理。经办人看不到的凭证、与银行科目不同币种的
    已付款采购发票，官方对账工具同样不列，按官方口径。"""
    matches = await erp.read_method_get(
        "erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.get_linked_payments",
        bank_transaction_name=bank_transaction,
        document_types=json.dumps(["payment_entry", "journal_entry", "purchase_invoice"]),
        from_date=(booked - timedelta(days=31)).isoformat(), to_date=(booked + timedelta(days=31)).isoformat())
    if not isinstance(matches, list):
        # 读不到候选就不知道有没有已记的凭证，不能当成没有。
        raise LedgerUnavailable("读不到对账候选，暂不能记手续费")
    # 同一银行参考号的未核凭证是同一笔银行业务（本金和手续费合记一张、手续费分记几张都算），有就交对账工具，不比金额。
    return [f"{row.get('doctype')} {row.get('name')}" for row in matches
            if abs(money(row.get("paid_amount")) - amount) < _TOLERANCE
            or reference and str(row.get("reference_no") or "").strip() == reference]


async def fee_entry_preview(erp, *, company: str, fee_account: str, bank_transaction: str,
                            posting_date: date | None = None) -> dict:
    """独立手续费只从一条已导入的资金流水办：官方对账工具按这条流水建日记账凭证（借手续费、贷该资金账户）、
    提交并核上，三步在同一次请求里成败一起，流水核完就不能再建第二张。金额、币种、精度都取流水原值。"""
    transaction = await _load_transaction(erp, bank_transaction)
    if transaction is None:
        raise FundsRefused("这笔流水未提交、已撤销或无权查看")
    bank = (await _get_list(erp, "Bank Account", fields=["name", "account", "company", "is_company_account", "disabled"],
                            filters=[["name", "=", transaction.get("bank_account") or ""]], limit=1) or [None])[0]
    if not bank or bank.get("company") != company or not bank.get("is_company_account") or not bank.get("account") \
            or bank.get("disabled"):
        raise FundsRefused("这笔流水不属于本公司启用的资金账户")
    funds, expense = await _account(erp, bank["account"]), await _account(erp, fee_account)
    if funds.get("account_type") not in {"Bank", "Cash"}:
        raise FundsRefused("流水所属账户的科目须是银行或现金类")
    if expense.get("company") != company or expense.get("root_type") != "Expense" or expense.get("is_group") \
            or expense.get("disabled"):
        raise FundsRefused("手续费科目须是本公司启用的费用明细科目")
    withdrawal, deposit = money(transaction.get("withdrawal")), money(transaction.get("deposit"))
    if deposit or withdrawal <= 0:
        raise FundsRefused("手续费流水须是一笔支出")
    if money(transaction.get("unallocated_amount")) != withdrawal or transaction.get("payment_entries"):
        raise FundsRefused("这笔流水已核过凭证，请先核对")
    included = money(transaction.get("included_fee"))
    if included and included != withdrawal:
        # 官方流水的“含手续费”小于支出额，说明这笔里还有本金：本金核原付款单，手续费在对账工具里拆。
        raise FundsRefused("这笔支出里含本金，不能整笔记成手续费，请在对账工具里核到原付款单")
    booked = date.fromisoformat(str(transaction.get("date"))[:10])
    same = await _uncleared_same_amount(erp, bank_transaction, withdrawal, booked,
                                        str(transaction.get("reference_number") or "").strip())
    if same:
        raise FundsRefused(f"该账户已有同额未核凭证 {'、'.join(same[:5])}，请在对账工具里核到它，不要另建")
    if posting_date and posting_date > booked:
        # 官方核上即按流水日期写清算日，过账日晚于扣款日会让凭证还没入账就被标为清算（官方手工清算也不许）。
        raise FundsRefused("过账日不能晚于银行扣款日")
    when = (posting_date or booked).isoformat()
    return dict(action="fee_entry", company=company, bank_transaction=bank_transaction,
                bank_account=bank["name"], funds_account=bank["account"], fee_account=fee_account,
                amount=exact(withdrawal), currency=transaction.get("currency"), posting_date=when,
                reference=transaction.get("reference_number") or transaction.get("transaction_id") or bank_transaction)


async def fee_entry_apply(erp, preview: dict) -> dict:
    await _need(erp, "Journal Entry", "create", "submit")
    await _need(erp, "Bank Transaction", "write")
    await erp.call("erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.create_journal_entry_bts",
                   bank_transaction_name=preview["bank_transaction"], reference_number=str(preview["reference"])[:140],
                   reference_date=preview["posting_date"], posting_date=preview["posting_date"],
                   entry_type="Journal Entry", second_account=preview["fee_account"])
    transaction = await _load_transaction(erp, preview["bank_transaction"])
    vouchers = [row.get("payment_entry") for row in (transaction or {}).get("payment_entries") or []
                if row.get("payment_document") == "Journal Entry"]
    # 回读见到凭证且流水核平才算记成；否则照实说没记成，交经办人在对账工具里看。
    recorded = bool(vouchers) and not money((transaction or {}).get("unallocated_amount"))
    return dict(status="recorded" if recorded else "not_recorded", documents=vouchers,
                bank_transaction=preview["bank_transaction"],
                transaction_status=(transaction or {}).get("status"),
                unallocated=exact(money((transaction or {}).get("unallocated_amount"))))


async def _transfer_allocations(erp, payment_entry: str) -> tuple[dict[str, Decimal], str]:
    """这张付款单在各公司银行账户的已核额（所有已提交流水合计）和已核流水的最晚日期，分次核也能认出已核的一侧。"""
    rows = await _get_list(erp, "Bank Transaction", fields=["name", "bank_account", "date",
                                                             "`tabBank Transaction Payments`.allocated_amount as allocated"],
                           filters=[["Bank Transaction Payments", "payment_document", "=", "Payment Entry"],
                                    ["Bank Transaction Payments", "payment_entry", "=", payment_entry],
                                    ["docstatus", "=", 1]])
    totals: dict[str, Decimal] = {}
    for row in rows:
        totals[row["bank_account"]] = totals.get(row["bank_account"], Decimal(0)) + money(row.get("allocated"))
    return totals, max((str(row.get("date") or "")[:10] for row in rows), default="")


async def _voucher_bank_amounts(erp, doctype: str, voucher: str) -> dict[str, Decimal]:
    """凭证在各科目的过账额，取法同官方核流水（逐行 |贷−借| 按科目原币相加）：扣款、手续费和三位小数都按账本原值。"""
    rows = await _get_list(erp, "GL Entry", fields=["account", "debit_in_account_currency",
                                                     "credit_in_account_currency"],
                           filters=[["voucher_type", "=", doctype], ["voucher_no", "=", voucher],
                                    ["is_cancelled", "=", 0]])
    amounts: dict[str, Decimal] = {}
    for row in rows:
        amounts[row["account"]] = amounts.get(row["account"], Decimal(0)) + abs(
            money(row.get("credit_in_account_currency")) - money(row.get("debit_in_account_currency")))
    return amounts


async def transfer_preview(erp, *, company: str, payment_entry: str, transactions: list[str]) -> dict:
    """一张内部划转付款单对两侧银行流水。两侧都须是独立银行类科目、各有唯一公司银行账户；
    每侧按已核额算剩余，本次流水方向、金额、币种和剩余可核额都对才可核。"""
    entry = await erp.get("Payment Entry", payment_entry, live=True)
    if entry.get("payment_type") != "Internal Transfer" or entry.get("docstatus") != 1 or entry.get("company") != company:
        raise FundsRefused("只核本公司已提交的内部划转付款单")
    names = [str(name).strip() for name in transactions if str(name).strip()]
    if len(set(names)) != len(names) or len(names) > 2:
        raise FundsRefused("每侧最多一条流水，不能重复")
    loaded = {name: await _load_transaction(erp, name) for name in names}
    invalid = [name for name, row in loaded.items() if row is None]
    allocations, latest_allocated = await _transfer_allocations(erp, payment_entry)
    # 每侧应核额取付款单在该科目的总账原值：有扣款时付出方实扣的是付出额加扣款，不是表头付出额。
    posted = await _voucher_bank_amounts(erp, "Payment Entry", payment_entry)
    sides = [dict(side="from", account=entry.get("paid_from"), amount=posted.get(entry.get("paid_from"), Decimal(0)),
                  currency=entry.get("paid_from_account_currency"), field="withdrawal", other="deposit"),
             dict(side="to", account=entry.get("paid_to"), amount=posted.get(entry.get("paid_to"), Decimal(0)),
                  currency=entry.get("paid_to_account_currency"), field="deposit", other="withdrawal")]
    plan, blocked = [], []
    for side in sides:
        account = await _account(erp, side["account"])
        bank = await _bank_account_for(erp, company, side["account"])
        if account.get("account_type") != "Bank" or bank is None:
            blocked.append(f"{side['side']}：不是有唯一公司银行账户的银行类科目")
        if side["amount"] <= 0:
            blocked.append(f"{side['side']}：付款单在该科目没有过账额")
        done = allocations.get(bank["name"], Decimal(0)) if bank else Decimal(0)
        remaining = side["amount"] - done
        problems, transaction = [], None
        if remaining > 0 and bank is not None:
            candidates = [name for name, row in loaded.items() if row and row.get("bank_account") == bank["name"]]
            transaction = loaded[candidates[0]] if len(candidates) == 1 else None
            if transaction is None:
                problems.append("该侧流水未到、未提交或给错账户")
            else:
                # 原值精确比较，不取到分：三位小数币种差 0.003 也算不一致。
                if money(transaction.get(side["field"])) != remaining or money(transaction.get(side["other"])):
                    problems.append("流水方向或金额与该侧未核额不一致")
                if transaction.get("currency") and transaction.get("currency") != side["currency"]:
                    problems.append("流水币种与付款单不一致")
                if money(transaction.get("unallocated_amount")) != remaining:
                    problems.append("流水剩余可核额与该侧未核额不一致")
                if str(transaction.get("date") or "")[:10] < str(entry.get("posting_date") or "")[:10]:
                    # 官方按流水日期写清算日，早于付款单过账日就是还没入账先清算（官方手工清算也不许）。
                    problems.append("流水日期早于付款单过账日，请在对账工具核")
                if latest_allocated and str(transaction.get("date") or "")[:10] < latest_allocated:
                    # 官方清算日取最后核上那条流水的日期：另一侧已按更晚的日子核过，再核这条会把清算日记早。
                    problems.append("这条流水早于另一侧已核的到账日，核上会把清算日记早，请在对账工具核")
        elif remaining < 0:
            problems.append("该侧已核超过付款单金额")
        plan.append(dict(side=side["side"], account=side["account"], amount=exact(side["amount"]),
                         bank_account=bank["name"] if bank else None, allocated=exact(done),
                         remaining=exact(max(remaining, Decimal(0))), done=remaining == 0 and side["amount"] > 0,
                         bank_transaction=transaction["name"] if transaction else None,
                         transaction_date=str(transaction.get("date") or "")[:10] if transaction else "",
                         problems=problems))
    ready = [] if blocked else [row["side"] for row in plan if not row["done"] and not row["problems"]]
    return dict(action="transfer_reconcile", company=company, payment_entry=payment_entry,
                clearance_date=entry.get("clearance_date"), latest_allocated=latest_allocated, sides=plan,
                blocked=blocked, invalid_transactions=invalid,
                ready=ready, pending=[row["side"] for row in plan if not row["done"] and row["side"] not in ready])


async def transfer_apply(erp, preview: dict, *, user: str) -> dict:
    """只核预览里合格的侧；核完按账本回读定状态。没核平的留单边待核交值班，不强填清算日。"""
    key = f"funds-transfer:{preview['payment_entry']}"
    failures = []
    # 官方清算日取最后核上那条流水的日期：先核日期早的、后核晚的，清算日才落在钱真正到齐的那天。
    for side in sorted(preview["sides"], key=lambda row: row.get("transaction_date") or ""):
        if side["side"] in preview["ready"]:
            # 两侧是两次官方请求：一侧被拒（如该流水无写权）不中断，照样回读并留待办。
            try:
                await _reconcile(erp, side["bank_transaction"], "Payment Entry", preview["payment_entry"],
                                 money(side["remaining"]))
            except (LedgerError, LedgerUnavailable, PermissionError) as exc:
                failures.append(f"{side['side']}：{str(exc)[:120]}")
    after = await transfer_preview(erp, company=preview["company"], payment_entry=preview["payment_entry"],
                                   transactions=[side["bank_transaction"] for side in preview["sides"]
                                                 if side["bank_transaction"]])
    both = not after["blocked"] and all(side["done"] for side in after["sides"])
    cleared = str(after.get("clearance_date") or "")[:10]
    # 以前分次核时先核的是日期晚的一侧，官方会把清算日记成早的那天；不改它，留给值班在对账工具里核。
    early = both and (not cleared or cleared < (after.get("latest_allocated") or ""))
    reconciled = both and not early
    todo = None
    if reconciled:
        await _close_todos(erp, key)
    else:
        reasons = "；".join([*after["blocked"], *failures, *(f"{row['side']}：{'、'.join(row['problems']) or '未核足'}"
                                                  for row in after["sides"] if not row["done"]),
                            *([f"清算日 {cleared or '未填'} 早于到账日 {after.get('latest_allocated')}，请在对账工具核"]
                              if early else [])])
        todo = await _ensure_todo(erp, key=key, user=user, doctype="Payment Entry", name=preview["payment_entry"],
                                  description=f"内部划转待核：{reasons}"[:500])
    return dict(status="reconciled" if reconciled else "pending_review", sides=after["sides"], blocked=after["blocked"],
                failures=failures,
                pending_todo=todo, clearance_date=after["clearance_date"])
