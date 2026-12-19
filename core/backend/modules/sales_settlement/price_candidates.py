"""消息没写价的出货：从 ERPNext 摆价格候选给读单模型挑（总管 11-18 定：按什么价算，代码只摆候选，模型来选）。

候选只有三种，全读 ERPNext、不读本地老表、不另存：
- 这家客户的价目表价（销售默认价目表上带这家客户的货品价，第 3 步把客户默认价搬进来的就是这些）；
- 同客户最近一次有效销售单上的价（每个货品取开单日期最近的一行，不晚于这次出货日期）；
- 通用价（销售默认价目表上不带客户的货品价，如按克计价的标准毛坯品）。
模型对着货品名、单位挑最可能的一个，在备注写为什么，标“估价”；都不合适就不填价、交值班台问价。
代码不在这里替模型选，也不按先后自动兜底。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Callable

from .buyer_prices import item_price_is_valid, selling_price_list
from .erpnext_ledger import Ledger

MAX_CANDIDATES = 30


async def sales_price_candidates(*, customer: str, business_date: date | str | None = None,
                                 item_price_to_deal: Callable[[Decimal], Decimal] = lambda price: price) -> dict[str, Any]:
    """返回 {"customer", "rows": [{kind, item_code, item_name, uom, rate, date?, document?}], "empty_reason"}。读不到账本照常报错。"""

    customer = str(customer or "").strip()
    if not customer:
        return {"customer": "", "rows": [], "empty_reason": "customer_unresolved"}
    ledger = Ledger.open()
    try:
        price_list = await selling_price_list(ledger) or "Standard Selling"
        listed = await ledger.erp.list("Item Price", fields=[
            "item_code", "item_name", "uom", "price_list_rate", "customer", "valid_from", "valid_upto",
        ], filters=[
            ["price_list", "=", price_list], ["selling", "=", 1],
        ])
        recent = await ledger.erp.list("Sales Invoice", fields=[
            "name", "posting_date", "`tabSales Invoice Item`.item_code as item_code",
            "`tabSales Invoice Item`.item_name as item_name", "`tabSales Invoice Item`.uom as uom",
            "`tabSales Invoice Item`.rate as rate"], filters=[
            ["company", "=", ledger.config.company], ["customer", "=", customer], ["docstatus", "=", 1],
            ["is_return", "=", 0], *([["posting_date", "<=", str(business_date)]] if business_date else [])],
            order_by="posting_date desc, creation desc")
    finally:
        await ledger.close()
    rows: list[dict[str, Any]] = []
    on = str(business_date or date.today())
    listed = [row for row in listed if row.get("price_list_rate") is not None and item_price_is_valid(row, on)]
    for row in listed:
        if row.get("customer") == customer:
            rows.append({"kind": "客户价目表价", "item_code": row["item_code"], "item_name": row.get("item_name"),
                         "uom": row.get("uom"), "rate": float(item_price_to_deal(Decimal(str(row["price_list_rate"]))))})
    seen: set[str] = set()
    for row in recent:
        code = str(row.get("item_code") or "")
        if not code or code in seen or not row.get("rate"):
            continue
        seen.add(code)
        rows.append({"kind": "同客户最近成交价", "item_code": code, "item_name": row.get("item_name"), "uom": row.get("uom"),
                     "rate": row.get("rate"), "date": str(row.get("posting_date") or ""), "document": row["name"]})
    for row in listed:
        if not row.get("customer"):
            rows.append({"kind": "通用价", "item_code": row["item_code"], "item_name": row.get("item_name"),
                         "uom": row.get("uom"), "rate": float(item_price_to_deal(Decimal(str(row["price_list_rate"]))))})
    return {"customer": customer, "rows": rows[:MAX_CANDIDATES], "empty_reason": None if rows else "no_price_candidate"}


__all__ = ["sales_price_candidates"]
