"""客户默认价进 ERPNext 原生价目表（停掉两本账·销售的钱“准备好”第 3 步，T9 任务书第 2 条）。

- 用 ERPNext 现成的：销售默认价目表（Selling Settings 的 ``selling_price_list``）里的 ``Item Price``，
  带 ``customer`` 栏的是这家客户的价，不带的是通用价；发货单、订单、销售单按客户取价时 ERPNext 自己先找客户价、再找通用价。
  不给客户逐个挂 ``default_price_list``，不另建价目表。
- 价目表统一直接存最终成交价（与销售单收入不拆税一致），读单与发货兜底直读原价。货品用库存货品，单位用库存单位。
- 哪几条、多少钱、为什么带由企业参数 ``SalesSettlementPolicy.customer_prices`` 写明（带依据）；通用代码只照写，不判断。
- 决定包：预览（在 ERPNext 里真走一遍再整体回滚）→ 执行（一次请求，全成或全不成）→ 回读（价目表里每条是不是参数里的价）。
  已是目标价的零写入；同一客户同一货品已有别的价，改成参数里的价（原生“改一栏”）。
- 通用价只留参数里写明的（总管 11-18）：价目表里参数之外的通用价（ERPNext 按一笔成交自动记的，当通用价会给别的客户乱带价）
  按原生“有效期截止”（``valid_upto``）截到今天，从明天起不再带价；不删单据，留着可查。截止日不早于它自己的起效日（原生会拦）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Collection, Mapping

from backend.modules.platform.operations.public import expire_item_price_action

CUSTOMER_PRICES_PACK_VERSION = "sales_customer_prices.v1"
_RATE = Decimal("0.0001")


async def selling_price_list(ledger: Any) -> str:
    return str(await ledger.erp.read_method(
        "frappe.client.get_single_value", doctype="Selling Settings", field="selling_price_list",
    ) or "")


def item_price_is_valid(row: Mapping[str, Any], on: str) -> bool:
    return (not row.get("valid_from") or str(row["valid_from"]) <= on) and (
        not row.get("valid_upto") or str(row["valid_upto"]) >= on)


async def customer_item_prices(ledger: Any, price_list: str, customer: str, item_codes: Collection[str]) -> list[dict]:
    """定价前查当前价目，限定客户和货品，只认不限批次、装数的默认价。"""
    return await ledger.erp.list("Item Price", fields=[
        "name", "item_code", "uom", "price_list_rate", "valid_from", "valid_upto", "bizhub_source_key", "modified",
    ], filters=[
        ["price_list", "=", price_list], ["selling", "=", 1], ["customer", "=", customer],
        ["item_code", "in", sorted(item_codes)], ["batch_no", "is", "not set"],
        ["packing_unit", "=", 0],
    ], live=True)


def _rows() -> tuple[Mapping[str, Any], ...]:
    from .policy import settlement_policy

    return tuple(settlement_policy().customer_prices or ())


@dataclass(frozen=True)
class CustomerPricesPack:
    reviewer: str
    rows: tuple[Mapping[str, Any], ...]


async def derive_customer_prices_pack(*, reviewer: str) -> CustomerPricesPack:
    if not str(reviewer or "").strip():
        raise ValueError("reviewer required")
    return CustomerPricesPack(str(reviewer).strip(), _rows())


def _customer_filter(customer: str) -> list[str]:
    """通用价是 customer 栏空着的那条（ERPNext 存成空），按“没填”认，不按空字符串比。"""
    return ["customer", "=", customer] if customer else ["customer", "is", "not set"]


def _key(row: Mapping[str, Any]) -> tuple[str, str]:
    return str(row.get("customer") or ""), str(row["item_code"])


async def _plan(ledger: Any, pack: CustomerPricesPack) -> tuple[str, list[dict[str, Any]], list[str]]:
    """逐条比 ERPNext 现在的价：缺的建、价不同的改、一样的不动。只读。"""

    price_list = await selling_price_list(ledger)
    errors: list[str] = [] if price_list else ["selling_price_list_missing"]
    seen: set[tuple[str, str]] = set()
    plan = []
    for row in pack.rows:
        customer, item_code = _key(row)
        if (customer, item_code) in seen:
            errors.append(f"duplicate:{customer or '通用'}:{item_code}")
            continue
        seen.add((customer, item_code))
        rate = Decimal(str(row["rate"])).quantize(_RATE)
        if rate <= 0:
            errors.append(f"rate_not_positive:{customer or '通用'}:{item_code}")
        items = await ledger.erp.list("Item", fields=["name", "stock_uom", "is_stock_item", "is_sales_item", "disabled"],
                                      filters=[["name", "=", item_code]])
        if not items:
            errors.append(f"item_missing:{item_code}")
            continue
        item = items[0]
        if not item.get("is_stock_item") or not item.get("is_sales_item") or item.get("disabled"):
            errors.append(f"item_not_sellable_stock:{item_code}")
        if customer and not await ledger.erp.list("Customer", fields=["name"], filters=[["name", "=", customer], ["disabled", "=", 0]]):
            errors.append(f"customer_missing:{customer}")
        found = await ledger.erp.list("Item Price", fields=["name", "price_list_rate", "uom", "valid_from"], filters=[
            ["price_list", "=", price_list], ["item_code", "=", item_code], _customer_filter(customer),
            ["uom", "=", item["stock_uom"]]])
        current = found[0] if len(found) == 1 else None
        if len(found) > 1:
            errors.append(f"several_prices:{customer or '通用'}:{item_code}")
        entry = {"customer": customer, "item_code": item_code, "item": str(row.get("item") or ""), "uom": item["stock_uom"],
                 "rate": rate, "valid_from": str(row["valid_from"]), "basis": str(row.get("basis") or ""),
                 "current": None if current is None else Decimal(str(current["price_list_rate"])).quantize(_RATE),
                 "name": None if current is None else current["name"]}
        entry["action"] = ("ensure" if current is None else
                           "unchanged" if entry["current"] == rate and str(current.get("valid_from") or "") == entry["valid_from"]
                           else "set")
        plan.append(entry)
    if price_list:
        # 参数之外、还有效的通用价：截止到今天（起效日在今天之后的截到起效日那天）
        today = date.today().isoformat()
        for row in await ledger.erp.list("Item Price", fields=["name", "item_code", "item_name", "price_list_rate", "uom",
                                                               "valid_from", "valid_upto"],
                                         filters=[["price_list", "=", price_list], ["customer", "is", "not set"]]):
            if ("", str(row["item_code"])) in seen:
                continue
            upto = str(row.get("valid_upto") or "")
            if upto and upto <= today:
                continue
            plan.append({"customer": "", "item_code": row["item_code"], "item": str(row.get("item_name") or ""),
                         "uom": row.get("uom"), "rate": None, "valid_from": str(row.get("valid_from") or ""),
                         "basis": "参数之外的通用价（成交时自动记的），截止不再带价",
                         "current": Decimal(str(row.get("price_list_rate") or 0)).quantize(_RATE), "name": row["name"],
                         "valid_upto": max(today, str(row.get("valid_from") or "")[:10]), "action": "expire"})
    return price_list, plan, errors


def _actions(price_list: str, plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
    actions = []
    for entry in plan:
        if entry["action"] == "expire":
            actions.append(expire_item_price_action(entry["name"], valid_upto=entry["valid_upto"], note=entry["basis"]))
            continue
        values = {"price_list_rate": float(entry["rate"]), "valid_from": entry["valid_from"], "note": entry["basis"]}
        if entry["action"] == "ensure":
            # 原生 Item Price 名字是随机号：按“价目表＋货品＋客户＋单位”认（ERPNext 自己也按这几样查重）。
            _field, operator, value = _customer_filter(entry["customer"])
            actions.append({"op": "ensure", "doctype": "Item Price", "name": {
                "price_list": price_list, "item_code": entry["item_code"], "uom": entry["uom"],
                "customer": value if operator == "=" else ["is", "not set"], **(entry.get("identity") or {})},
                "doc": {"price_list": price_list, "item_code": entry["item_code"], "customer": entry["customer"] or None,
                        "uom": entry["uom"], **values,
                        **({"bizhub_source_key": entry["source_key"]} if entry.get("source_key") else {})}})
        elif entry["action"] == "set":
            actions.append({"op": "set", "doctype": "Item Price", "name": entry["name"], "values": values,
                            **({"expected_modified": entry["modified"]} if entry.get("modified") else {})})
    return actions


@dataclass(frozen=True)
class CustomerPriceChange:
    price_list: str
    customer: str
    day: str
    rows: list[dict[str, Any]]


async def apply_customer_price_change(change: CustomerPriceChange) -> None:
    """执行已核定来源的日常价目修改，并回读这一次的货品价。"""
    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.platform.operations.public import LedgerError

    from .erpnext_ledger import Ledger

    actions = _actions(change.price_list, change.rows)
    if not actions:
        return
    preview = is_preview_only()
    ledger = Ledger.open()
    try:
        await ledger.erp.apply(actions, preview=preview)
        if preview:
            return
        rows = await customer_item_prices(ledger, change.price_list, change.customer,
                                          {row["item_code"] for row in change.rows})
        for entry in change.rows:
            found = [row for row in rows if row["item_code"] == entry["item_code"] and row["uom"] == entry["uom"]
                     and item_price_is_valid(row, change.day)]
            if (len(found) != 1 or found[0].get("bizhub_source_key") != entry["source_key"]
                    or Decimal(str(found[0]["price_list_rate"])).quantize(_RATE) != entry["rate"]):
                raise LedgerError("客户默认价回读不一致，请刷新并核对价目表")
    finally:
        await ledger.close()


def _view(price_list: str, plan: list[dict[str, Any]], errors: list[str]) -> dict[str, Any]:
    return {"status": "blocked" if errors else "ready", "errors": errors, "pack_version": CUSTOMER_PRICES_PACK_VERSION,
            "price_list": price_list,
            "rows": [{key: str(value) if isinstance(value, Decimal) else value for key, value in entry.items() if key != "name"}
                     for entry in plan],
            "to_write": sum(entry["action"] != "unchanged" for entry in plan)}


async def preview_customer_prices_pack(pack: CustomerPricesPack) -> dict[str, Any]:
    """只算不存：逐条现在多少 → 改成多少；要写的在 ERPNext 里真走一遍再整体回滚，原生检查（查重、单位）这时就会拦。"""

    from .erpnext_ledger import Ledger

    ledger = Ledger.open()
    try:
        price_list, plan, errors = await _plan(ledger, pack)
        actions = _actions(price_list, plan)
        if actions and not errors:
            await ledger.erp.apply(actions, preview=True)
    finally:
        await ledger.close()
    return _view(price_list, plan, errors)


async def apply_customer_prices_pack(pack: CustomerPricesPack, *, confirmed: bool = False) -> dict[str, Any]:
    if not confirmed:
        return {"applied": False, "error": "customer_prices_pack_confirmation_required"}
    from .erpnext_ledger import Ledger

    ledger = Ledger.open()
    try:
        price_list, plan, errors = await _plan(ledger, pack)
        if errors:
            return {**_view(price_list, plan, errors), "applied": False}
        actions = _actions(price_list, plan)
        result = await ledger.erp.apply(actions, preview=False) if actions else {"status": "already_done"}
    finally:
        await ledger.close()
    return {"applied": True, "status": result.get("status"), "written": len(actions),
            "readback": await readback_customer_prices()}


async def readback_customer_prices() -> dict[str, Any]:
    """回读：参数里每一条在价目表里都有、价和起算日一样；另报价目表里参数之外的客户价（不动，只列出）。"""

    from .erpnext_ledger import Ledger

    pack = CustomerPricesPack("readback", _rows())
    ledger = Ledger.open()
    try:
        price_list, plan, errors = await _plan(ledger, pack)
        wanted = {(entry["customer"], entry["item_code"]) for entry in plan}
        others = [row for row in await ledger.erp.list(
            "Item Price", fields=["customer", "item_code", "price_list_rate", "uom"],
            filters=[["price_list", "=", price_list], ["customer", "is", "set"]])
            if (str(row.get("customer") or ""), row["item_code"]) not in wanted]
    finally:
        await ledger.close()
    problems = errors + [f"{entry['customer'] or '通用'} {entry['item'] or entry['item_code']}：价目表 {entry['current']}，应为 {entry['rate']}"
                         for entry in plan if entry["action"] not in ("unchanged", "expire")]
    problems += [f"通用 {entry['item'] or entry['item_code']}：参数之外的通用价 {entry['current']} 还有效，应截止"
                 for entry in plan if entry["action"] == "expire"]
    return {**_view(price_list, plan, errors), "problems": problems, "other_customer_prices": others,
            "ok": not problems}


__all__ = ["CUSTOMER_PRICES_PACK_VERSION", "CustomerPricesPack", "CustomerPriceChange",
           "apply_customer_price_change", "customer_item_prices", "item_price_is_valid", "selling_price_list",
           "derive_customer_prices_pack",
           "preview_customer_prices_pack", "apply_customer_prices_pack", "readback_customer_prices"]
