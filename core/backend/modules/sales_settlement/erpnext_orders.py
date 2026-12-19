"""销售订单（客户订单，如客户邮件订单）写进 ERPNext 原生 ``Sales Order``；和销售行、收款共用同一个账本连接和一次请求口子。

来源：11-14 销售切换包 #2223 拆出另存的订单段（codex-scratch/erpnext-cut2-sales/orders-segment.patch），T2 接回主线。
一张客户订单一张销售订单，每行带客户订单行号、交货批次（扩展包自定义栏位），整单客户订单号写原生 ``po_no``。
改行数量、单价走原生改行；关单、重开走原生关单；结构变了才作废重开。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from .erpnext_ledger import Ledger, LedgerError, LedgerRef, digest

_SAME_FIELDS = ("item_code", "description", "uom", "delivery_date", "bizhub_customer_order_line", "bizhub_customer_delivery_batch")


def _description(product: Any, spec_hint: Any) -> str:
    return " · ".join(str(value) for value in (product, spec_hint) if value)


async def put_order(ledger: Ledger, identity: str, customer: str, lines: list[Mapping[str, Any]], *,
                    closed: bool = False, prior_lines=()) -> LedgerRef:
    """记一张多行订单；内容没变零写入。"""

    found = await ledger.current("Sales Order", identity)
    old = await ledger.erp.get("Sales Order", found["name"]) if found else None
    items: list[dict[str, Any]] = []
    actions = await ledger._ensure_actions(customer=customer)
    company = await ledger.erp.get("Company", ledger.config.company)
    for line in lines:
        if existing := line.get("_existing"):
            # 订单上原有、这次不动的行照原样带上（货品、说明、数量、单价、交期、来源明细键都不改）。
            items.append({key: existing.get(key) for key in (
                "item_code", "description", "uom", "qty", "rate", "price_list_rate", "conversion_factor", "delivery_date",
                "warehouse", "bizhub_customer_order_line", "bizhub_customer_delivery_batch", "bizhub_line_key")})
            continue
        quantity = Decimal(str(line["planned_quantity"]))
        if quantity <= 0:
            raise LedgerError("计划数量必须大于零；整单取消或关单须走对应动作")
        item = line.get("_item")
        if item:
            # 企业给的货品（和发货单行同一个库存货品、单位、换算，发货单行才挂得上这一行），货品主数据归库存那边建。
            code, product, unit = item["item_code"], item["item_name"], item["uom"]
        else:
            # 没对上库存货品不另造货品（按品名建的笼统货品挂不上发货单行，明细就丢了）：拦下交值班台补货品对照。
            raise LedgerError("订单行没对上库存货品，不能按品名另建货品："
                              + _description(line.get("product_name") or "未标货品", line.get("spec_hint")))
        price = float(Decimal(str(line.get("unit_price") or 0)))
        items.append({"item_code": code, "description": line.get("description") or _description(product, line.get("spec_hint")),
                      "uom": unit, "qty": float(quantity), "rate": price, "price_list_rate": price,
                      **({"conversion_factor": float(item["conversion_factor"])} if item and item.get("conversion_factor") else {}),
                      "delivery_date": str(line["business_date"]), "warehouse": company.get("default_warehouse"),
                      "bizhub_customer_order_line": str(line.get("order_line") or ""),
                      "bizhub_customer_delivery_batch": str(line.get("batch_no") or ""),
                      **({"bizhub_line_key": str(line["line_source"])} if line.get("line_source") else {})})
    comparable = [dict(item) for item in old["items"]] if old else []
    # 原生改行会清空描述；按上一份决定里的品名规格比，不因显示字段被清空就作废重开整单。
    for item, prior in zip(comparable, prior_lines):
        if not item.get("description"):
            item["description"] = _description(prior.get("product_name") or "未标货品", prior.get("spec_hint"))
    same_shape = old is not None and old["customer"] == customer and len(old["items"]) == len(items) and all(
        all(str(a.get(key) or "") == str(b.get(key) or "") for key in _SAME_FIELDS) for a, b in zip(comparable, items))
    changed = same_shape and any(Decimal(str(a[key])) != Decimal(str(b[key]))
                                 for a, b in zip(old["items"], items) for key in ("qty", "rate"))
    reopening = old is not None and old.get("status") == "Closed" and (not closed or not same_shape or changed)
    if reopening:
        actions.append({"op": "reopen_order", "doctype": "Sales Order", "name": old["name"]})
    if same_shape:
        po_no = str(lines[0].get("order_no") or "")
        if str(old.get("po_no") or "") != po_no:
            # 客户订单号是订单头的栏，原生销售订单提交后可改：只改它就在原单上改，不作废重开、不当没变。
            actions.append({"op": "set", "doctype": "Sales Order", "name": old["name"], "values": {"po_no": po_no}})
        if changed:
            actions.append({"op": "order_items", "doctype": "Sales Order", "name": old["name"],
                            "items": [{"docname": a["name"], "qty": b["qty"], "rate": b["rate"]}
                                      for a, b in zip(old["items"], items)]})
        if closed and (old.get("status") != "Closed" or reopening):
            actions.append({"op": "close_order", "doctype": "Sales Order", "name": old["name"]})
        await ledger._run(actions)
        return LedgerRef("Sales Order", old["name"], old["bizhub_source_key"], identity)
    if old:
        actions.append({"op": "cancel", "doctype": "Sales Order", "name": old["name"]})
    key = await ledger._fresh_key("Sales Order", f"{identity}:{digest({'customer': customer, 'items': items})}")
    ref = ledger._new_ref("order")
    # 计划行上的说明（如交期是补的）写进订单说明，注明是哪一行；原生订单行没有另外的说明栏，品名描述又是认行用的。
    notes = [f"订单行 {line.get('order_line') or '-'} 批次 {line.get('batch_no') or '-'}：{line['delivery_date_note']}"
             for line in lines if line.get("delivery_date_note")]
    doc = {"customer": customer, "company": ledger.config.company, **({"terms": "\n".join(notes)} if notes else {}),
           "transaction_date": str(old["transaction_date"]) if old else min(
               str(row.get("order_date") or row["business_date"]) for row in lines),
           "delivery_date": max(str(item["delivery_date"]) for item in items), "po_no": str(lines[0].get("order_no") or ""),
           "bizhub_source_key": key, "items": items, "ignore_pricing_rule": 1, "taxes": [], "taxes_and_charges": ""}
    if old:
        doc["amended_from"] = old["name"]
    actions.append({"op": "submit", "doctype": "Sales Order", "ref": ref, "doc": doc})
    if closed:
        actions.append({"op": "close_order", "doctype": "Sales Order", "name": f"${ref}"})
    created = await ledger._run(actions)
    return LedgerRef("Sales Order", created.get(ref, f"${ref}"), key, identity)


def order_needs_closing(doc: Mapping[str, Any] | None) -> bool:
    """计划一行都不剩时这张订单要不要关：只有还有没发的货（计划取消、明说剩下的不要了）才关。

    全发完的不关：交给 ERPNext 自带的状态走“待开票”→“已完成”，关了以后开票会被原生挡住。
    """
    return (doc is not None and doc.get("status") not in ("Closed", "Completed")
            and float(doc.get("per_delivered") or 0) < 100)


async def close_order_if_open(ledger: Ledger, identity: str) -> None:
    """计划一行都不剩：这张订单还有没发的货就关单（原生关单，不作废，已有的发货、开票照留）；全发完的照原样留着。"""
    found = await ledger.current("Sales Order", identity)
    if found and order_needs_closing(await ledger.erp.get("Sales Order", found["name"])):
        await ledger._run([{"op": "close_order", "doctype": "Sales Order", "name": found["name"]}])


# ------------------------------------------------------------------ 期初未开票（T2：切换前已发、还没开票的货）

def _opening_doc(ledger: Ledger, customer: str, line: Mapping[str, Any], warehouse: Any) -> dict[str, Any]:
    day = str(line["posting_date"])
    rate = float(Decimal(str(line["rate"])))
    # 销售收入含税整笔记、不拆增值税（A1 第 2 条）：单价就是含税价，不带税表。
    return {
        "customer": customer, "company": ledger.config.company, "transaction_date": day, "delivery_date": day,
        # 货早已发走：原生“不出发货单”，订单只待开票、不动库存；开票进度由 ERPNext 按订单行记。
        "skip_delivery_note": 1, "po_no": str(line.get("po_no") or "期初未开票"), "terms": str(line.get("note") or ""),
        "ignore_pricing_rule": 1, "taxes_and_charges": "", "taxes": [],
        "items": [{"item_code": line["item_code"], "description": str(line.get("description") or line["item_name"]),
                   "uom": line["uom"], "conversion_factor": 1, "qty": float(Decimal(str(line["quantity"]))),
                   "rate": rate, "price_list_rate": rate, "delivery_date": day, "warehouse": warehouse}],
    }


def _same_opening(doc: Mapping[str, Any], want: Mapping[str, Any]) -> bool:
    have, line = (doc.get("items") or [{}]), want["items"][0]
    return (len(have) == 1 and all(str(have[0].get(key)) == str(line[key]) for key in ("item_code", "uom"))
            and Decimal(str(have[0]["qty"])) == Decimal(str(line["qty"])) and Decimal(str(have[0]["rate"])) == Decimal(str(line["rate"]))
            and str(doc.get("transaction_date")) == want["transaction_date"] and str(doc.get("terms") or "") == want["terms"]
            and not doc.get("taxes"))


async def opening_order_state(ledger: Ledger, identity: str, customer: str, line: Mapping[str, Any]) -> dict[str, Any]:
    """只读：这一行期初未开票该怎样（建 / 不动 / 重开），以及账本上现在那张。"""
    found = await ledger.current("Sales Order", identity)
    doc = await ledger.erp.get("Sales Order", found["name"]) if found else None
    company = await ledger.erp.get("Company", ledger.config.company)
    want = _opening_doc(ledger, customer, line, company.get("default_warehouse"))
    action = "create" if doc is None else "none" if _same_opening(doc, want) else "reissue"
    if action == "reissue" and Decimal(str(doc.get("per_billed") or 0)) > 0:
        raise LedgerError(f"期初未开票订单 {doc['name']} 已经开过票，不能整张重开，须交人核对")
    return {"action": action, "order": (doc or {}).get("name"), "want": want, "doc": doc}


async def put_opening_order(ledger: Ledger, identity: str, customer: str, line: Mapping[str, Any]) -> LedgerRef:
    """记一张期初未开票订单（一个品种一张、一行）；内容没变零写入，变了且还没开过票就作废重开。"""
    state = await opening_order_state(ledger, identity, customer, line)
    doc = state["doc"]
    if state["action"] == "none":
        return LedgerRef("Sales Order", doc["name"], doc["bizhub_source_key"], identity)
    actions = await ledger._ensure_actions(customer=customer)
    if doc is not None:
        actions.append({"op": "cancel", "doctype": "Sales Order", "name": doc["name"]})
    want = dict(state["want"])
    want["bizhub_source_key"] = await ledger._fresh_key("Sales Order", f"{identity}:{digest(want)}")
    if doc is not None:
        want["amended_from"] = doc["name"]
    ref = ledger._new_ref("opening")
    actions.append({"op": "submit", "doctype": "Sales Order", "ref": ref, "doc": want})
    created = await ledger._run(actions)
    return LedgerRef("Sales Order", created.get(ref, f"${ref}"), want["bizhub_source_key"], identity)


# ------------------------------------------------------------------ 发货单（T2：出货记原生发货单，发票从发货单开）


async def delivery_rows(ledger: Ledger, label: str, customer: str) -> list[dict[str, Any]]:
    """这张销售单据出给这个客户、已提交的发货单行（库存写入记的，来源键按库存那套：``bos:inventory:move:<来源>:``）。"""

    from backend.modules.inventory.public.erpnext import LINE_FIELD, NAMESPACE, source_identity

    child = "`tabDelivery Note Item`"
    fields = ["name", "customer", "bizhub_source_key"] + [f"{child}.{key} as {key}" for key in (
        "item_code", "item_name", "qty", "uom", "conversion_factor", "rate", "batch_no", "warehouse",
        "bizhub_no_vat_invoice", LINE_FIELD)] + [f"{child}.name as dn_detail"]
    rows = await ledger.erp.list("Delivery Note", fields=fields, filters=[
        ["company", "=", ledger.config.company], ["docstatus", "=", 1], ["is_return", "=", 0], ["customer", "=", customer],
        ["bizhub_source_key", "like", f"{NAMESPACE}:move:{source_identity(label)}:%"]])
    return [row for row in rows if row.get("dn_detail")]


def delivery_item_key(line_key: str | None) -> str | None:
    """合并出货的行键以库存货品键开头，逐块出货的行键只有块号。"""
    item_key, separator, _ = str(line_key or "").partition(":")
    return item_key if separator else None


def delivered_line_items(rows: list[Mapping[str, Any]], amount: Decimal) -> tuple[Decimal, str, tuple[dict[str, Any], ...]]:
    """这条销售行认到的发货单行 → 发票行（连回 ``delivery_note``、``dn_detail``）；金额按数量摊到统一单价。
    返回（总数量, 单位, 发票行）。单位不一致说明认错了行，拦住不猜。"""

    units = {str(row["uom"]) for row in rows}
    if len(units) != 1:
        raise LedgerError("发货单行单位不一，认不出这条销售按什么开票")
    total = sum((Decimal(str(row["qty"])) for row in rows), Decimal(0))
    if total <= 0:
        raise LedgerError("发货单行数量为零，不能开票")
    rate = (amount / total).quantize(Decimal("0.000001"))
    items = tuple({"item_code": row["item_code"], "description": str(row.get("item_name") or row["item_code"]),
                   "item_name": str(row.get("item_name") or row["item_code"]),
                   "qty": float(Decimal(str(row["qty"]))), "uom": row["uom"],
                   "conversion_factor": float(Decimal(str(row.get("conversion_factor") or 1))),
                   "rate": float(rate), "price_list_rate": float(rate), "batch_no": row.get("batch_no") or "",
                   "delivery_note": row["name"], "dn_detail": row["dn_detail"]} for row in rows)
    return total, units.pop(), items
