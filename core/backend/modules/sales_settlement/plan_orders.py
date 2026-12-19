"""销售计划 → 原生销售订单（T2）：一个客户订单号一张 ``Sales Order``，行对计划行（订单行 + 交货批次）。

计划直接记在订单上（拿掉老库第 1 块，11-29，见 :mod:`.sales_plan_source`），订单怎么写只在这里算：

- 写了客户订单号的：这张订单现有的行照原样留着，这次来的计划行按“订单行 + 批次”换掉同一行或加一行
  （:func:`sync_order_lines`）；一行都不剩、又还有没发的货才关单，全发完的交给 ERPNext 自带状态走到“待开票”“已完成”。
- 没写客户订单号的计划（微信下单群这类）一条计划一张订单，身份是计划的来源（:func:`sync_source_plan_order`）。
- 每行“来源明细键”（``bizhub_line_key``）记这一行计划从哪条来源来。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable, Mapping
from urllib.parse import quote

from .erpnext_ledger import Ledger, LedgerError, LedgerRef

ORDER_NAMESPACE = "bos:sales_plan:order"
SALES_PLAN_DOC_TYPE = "sales_plan"


def order_identity(party_id: int, order_no: str) -> str:
    return f"{ORDER_NAMESPACE}:{int(party_id)}:{quote(str(order_no).strip(), safe='')}"


async def _chosen_item(ledger: Ledger, code: str, unit: Any) -> dict[str, Any]:
    """读单选定的货品（#4070）：只查这一件在不在、停没停用、是不是库存货品，照它记行，不再按品名、规格文字另算货品编码。

    为什么：按文字算出来的编码，货品改过名就是一个不存在的号（663.1，#4063）；读单查到的就是账上那一件。
    单位用货品自己的库存单位、换算 1；按块下单的毛坯记“块”（发货时按实发克数改行，同企业那一处）。"""

    rows = await ledger.erp.list("Item", fields=["name", "item_name", "stock_uom", "disabled", "is_stock_item"],
                                 filters=[["name", "=", code]], live=True)
    found = rows[0] if rows else None
    if found is None or int(found.get("disabled") or 0) or not int(found.get("is_stock_item") or 0):
        raise LedgerError(f"订单行选的货品 {code} 在 ERPNext 里没有、已停用或不是库存货品，请选库存里在用的那一件")
    return {"item_code": found["name"], "item_name": found.get("item_name") or found["name"],
            "uom": "块" if str(unit or "").strip() == "块" else found["stock_uom"], "conversion_factor": 1}


async def _order_lines(db, ledger: Ledger, plan_lines: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """计划行 → 订单该有的行：数量为 0 的、关了的不进订单；读单选定了货品的照选定的核，没选的由企业按库存货品给。"""
    from .policy import settlement_policy

    output = []
    for line in plan_lines:
        if Decimal(str(line.get("planned_quantity") or 0)) <= 0 or line.get("closed"):
            continue
        code = str(line.get("item_code") or "").strip()
        stock = await settlement_policy().plan_order_item(db, line)
        item = await _chosen_item(ledger, code, line.get("planned_unit")) if code else stock
        if code and stock and stock["item_code"] != item["item_code"]:
            # 订单行和发货单行要是同一件货品，发货才挂得上订单行；两边不一致不猜哪边对，交人核对。
            raise LedgerError(f"订单行选的货品 {code} 和发货记库存用的 {stock['item_code']}（{stock.get('item_name') or ''}）"
                              "不是同一件，发货挂不上这一行，请核对选哪一件")
        output.append({**line, **({"_item": item} if item else {})})
    return output


async def sync_order_lines(db, ledger: Ledger, party_id: int, order_no: str,
                           lines: Iterable[Mapping[str, Any]]) -> LedgerRef | None:
    """按订单号那张订单：同订单行同批次的换成这次的计划行（关了的去掉），别的行照原样；零变化零写入。"""
    from .erpnext_orders import close_order_if_open, put_order
    from .ledger_documents import party_name

    def key(order_line, batch_no):
        return str(order_line or "").strip(), str(batch_no or "").strip()

    identity = order_identity(party_id, order_no)
    incoming = list(lines)
    replaced = {key(line.get("order_line"), line.get("batch_no")) for line in incoming}
    new = {key(line.get("order_line"), line.get("batch_no")): {**line, "order_no": order_no}
           for line in await _order_lines(db, ledger, incoming)}
    found = await ledger.current("Sales Order", identity)
    doc = await ledger.erp.get("Sales Order", found["name"]) if found else None
    # 行顺序照订单原样：同一行换成这次的（关了的去掉），新的一行排在后面；顺序不变原生才认得出“只改了数”。
    wanted = []
    for item in (doc or {}).get("items") or ():
        item_key = key(item.get("bizhub_customer_order_line"), item.get("bizhub_customer_delivery_batch"))
        if item_key not in replaced:
            wanted.append({"_existing": item, "order_no": order_no})
        elif item_key in new:
            # 同一行沿用订单上现有的说明（发货时可能已写进原下单块数），只按这次的数量、交期、单价改。
            wanted.append({**new.pop(item_key), **({"description": item["description"]} if item.get("description") else {})})
    wanted.extend(new.values())
    if not wanted:
        await close_order_if_open(ledger, identity)
        return None
    customer = doc["customer"] if doc else await party_name(db, party_id, incoming[0].get("customer_name"))
    return await put_order(ledger, identity, customer, wanted)


def source_order_identity(source_kind: str, source_ref: str) -> str:
    """没写客户订单号的计划（微信下单群这类）一条计划一张订单，订单的身份是计划的来源。

    微信消息来源认作消息那一行（``wechat_messages``）：11-25 整库搬迁按消息写的订单
    （来源键 ``opening:wechat_messages:<消息号>:…``）由账本按同一条老行认回，同一条消息不会再建第二张。"""
    from backend.kernel.runtime.public import legacy_row_ref, source_document_ref

    if source_kind == "msg" and str(source_ref).isdecimal():
        return legacy_row_ref("wechat_messages", int(source_ref))
    return source_document_ref(SALES_PLAN_DOC_TYPE, source_kind, source_ref)


async def sync_source_plan_order(db, ledger: Ledger, *, source_kind: str, source_ref: str,
                                 lines: Iterable[Mapping[str, Any]]) -> LedgerRef | None:
    """没写客户订单号的一条计划写成一张订单（零变化零写入）；行都不剩、又还有没发的货才关单。

    ``lines`` 是这张计划单现在的行（作废时传空）；行上写了订单号的不归这里，按订单号那张写。"""
    from .erpnext_orders import close_order_if_open, put_order
    from .ledger_documents import party_name

    identity = source_order_identity(source_kind, source_ref)
    lines = await _order_lines(db, ledger, [line for line in lines if not str(line.get("order_no") or "").strip()])
    party_id = next((line.get("customer_party_id") for line in lines if line.get("customer_party_id")), None)
    if not lines or party_id is None:
        await close_order_if_open(ledger, identity)
        return None
    found = await ledger.current("Sales Order", identity)
    doc = await ledger.erp.get("Sales Order", found["name"]) if found else None
    if doc is not None and float(doc.get("per_delivered") or 0) > 0:
        # 已经发过货的订单由发货单记已发（按块下单的那行发货时已按实发改过行）：计划再存一遍不重写、不作废它。
        return LedgerRef("Sales Order", doc["name"], doc["bizhub_source_key"], identity)
    customer = await party_name(db, int(party_id), lines[0].get("customer_name"))
    return await put_order(ledger, identity, customer, lines)


async def plan_order_links(db, ledger: Ledger, lines, *, label: str) -> dict[int, dict[str, Any]]:
    """用模型给的订单号、NUM 核对原生订单行。认不上或装不下时把客户还开的批次交值班台。"""
    from .ledger_documents import party_name
    from .policy import settlement_policy

    policy = settlement_policy()
    plans = await policy.sales_plan_lines(db, lines)
    # 读单没挑计划、也不按订单号认的出货（换货照旧不挂）。为什么：若同一客户此前刚记了按计划的订单，
    # 而发货读单没挑计划，代码直接整条跳过不挂也不报，结果订单一直显示逾期、挂着预留，总监照账答错。ERPNext 自带的“发货必须有销售订单”（Selling Settings so_required）
    # 是全局开关、发货单没有按客户的例外，会把换货、样品这类本就没订单的出货一起拦掉，所以不用它。
    # 这里只做防线：客户还有开着的、按计划记的订单行（没客户订单号的那种），就不挂、交值班台核是不是漏挑了计划；
    # 挑哪一行、挂不挂由值班台对着原单判断（所有者 12-04：代码列候选，判断交模型）。
    loose = {index: int(line["customer_party_id"]) for index, line in enumerate(lines)
             if index not in plans and line.get("customer_party_id") and line.get("commercial_purpose") != "replacement"}
    if not plans and not loose:
        return {}
    customers = {party_id: await party_name(db, party_id)
                 for party_id in sorted({p["party_id"] for p in plans.values()} | set(loose.values()))}
    rows = await read_order_fulfilment(customers=customers.values(), ledger=ledger, live=True)
    profiles = {row["name"]: row for row in await ledger.erp.list("Customer", fields=[
        "name", "bizhub_short_delivery_tolerance_g", "bizhub_over_delivery_by_grams", "bizhub_over_delivery_g",
    ], filters=[["name", "in", sorted(set(customers.values()))]], live=True)}
    own = await _own_deliveries(ledger, label)
    output, taken, selected = {}, {}, {}
    for index, party_id in loose.items():
        planned = [row for row in rows if row["customer"] == customers[party_id] and row["status"] not in {"Closed", "On Hold"}
                   and _left(row, own) > 0 and not row.get("po_no")]
        if planned:
            output[index] = {"review": {"message": "客户还有开着的按计划记的订单行，这次出货读单没挑计划：大概率漏挑了计划，发货单先不挂订单行",
                                        "points": [_source_point(row, _left(row, own)) for row in planned][:10]}}
    # 同一次出货里挂同一张计划、同一种货的几条销售（毛坯一块一条）合成一次出货去认订单行：块数、克数加总再比。
    together: dict[tuple[Any, ...], list[int]] = {}
    for index, plan in plans.items():
        if plan.get("plan_source"):
            together.setdefault((plan["party_id"], plan["plan_source"], repr(sorted(plan["item_line"].items()))), []).append(index)
    for index, plan in plans.items():
        customer = customers[plan["party_id"]]
        if plan.get("plan_source"):
            # 读单挑中的计划（下单群这类没有订单号的）：订单按计划来源认，见 _source_plan_link。
            group = together[(plan["party_id"], plan["plan_source"], repr(sorted(plan["item_line"].items())))]
            if index != group[0]:
                continue
            parts = [plans[member] for member in group]
            pieces = [part.get("pieces") for part in parts]
            merged = {**plan, "quantity": sum((Decimal(str(part["quantity"] or 0)) for part in parts), Decimal(0)),
                      "pieces": None if None in pieces else sum(pieces),
                      "crystals": [crystal for part in parts for crystal in part.get("crystals") or ()]}
            link = await _source_plan_link(db, policy, ledger, merged, [row for row in rows if row["customer"] == customer],
                                           own=own, taken=taken, label=label)
            # 认上了每条都挂同一行；对不上只记一件待核对（挂在第一条上）。
            output.update({member: link for member in (group[:1] if "review" in link else group)})
            continue
        order_no, num = plan["order_no"], _num(plan["batch_no"])
        open_rows = [row for row in rows if row["customer"] == customer and row["status"] not in {"Closed", "On Hold"}
                     and _left(row, own) > 0 and row.get("po_no")]
        item = await policy.plan_order_item(db, {"product_name": plan["product"], "planned_unit": "g"})
        # 订单号 + NUM 精确对（老计划订单页面同一规则，11-23）。订单行本身没分 NUM 批次的（整行交货），发货单上也就没有 NUM，
        # 两边都“没有 NUM”就是对上了，不是猜：12-07 多张未拆分交货批次的整行客户订单发货
        # 原来因为订单行没有 NUM 一律进不了候选，全转成“认不出唯一有效批次”待审。分了批次的行仍要原单写出同一个 NUM。
        matches = [row for row in open_rows if row["po_no"] == order_no
                   and _num(row["bizhub_customer_delivery_batch"]) == num
                   and item and row["item_code"] == item["item_code"] and row["uom"] == item["uom"]]
        if len(matches) != 1 or plan["quantity"] <= 0:
            # 所有者 2026-11-27 原话：“发货单肯定要有单号啊 而且还要有 num 号 如果没写 num 号 也可以根据重量 发货时间 反推出 num 号，实在不行就挂值班台问我。”
            why = f"订单号 {order_no or '缺失'}、NUM {num or '缺失'}，认不出唯一有效批次或实发重量待核对"
            output[index] = {"review": {"message": f"{why}，发货单先不挂订单行",
                "points": [_batch_point(row, _left(row, own)) for row in open_rows]}}
            continue

        row, = matches
        detail = row["detail_name"]
        shipped = plan["quantity"]
        left = _left(row, own) - taken.get(detail, Decimal(0))
        profile = profiles.get(customer, {})
        # 所有者 2026-06-26 原话：“可以多发50或少发50g ，如果超过这个数值就要报异常”。
        # 12-06：客户档案勾了“多发按克算”才按克数，没勾按货品的超发允许量（百分比）。
        if not profile.get("bizhub_over_delivery_by_grams"):
            allowance = await _over_delivery_allowance(ledger, row["item_code"])
            limit = left * allowance / 100
            over = f"超出货品超发允许量 {_qty(allowance)}%"
        else:
            limit = Decimal(str(profile.get("bizhub_over_delivery_g") or 0))
            if not limit.is_finite() or limit < 0:
                raise LedgerError(f"{customer}的多发容差（克）必须是非负数字")
            over = f"超过客户多发容差 {_qty(limit)} 克"
        if shipped - left > limit:
            output[index] = {"review": {
                "message": f"订单号 {order_no} NUM {num} 多发 {_qty(shipped - left)} 克{over}，发货单先不挂订单行",
                "points": [{**_batch_point(row, left), "shipped_g": _qty(shipped)}]}}
            continue

        taken[detail] = taken.get(detail, Decimal(0)) + shipped
        selected[detail] = (index, row, Decimal(str(profile.get("bizhub_short_delivery_tolerance_g") or 0)))
        output[index] = {"sales_order": row["name"], "so_detail": detail,
                         "basis": f"订单行：按订单号 {order_no}、行 {row.get('bizhub_customer_order_line') or ''}、"
                                  + (f"NUM {num} 认上" if num else "整行交货（订单行没分 NUM）认上")}

    for detail, (index, row, tolerance) in selected.items():
        remaining = _left(row, own) - taken[detail]
        # 所有者 2026-11-25 原话：“100 克”（少发容差，写在客户“少发容差（克）”栏）。
        if 0 < remaining <= tolerance:
            planned = Decimal(str(row["qty"]))
            target = planned - remaining
            output[index]["after_delivery"] = {
                "op": "order_items", "doctype": "Sales Order", "name": row["name"],
                "delivered_item": {"docname": detail, "qty": str(target), "original_qty": str(planned)},
                "note": f"订单号 {row['po_no']} {('NUM ' + _num(row['bizhub_customer_delivery_batch'])) if _num(row['bizhub_customer_delivery_batch']) else '整行'}：原计划 {_qty(planned)} 克；"
                        f"少发 {_qty(remaining)} 克在客户少发容差 {_qty(tolerance)} 克内，按发货结清",
            }
    return output


async def _source_plan_link(db, policy, ledger: Ledger, plan, rows, *, own, taken, label: str) -> dict[str, Any]:
    """读单挑中的那张计划的订单里，货品唯一对上的一行：挂上；对不上不挂、写清理由交值班台。

    订单行单位和这次出货的单位不同（按块下单、按克发货）是挂订单这一处固定的一步（总管 11-28 定，片碰到同样的事也照这一步）：
    发出的块数（发货单上每块一行）等于订单这一行还没发的块数，就在发货单提交前用 ERPNext 原生改已提交订单行
    （和少发结清同一个口）把这一行改成实发数量、出货的单位，行说明留着原来下单的块数和改的日子、按哪次发货；块数对不上的不挂。"""
    from .erpnext_ledger import identity_of

    kind, _, ref = str(plan["plan_source"]).partition(":")
    identity = source_order_identity(kind, ref)
    order_rows = [row for row in rows if identity_of(row.get("bizhub_source_key") or "") == identity
                  and row["status"] not in {"Closed", "On Hold"}]
    item = await policy.plan_order_item(db, plan["item_line"])
    shipped = Decimal(str(plan["quantity"] or 0))
    matches = [row for row in order_rows if item and row["item_code"] == item["item_code"]]
    if not order_rows or len(matches) != 1 or shipped <= 0:
        why = ("读单挑的这张计划在 ERPNext 里没有开着的订单：大概率是计划还没记成订单（订单行对不上库存货品被拦下）或订单已关" if not order_rows
               else f"这张计划的订单里和这次出货同货品的行有 {len(matches)} 行：大概率是读单挑错了计划，或计划里写的货品和实发的不是一种")
        return {"review": {"message": f"{why}，发货单先不挂订单行",
                           "points": [_source_point(row, _left(row, own)) for row in order_rows]}}
    row, = matches
    left = _left(row, own) - taken.get(row["detail_name"], Decimal(0))
    if row["uom"] == item["uom"]:
        if shipped > left:
            return {"review": {"message": f"计划这一行还剩 {_qty(left)}{row['uom']} 没发，这次发了 {_qty(shipped)}{row['uom']}："
                               "大概率是客户临时加了量或这次一起发了另一张单的货，发货单先不挂订单行",
                               "points": [{**_source_point(row, left), "shipped": _qty(shipped)}]}}
        taken[row["detail_name"]] = taken.get(row["detail_name"], Decimal(0)) + shipped
        return {"sales_order": row["name"], "so_detail": row["detail_name"], "basis": "订单行：按读单挑中的计划认上"}
    pieces = plan.get("pieces")
    if pieces is None or Decimal(pieces) != left or Decimal(str(row.get("delivered_qty") or 0)) != 0:
        more = pieces is not None and Decimal(pieces) > left
        why = (f"计划下单 {_qty(left)}{row['uom']}，这次发了 {pieces if pieces is not None else '未知'} 块"
               + ("：大概率是这次一起发了另一张单的货或客户临时加了块" if more
                  else "：大概率是分批发，剩下的后面再发" if pieces else "：这次出货没有逐块明细，数不出块数"))
        return {"review": {"message": f"{why}；块数对不上，发货单先不挂订单行",
                           "points": [{**_source_point(row, left), "pieces": pieces, "crystals": plan.get("crystals") or []}]}}
    # 行说明留着原下单块数、改的日子和这次发的是哪几块；发货单号在提交前还没有，由原生“发货单行挂订单行”连着，
    # 发货单时间线另记一句（库存写口在提交发货单后记）。
    blocks = "、".join(plan.get("crystals") or ())
    note = (f"原下单 {_qty(left)} {row['uom']}，"
            f"{plan.get('ship_date') or ''} 发货（{blocks}）按实发改成 {_qty(shipped)} {item['uom']}")
    conversion = {"item_code": row["item_code"], "original_qty": str(row["qty"]), "original_uom": row["uom"],
                  "qty": str(shipped), "uom": item["uom"], "note": note}
    taken[row["detail_name"]] = taken.get(row["detail_name"], Decimal(0)) + shipped
    return {"sales_order": row["name"], "so_detail": row["detail_name"],
            "basis": f"订单行：按读单挑中的计划认上；原下单 {_qty(left)} {row['uom']}，按这次实发 {_qty(shipped)} {item['uom']} 改行",
            "before_delivery": {"name": row["name"], "docname": row["detail_name"], "conversion": conversion}}


def _source_point(row, left):
    return {"order": row["name"], "item": row["item_name"], "planned": _qty(Decimal(str(row["qty"]))), "unit": row["uom"],
            "open_qty": _qty(left), "due_date": str(row.get("delivery_date") or "")}


def _num(value: Any) -> str:
    """订单行或原单上的 NUM；没分批次的整行交货记成空。

    整库搬迁带过来的客户计划订单行把“没分批次”写成 ``line``（老计划订单页面的叫法，``sales_customers`` 显示时也这么补），
    新写的订单行留空：两种都是“没有 NUM”，按同一个算。"""
    text = str(value or "").strip()
    return "" if text == "line" else text


def _batch_point(row, left):
    return {"order_no": row["po_no"], "line": row.get("bizhub_customer_order_line"),
            "num": row["bizhub_customer_delivery_batch"], "due_date": str(row.get("delivery_date") or ""),
            "planned_g": _qty(Decimal(str(row["qty"]))), "open_qty": _qty(left)}


async def read_short_delivery_tolerances(customers: Iterable[str]) -> dict[str, Decimal]:
    names = sorted(set(customers))
    if not names:
        return {}
    ledger = Ledger.open()
    try:
        return {row["name"]: Decimal(str(row.get("bizhub_short_delivery_tolerance_g") or 0))
                for row in await ledger.erp.list("Customer", fields=["name", "bizhub_short_delivery_tolerance_g"],
                                                 filters=[["name", "in", names]])}
    finally:
        await ledger.close()


async def read_order_fulfilment(*, customers: Iterable[str], ledger: Ledger | None = None,
                                live: bool = False) -> list[dict[str, Any]]:
    """实时读数和办事前核对共用原生订单行的已发量。"""
    customer_names = sorted(set(customers))
    if not customer_names:
        return []
    own_ledger = ledger is None
    ledger = ledger or Ledger.open()
    child = "`tabSales Order Item`"
    try:
        rows = await ledger.erp.list("Sales Order", fields=[
            "name", "customer", "po_no", "status", "delivery_date as order_delivery_date", "bizhub_source_key",
            *(f"{child}.{field} as {field}" for field in (
                "item_code", "item_name", "uom", "qty", "delivered_qty", "delivery_date", "rate", "description",
                "bizhub_customer_order_line", "bizhub_customer_delivery_batch",
            )), f"{child}.name as detail_name",
        ], filters=[["company", "=", ledger.config.company], ["docstatus", "=", 1],
                    ["customer", "in", customer_names]], order_by="name asc", live=live)
        return [{**row, "remaining_qty": _left(row, {})} for row in rows if row.get("detail_name")]
    finally:
        if own_ledger:
            await ledger.close()


def _left(row: Mapping[str, Any], own: Mapping[str, Decimal]) -> Decimal:
    """订单行还能发的量：订单量 − 已发（这张单据自己发货单记的不算）。"""
    return Decimal(str(row["qty"])) - Decimal(str(row.get("delivered_qty") or 0)) + own.get(row["detail_name"], Decimal(0))


async def _own_deliveries(ledger: Ledger, label: str) -> dict[str, Decimal]:
    """这张单据自己现有的发货单行挂在哪些订单行上、各多少：{订单行: 克数}。"""
    from backend.modules.inventory.public.erpnext import NAMESPACE, source_identity

    child = "`tabDelivery Note Item`"
    rows = await ledger.erp.list("Delivery Note", fields=["name", f"{child}.so_detail as so_detail", f"{child}.qty as qty"], filters=[
        ["company", "=", ledger.config.company], ["docstatus", "=", 1],
        ["bizhub_source_key", "like", f"{NAMESPACE}:move:{source_identity(label)}:%"]], live=True)
    own: dict[str, Decimal] = {}
    for row in rows:
        if row.get("so_detail"):
            own[row["so_detail"]] = own.get(row["so_detail"], Decimal(0)) + Decimal(str(row.get("qty") or 0))
    return own


def _qty(value: Decimal) -> str:
    return format(Decimal(value).quantize(Decimal("0.01")).normalize(), "f")


async def _over_delivery_allowance(ledger: Ledger, item_code: str) -> Decimal:
    """货品自己的原生超额发货比例（库存配货品时按企业参数设，见 T4）；没设就是 0。"""
    item = await ledger.erp.get("Item", item_code)
    return Decimal(str(item.get("over_delivery_receipt_allowance") or 0))


__all__ = [
    "ORDER_NAMESPACE",
    "order_identity",
    "plan_order_links",
    "read_order_fulfilment",
    "read_short_delivery_tolerances",
    "source_order_identity",
    "sync_order_lines",
    "sync_source_plan_order",
]
